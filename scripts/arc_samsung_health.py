#!/usr/bin/env python3
"""Read one morning's sleep from the local Samsung Health MCP connector."""

from __future__ import annotations

import argparse
from datetime import date, timedelta, timezone
import json
import os
from pathlib import Path
import select
import subprocess
import time

from arc_contract import parse_datetime
from arc_health_source import effective_health_source
from arc_index import load_config
from coach_setup import workspace_root


SOURCE = "samsung_health"
PROVIDER = "samsung_health_sdk"
PROTOCOL = "2025-11-25"
TIMEOUT_S = 8
MAX_RESPONSE_BYTES = 1024 * 1024
NO_READINESS = "Readiness is unavailable from Samsung Health sleep snapshots."
SNAPSHOT_WARNING = "This is a manual import. Source freshness and completeness are unknown."


class ConnectorError(Exception):
    """The connector is unavailable or its response is unusable."""


def _executable(workspace: Path) -> Path | None:
    binary = Path(os.environ.get("ARC_SAMSUNG_HEALTH_MCP_BIN", ""))
    bound = Path(os.environ.get("ARC_SAMSUNG_HEALTH_WORKSPACE", ""))
    if binary.is_absolute() and bound.is_absolute() and bound.resolve() == workspace:
        return binary
    return None


def _send(proc, method, params=None, request_id=None):
    message = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    if request_id is not None:
        message["id"] = request_id
    proc.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
    proc.stdin.flush()


def _receive(proc, pending, deadline, request_id):
    fd = proc.stdout.fileno()
    while True:
        newline = pending.find(b"\n")
        if newline >= 0:
            message = json.loads(pending[:newline])
            del pending[:newline + 1]
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ConnectorError
            if message.get("id") is None and isinstance(message.get("method"), str):
                continue
            result = message.get("result")
            if (type(message.get("id")) is not int or message["id"] != request_id
                    or "error" in message or not isinstance(result, dict)):
                raise ConnectorError
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise ConnectorError
        chunk = os.read(fd, 16384)
        if not chunk or len(pending) + len(chunk) > MAX_RESPONSE_BYTES:
            raise ConnectorError
        pending.extend(chunk)


def _get_sleep(binary: Path, day: date) -> dict:
    """Call a single local tool over newline-delimited MCP stdio."""
    deadline = time.monotonic() + TIMEOUT_S
    pending = bytearray()
    argv = [str(binary)]
    data_dir = os.environ.get("ARC_SAMSUNG_HEALTH_DATA_DIR")
    if data_dir:
        if not Path(data_dir).is_absolute():
            raise ConnectorError
        argv.extend(["--data-dir", data_dir])
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, cwd="/",
    ) as proc:
        try:
            _send(proc, "initialize", {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "ai-running-coach", "version": "0.1.0"},
            }, 1)
            init = _receive(proc, pending, deadline, 1)
            if init.get("protocolVersion") != PROTOCOL:
                raise ConnectorError
            _send(proc, "notifications/initialized")
            _send(proc, "tools/call", {
                "name": "get_sleep",
                "arguments": {
                    "start_date": day.isoformat(),
                    "end_date": (day + timedelta(days=1)).isoformat(),
                },
            }, 2)
            result = _receive(proc, pending, deadline, 2)
            data = result.get("structuredContent")
            if result.get("isError") or not isinstance(data, dict):
                raise ConnectorError
            return data
        finally:
            # This process serves only this request. Reap it even after a malformed response.
            proc.kill()


def _instant(value):
    if not isinstance(value, str):
        raise ConnectorError
    when = parse_datetime(value)
    if when.utcoffset() is None:
        raise ConnectorError
    return when


def _measurement(record: dict, day: date, imported_at: str) -> dict:
    if not isinstance(record, dict) or record.get("data_type") != "sleep":
        raise ConnectorError
    source_id = record.get("source_record_id")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ConnectorError
    end_raw = record.get("end_time")
    start_raw = record.get("start_time")
    end = _instant(end_raw)
    start = _instant(start_raw) if start_raw is not None else None
    offset = record.get("zone_offset_seconds")
    if offset is None and not end_raw.endswith(("Z", "-00:00")):
        wake_day = end.date()
    elif type(offset) is int and -64800 <= offset <= 64800:
        wake_day = end.astimezone(timezone(timedelta(seconds=offset))).date()
    else:
        raise ConnectorError
    if (start is not None and start > end) or wake_day != day:
        raise ConnectorError
    provenance = {
        "schema_version": 1,
        "provider": PROVIDER,
        "source_record_id": source_id,
        "source_app_id": record.get("source_app_id"),
        "source_updated_at": record.get("source_updated_at"),
        "zone_offset_seconds": offset,
        "last_successful_import_at": imported_at,
    }
    if provenance["source_updated_at"] is not None:
        _instant(provenance["source_updated_at"])
    if provenance["source_app_id"] is not None and not isinstance(provenance["source_app_id"], str):
        raise ConnectorError
    duration = record.get("duration")
    if duration is None:
        return {}
    if (not isinstance(duration, dict) or duration.get("unit") != "nanosecond"
            or type(duration.get("value")) is not int or not 0 <= duration["value"] <= 2**63 - 1):
        raise ConnectorError
    return {
        "arc": 1, "kind": "health", "date": day.isoformat(), "morning_check": "full",
        "health_source": SOURCE,
        "sleep_total_s": duration["value"] / 1_000_000_000,
        "sleep_start": start_raw, "sleep_end": end_raw,
        "samsung_sleep": provenance,
    }


