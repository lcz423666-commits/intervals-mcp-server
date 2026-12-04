"""Single-athlete, read-only entrypoint for the OAuth-protected FastMCP Gateway."""

import os
import re
from datetime import date
from typing import Annotated, Any, Literal

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

API_BASE = "https://intervals.icu/api/v1/"
ACTIVITY_FIELDS = (
    "id", "source", "device_name", "name", "type", "start_date", "start_date_local", "timezone",
    "moving_time", "elapsed_time", "distance", "total_elevation_gain", "icu_average_watts",
    "icu_weighted_avg_watts", "average_heartrate", "average_cadence", "icu_ftp",
    "icu_training_load", "icu_intensity", "icu_zone_times", "icu_hr_zone_times",
    "interval_summary", "stream_types", "trainer",
)
WELLNESS_FIELDS = (
    "id", "updated", "restingHR", "hrv", "readiness", "sleepSecs", "sleepScore", "sleepQuality",
    "respiration", "spO2", "avgSleepingHR", "weight", "fatigue", "soreness", "stress",
)
STREAM_TYPES = ("time", "watts", "heartrate", "cadence")
DEFAULT_DURATIONS = (5, 15, 30, 60, 120, 300, 600, 1200, 3600)
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}

mcp = FastMCP("Intervals.icu Cycling Coach")


def _athlete_id() -> str:
    athlete_id = os.environ.get("ATHLETE_ID", "").strip()
    if not re.fullmatch(r"i[0-9]+", athlete_id):
        raise ToolError("Intervals.icu athlete is not configured. Use the Intervals athlete ID.")
    return athlete_id


def _date_range(start_date: date, end_date: date, max_days: int) -> dict[str, str]:
    if not 0 <= (end_date - start_date).days < max_days:
        raise ToolError(f"Specify an ordered date range of at most {max_days} days.")
    return {"oldest": start_date.isoformat(), "newest": end_date.isoformat()}


async def _get(path: str, params: httpx.QueryParams | dict[str, Any] | None = None) -> Any:
    api_key = os.environ.get("API_KEY", "").strip()
    if not api_key:
        raise ToolError("Intervals.icu API key is not configured.")
    try:
        async with httpx.AsyncClient(
            base_url=API_BASE, auth=("API_KEY", api_key), timeout=20.0,
            follow_redirects=False, trust_env=False,
        ) as client:
            response = await client.get(path, params=params, headers={"Accept": "application/json"})
            response.raise_for_status()
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        if status == 429:
            raise ToolError("Intervals.icu rate limit reached. Try again later.") from None
        raise ToolError(f"Intervals.icu returned HTTP {status}.") from None
    except httpx.RequestError:
        raise ToolError("Could not reach Intervals.icu.") from None
    try:
        return response.json()
    except ValueError:
        raise ToolError("Intervals.icu returned an invalid JSON response.") from None


async def _owned_activity(activity_id: str) -> dict[str, Any]:
    athlete_id = _athlete_id()
    activity = await _get(f"activity/{activity_id}")
    if not isinstance(activity, dict):
        raise ToolError("Intervals.icu returned an unexpected activity response.")
    if str(activity.get("source", "")).upper() == "STRAVA":
        raise ToolError("Strava-sourced activity details are unavailable through Intervals.icu.")
    if activity.get("icu_athlete_id") != athlete_id:
        raise ToolError("The activity could not be verified as belonging to the configured athlete.")
    return activity


@mcp.tool(annotations=READ_ONLY)
async def get_activities(
    start_date: date, end_date: date, limit: Annotated[int, Field(ge=1, le=50)] = 15,
) -> dict[str, Any]:
    """List recent activities in an inclusive local date range (up to 90 days).

    Strava-only entries can appear as stubs. Use the source field to distinguish them.
    """
    params: dict[str, Any] = {
        **_date_range(start_date, end_date, 90), "limit": limit,
        "fields": ",".join(ACTIVITY_FIELDS),
    }
    return {"activities": await _get(f"athlete/{_athlete_id()}/activities", params)}


ActivityId = Annotated[str, Field(pattern=r"^[is]?[0-9]{1,24}$")]


@mcp.tool(annotations=READ_ONLY)
async def get_activity_details(activity_id: ActivityId) -> dict[str, Any]:
    """Get one activity's training metrics, including load, power, heart rate and cadence."""
    activity = await _owned_activity(activity_id)
    return {field: activity[field] for field in ACTIVITY_FIELDS if field in activity}


