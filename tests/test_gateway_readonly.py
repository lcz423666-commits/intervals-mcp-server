from functools import partial
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from intervals_mcp_server import gateway_readonly


@pytest.fixture
def api(monkeypatch):
    requests: list[httpx.Request] = []
    bodies: dict[str, Any] = {}

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "intervals.icu"
        assert request.headers["Authorization"] == "Basic QVBJX0tFWTpmaWN0aXRpb3Vz"
        body = bodies[request.url.path]
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, json=body)

    monkeypatch.setenv("API_KEY", "fictitious")
    monkeypatch.setenv("ATHLETE_ID", "i123")
    monkeypatch.setenv("INTERVALS_API_BASE_URL", "https://ignored.example")
    monkeypatch.setattr(
        gateway_readonly.httpx, "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)),
    )
    return requests, bodies


@pytest.mark.asyncio
async def test_gateway_exports_only_six_read_only_tools(api):
    requests, _bodies = api
    async with Client(gateway_readonly.mcp) as client:
        tools = await client.list_tools()
    assert {tool.name for tool in tools} == {
        "get_activities", "get_activity_details", "get_activity_intervals",
        "get_activity_streams", "get_athlete_power_curves", "get_wellness_data",
    }
    for tool in tools:
        assert tool.annotations is not None and tool.annotations.readOnlyHint is True
        assert not {"api_key", "athlete_id", "url"} & tool.inputSchema["properties"].keys()
    assert not requests


@pytest.mark.asyncio
async def test_reads_all_six_endpoints_and_paginates_raw_samples(api):
    requests, bodies = api
    activity = {"id": "i55", "icu_athlete_id": "i123", "source": "ZWIFT"}
    bodies.update({
        "/api/v1/athlete/i123/activities": [activity],
        "/api/v1/activity/i55": activity,
        "/api/v1/activity/i55/intervals": {"icu_intervals": [{"average_watts": 250}]},
        "/api/v1/activity/i55/streams.json": [
            {"type": "time", "data": [0, 2, 3]},
            {"type": "watts", "data": [0, None, 225]},
            {"type": "heartrate", "data": [120, 124, 125]},
            {"type": "cadence", "data": [80, 82, 85]},
        ],
        "/api/v1/athlete/i123/power-curves.json": {
            "list": [{"id": "s0", "secs": [5, 6, 1200], "values": [600, 590, 280]}],
        },
        "/api/v1/athlete/i123/wellness.json": [{"id": "2026-12-04", "hrv": 55}],
    })
    dates = {"start_date": "2026-12-01", "end_date": "2026-12-04"}
    async with Client(gateway_readonly.mcp) as client:
        for tool, args in [
            ("get_activities", dates),
            ("get_activity_details", {"activity_id": "i55"}),
            ("get_activity_intervals", {"activity_id": "i55"}),
            ("get_athlete_power_curves", {}),
            ("get_wellness_data", dates),
        ]:
            assert (await client.call_tool(tool, args)).data
        result = (await client.call_tool(
            "get_activity_streams", {"activity_id": "i55", "offset": 1, "limit": 1},
        )).data
    assert result["next_offset"] == 2
    assert {stream["type"]: stream["data"] for stream in result["streams"]} == {
        "time": [2], "watts": [None], "heartrate": [124], "cadence": [82],
    }
    assert {request.url.path for request in requests} == bodies.keys()
    assert requests[0].url.params["oldest"] == "2026-12-01"


@pytest.mark.asyncio
async def test_rejects_other_athletes_and_missing_credentials(api, monkeypatch):
    requests, bodies = api
    bodies["/api/v1/activity/i55"] = {"id": "i55", "icu_athlete_id": "i999"}
    async with Client(gateway_readonly.mcp) as client:
        with pytest.raises(ToolError, match="configured athlete"):
            await client.call_tool("get_activity_streams", {"activity_id": "i55"})
        monkeypatch.delenv("API_KEY")
        with pytest.raises(ToolError, match="not configured"):
            await client.call_tool("get_activity_details", {"activity_id": "i55"})
    assert [request.url.path for request in requests] == ["/api/v1/activity/i55"]


@pytest.mark.asyncio
async def test_does_not_follow_redirects_or_expose_upstream_body(api):
    requests, bodies = api
    bodies["/api/v1/activity/i55"] = httpx.Response(
        302, headers={"Location": "https://other.example"}, text="private information",
    )
    async with Client(gateway_readonly.mcp) as client:
        with pytest.raises(ToolError, match="HTTP 302") as error:
            await client.call_tool("get_activity_details", {"activity_id": "i55"})
    assert "private information" not in str(error.value)
    assert len(requests) == 1