def _base(day: date, status: str) -> dict:
    return {
        "ok": True,
        "status": status,
        "date": day.isoformat(),
        "source": SOURCE,
        "arc": None,
        "unavailable": {"readiness": NO_READINESS},
        "warnings": [],
    }


def _full(day: date) -> dict:
    result = _base(day, "unavailable")
    result["unavailable"].update({
        "hrv_overnight_ms": "HRV is unavailable from Samsung Health sleep snapshots.",
        "resting_hr_bpm": "Resting heart rate is unavailable from Samsung Health sleep snapshots.",
    })
    return result


def _from_sleep(day: date, data: dict) -> dict:
    result = _full(day)
    state = data.get("status")
    records = data.get("records")
    unattributed = data.get("unattributed_count")
    truncated = data.get("truncated")
    imported_at = data.get("last_successful_import_at")
    if (type(data.get("schema_version")) is not int or data["schema_version"] != 1
            or not isinstance(records, list) or type(truncated) is not bool
            or type(unattributed) is not int or unattributed < 0):
        raise ConnectorError
    if state == "no_import" and not records and not unattributed and not truncated and imported_at is None:
        result["status"] = "no_import"
        result["unavailable"]["sleep_total_s"] = "No successful Samsung Health import was found."
        return result
    if state != "ok":
        raise ConnectorError
    _instant(imported_at)
    result["freshness"] = {"kind": "manual_snapshot", "source_freshness": "unknown",
                           "source_completeness": "unknown", "last_successful_import_at": imported_at}
    result["warnings"].append({"code": "snapshot_freshness_unknown", "message": SNAPSHOT_WARNING})
    result["record_count"] = len(records)
    result["unattributed_count"] = unattributed
    reason = None
    if truncated:
        reason = ("ambiguous", "The response was truncated. A daily sleep total is unavailable.")
    elif unattributed:
        reason = ("ambiguous", "One or more sleep records cannot be assigned to a local wake date.")
    elif len(records) > 1:
        reason = ("ambiguous", f"{len(records)} sleep records match this wake date. No daily total was derived.")
    elif not records:
        reason = ("empty", "The imported snapshot has no sleep record for this wake date.")
    else:
        arc = _measurement(records[0], day, imported_at)
        if arc:
            result["arc"] = arc
            result["status"] = "ok"
        else:
            reason = ("missing_duration", "The sleep record has no observed duration.")
    if reason:
        result["status"], result["unavailable"]["sleep_total_s"] = reason
    return result


def _failure(day: date, status: str, message: str) -> dict:
    result = _full(day)
    result["ok"] = False
    result["status"] = status
    result["unavailable"]["sleep_total_s"] = message
    return result


def health_day(workspace: Path, day: date) -> tuple[dict | None, int]:
    config = load_config(workspace)
    mode = (config.get("health") or {}).get("morning_check") or "full"
    source, _ = effective_health_source(config, warn=False)
    if source != SOURCE or mode == "off":
        return None, 0
    if mode == "minimal":
        return _base(day, "readiness_unavailable"), 0
    if mode != "full":
        return _failure(day, "misconfigured", "Set morning_check to full, minimal or off."), 2
    try:
        binary = _executable(workspace)
        if not binary or not binary.is_file() or not os.access(binary, os.X_OK):
            return _failure(day, "misconfigured", "Configure the local Samsung Health connector for this workspace."), 2
        return _from_sleep(day, _get_sleep(binary, day)), 0
    except (ConnectorError, OSError, ValueError, OverflowError, RuntimeError):
        return _failure(day, "unavailable", "The local Samsung Health connector did not return usable sleep data."), 3


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace")
    sub = parser.add_subparsers(dest="command", required=True)
    health = sub.add_parser("health-day")
    health.add_argument("--date", type=date.fromisoformat, required=True, help="Local wake date (YYYY-MM-DD).")
    health.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result, status = health_day(workspace_root(args.workspace), args.date)
    if result is not None:
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            if result["arc"]:
                print(f"Samsung Health sleep: {result['arc']['sleep_total_s']:g} seconds")
            for message in result["unavailable"].values():
                print(message)
            for warning in result["warnings"]:
                print(warning["message"])
    return status


if __name__ == "__main__":
    raise SystemExit(main())