@mcp.tool(annotations=READ_ONLY)
async def get_activity_intervals(activity_id: ActivityId) -> dict[str, Any]:
    """Read detected or edited intervals and grouped intervals for one activity."""
    await _owned_activity(activity_id)
    return {"intervals": await _get(f"activity/{activity_id}/intervals")}


@mcp.tool(annotations=READ_ONLY)
async def get_activity_streams(
    activity_id: ActivityId,
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=1200)] = 300,
) -> dict[str, Any]:
    """Read raw time, power (W), heart rate (bpm) and cadence (rpm) samples.

    Offset and limit count samples, not seconds. Follow next_offset for the next page.
    Unrecorded channels are listed in missing_types. Samples are never filtered or resampled.
    """
    await _owned_activity(activity_id)
    streams = await _get(f"activity/{activity_id}/streams.json", {
        "types": ",".join(STREAM_TYPES), "includeDefaults": "false",
    })
    if not isinstance(streams, list):
        raise ToolError("Intervals.icu returned an unexpected streams response.")

    end = offset + limit
    page = []
    for stream in streams:
        if not isinstance(stream, dict) or stream.get("type") not in STREAM_TYPES:
            continue
        data = stream.get("data")
        if isinstance(data, list) and data and not stream.get("allNull"):
            page.append({"type": stream["type"], "count": len(data), "data": data[offset:end]})
    present = {stream["type"] for stream in page}
    total = max((int(stream["count"]) for stream in page), default=0)
    return {
        "activity_id": activity_id, "offset": offset, "total_samples": total,
        "next_offset": end if end < total else None, "streams": page,
        "missing_types": [stream_type for stream_type in STREAM_TYPES if stream_type not in present],
    }


@mcp.tool(annotations=READ_ONLY)
async def get_athlete_power_curves(
    activity_type: Literal["Ride", "VirtualRide"] = "Ride",
    period: Literal["this_season", "last_season"] = "this_season",
    start_date: date | None = None,
    end_date: date | None = None,
    durations: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=1, max_length=25)] | None = None,
) -> dict[str, Any]:
    """Read best cycling power for selected durations in seconds. Supply both dates for a custom range."""
    curve_id = "s0" if period == "this_season" else "s1"
    if start_date is not None and end_date is not None:
        dates = _date_range(start_date, end_date, 366)
        curve_id = f"r.{dates['oldest']}.{dates['newest']}"
    elif start_date is not None or end_date is not None:
        raise ToolError("Provide both start_date and end_date for a custom range.")
    data = await _get(f"athlete/{_athlete_id()}/power-curves.json", {
        "curves": curve_id, "type": activity_type, "includeRanks": "false",
        "fields": "list.id,list.label,list.start_date_local,list.end_date_local,list.secs,list.values,list.activity_id",
    })
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        raise ToolError("Intervals.icu returned an unexpected power curve response.")

    selected = set(durations or DEFAULT_DURATIONS)
    curves = []
    for curve in data["list"]:
        activity_ids = curve.get("activity_id") or []
        points = []
        for index, (seconds, watts) in enumerate(zip(
            curve.get("secs") or [], curve.get("values") or [], strict=False,
        )):
            if seconds in selected and watts is not None:
                points.append({
                    "seconds": seconds, "watts": watts,
                    "activity_id": activity_ids[index] if index < len(activity_ids) else None,
                })
        curves.append({
            "id": curve.get("id"), "label": curve.get("label"),
            "start_date": curve.get("start_date_local"), "end_date": curve.get("end_date_local"),
            "points": points,
        })
    return {"activity_type": activity_type, "requested_durations": sorted(selected), "curves": curves}


@mcp.tool(annotations=READ_ONLY)
async def get_wellness_data(start_date: date, end_date: date) -> dict[str, Any]:
    """Read daily wellness (up to 90 days), including sleep, HRV and recovery when synced.

    Intervals.icu merges wellness across connected sources. Missing fields mean unavailable,
    and the response does not establish WHOOP provenance for individual metrics.
    """
    params = _date_range(start_date, end_date, 90)
    params["fields"] = ",".join(WELLNESS_FIELDS)
    return {"wellness": await _get(f"athlete/{_athlete_id()}/wellness.json", params)}
