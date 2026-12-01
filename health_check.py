#!/usr/bin/env python3
"""
Daily health check for the generated Chinese/Japanese IPTV playlist.

For every stream URL in ``output/channels-zh-ja.json`` this script:

* requests the URL and records the HTTP status or failure reason,
* validates HLS playlists (and optionally the first variant / segment),
* keeps per-URL state in ``state/stream_health.json`` across runs,
* removes URLs that failed ``failure_threshold`` consecutive checks from the
  published M3U while keeping them in the JSON database and health report,
* restores a URL automatically as soon as it becomes reachable again,
* orders the sources of each channel so working URLs come first,
* writes ``output/health-report.json`` with the dead/restored source records.

Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from update_playlist import clean_group, m3u_quote

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
STATE_PATH = ROOT / "state" / "stream_health.json"
CONFIG_PATH = ROOT / "config.json"
M3U_NAME = "channels-zh-ja.m3u"
JSON_NAME = "channels-zh-ja.json"
REPORT_NAME = "health-report.json"

DEFAULT_CONFIG: Dict[str, Any] = {
    # A source is removed from the playlist after this many consecutive failures.
    "failure_threshold": 3,
    # Per-request socket timeout (seconds) and number of parallel workers.
    "timeout_seconds": 10.0,
    "max_workers": 16,
    # Safety budget for the whole run; remaining URLs are marked "skipped"
    # (skipped checks never count as failures). 0 disables the budget.
    "max_check_seconds": 1800,
    # Upper bound on how much of a playlist body is downloaded.
    "max_bytes": 262144,
    # For HLS master playlists, probe up to N variants (0 = trust the master).
    "probe_variants": 2,
    # Also fetch the first media segment of a playlist (slower, more accurate).
    "probe_segment": False,
    # Many IPTV servers serve expired certificates; playback software ignores it.
    "verify_tls": False,
    # 401/403/451 usually means geo/UA lockdown, not a dead stream. They are
    # reported as "blocked" and by default do NOT count as consecutive failures.
    "blocked_status_codes": [401, 403, 451],
    "blocked_counts_as_failure": False,
    # Per-URL probe history kept in the state file.
    "history_limit": 30,
    # Drop state for URLs that disappeared from upstream this many days ago
    # (0 = keep forever).
    "stale_retention_days": 60,
    "user_agent": "VLC/3.0.20 LibVLC/3.0.20",
}

# Sort rank of a source within its channel (lower = preferred).
STATE_RANK = {
    "alive": 0,
    "unknown": 1,
    "skipped": 1,
    "blocked": 1,
    "http_429": 1,
    "failing": 2,
    "dead": 3,
}
FAILURE_RESULTS = {
    "timeout",
    "network",
    "tls",
    "invalid_playlist",
    "empty_playlist",
    "variants_unreachable",
    "segment_unreachable",
    "html_response",
}
QUALITY_RE = re.compile(r"(\d{3,4})")


@dataclass
class ProbeResult:
    ok: bool
    result: str
    http_status: Optional[int] = None
    latency_ms: Optional[int] = None
    final_url: Optional[str] = None
    content_type: Optional[str] = None
    error: Optional[str] = None
    counts_as_failure: bool = True

    @classmethod
    def skipped(cls) -> "ProbeResult":
        return cls(False, "skipped", counts_as_failure=False)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _coerce(default: Any, value: Any) -> Any:
    if isinstance(default, bool):
        return bool(value)
    if isinstance(default, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return int(number) if isinstance(default, int) else number
    if isinstance(default, list):
        if not isinstance(value, list):
            return default
        return [int(item) for item in value if isinstance(item, int)]
    if isinstance(default, str):
        return value if isinstance(value, str) and value.strip() else default
    return value if value is not None else default


def load_config(path: Path, section: str = "health_check") -> Dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"warning: cannot read {path} ({exc}); using defaults", file=sys.stderr)
        raw = {}
    values = raw.get(section) if isinstance(raw, dict) else None
    if isinstance(values, dict):
        for key, default in DEFAULT_CONFIG.items():
            if key in values:
                config[key] = _coerce(default, values[key])
    # Clamp values so a typo in config.json cannot break a run.
    config["failure_threshold"] = max(1, int(config["failure_threshold"]))
    config["timeout_seconds"] = max(1.0, min(120.0, float(config["timeout_seconds"])))
    config["max_workers"] = max(1, min(64, int(config["max_workers"])))
    config["max_check_seconds"] = max(0, int(config["max_check_seconds"]))
    config["max_bytes"] = max(4096, int(config["max_bytes"]))
    config["probe_variants"] = max(0, min(5, int(config["probe_variants"])))
    config["history_limit"] = max(0, min(500, int(config["history_limit"])))
    config["stale_retention_days"] = max(0, int(config["stale_retention_days"]))
    return config


# ---------------------------------------------------------------------------
# HTTP probing
# ---------------------------------------------------------------------------


def build_opener(verify_tls: bool) -> urllib.request.OpenerDirector:
    if verify_tls:
        return urllib.request.build_opener()
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))


def http_get(
    opener: urllib.request.OpenerDirector,
    url: str,
    headers: Dict[str, str],
    timeout: float,
    max_bytes: int,
    read_cap: Optional[int] = None,
) -> Tuple[int, str, Optional[str], bytes, int]:
    """GET ``url`` and return (status, final_url, content_type, body, latency_ms)."""
    request = urllib.request.Request(url, headers=headers, method="GET")
    started = time.monotonic()
    with opener.open(request, timeout=timeout) as response:
        status = getattr(response, "status", None) or response.getcode()
        final_url = response.geturl()
        content_type = response.headers.get("Content-Type")
        path = urllib.parse.urlparse(final_url).path.lower()
        hls_hint = "mpegurl" in (content_type or "").lower() or path.endswith((".m3u8", ".m3u"))
        cap = max_bytes if read_cap is None else min(max_bytes, read_cap)
        # Media (TS/MP4) streams would block until the cap is filled, so only
        # download a small prefix unless the response looks like a playlist.
        limit = cap if hls_hint else min(cap, 8192)
        body = response.read(limit)
        latency = int((time.monotonic() - started) * 1000)
    return status, final_url, content_type, body, latency


def looks_hls(url: str, content_type: Optional[str], body: bytes) -> bool:
    if "mpegurl" in (content_type or "").lower():
        return True
    if urllib.parse.urlparse(url).path.lower().endswith((".m3u8", ".m3u")):
        return True
    return body[:4096].lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U")


def looks_like_html(body: bytes) -> bool:
    head = body[:1024].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<html" in head


def playlist_kind(text: str) -> Optional[str]:
    """Return 'master', 'media', 'empty' for an M3U8 document, None otherwise."""
    stripped = text.lstrip("﻿ \t\r\n")
    if not stripped.startswith("#EXTM3U"):
        return None
    lines = [line.strip() for line in stripped.splitlines()]
    if any(line.startswith("#EXT-X-STREAM-INF") for line in lines):
        return "master"
    if any(line.startswith("#EXTINF") for line in lines):
        return "media"
    if any(line and not line.startswith("#") for line in lines):
        return "media"
    return "empty"


def extract_variant_urls(text: str, base_url: str) -> List[str]:
    urls: List[str] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.strip().startswith("#EXT-X-STREAM-INF"):
            continue
        for candidate in lines[index + 1:index + 6]:
            candidate = candidate.strip()
            if candidate and not candidate.startswith("#"):
                urls.append(urllib.parse.urljoin(base_url, candidate))
                break
    return urls


def first_segment_url(text: str, base_url: str) -> Optional[str]:
    for line in text.splitlines():
        candidate = line.strip()
        if candidate and not candidate.startswith("#"):
            return urllib.parse.urljoin(base_url, candidate)
    return None


def classify_http_status(status: int, config: Dict[str, Any]) -> Tuple[str, bool]:
    """Map an HTTP error status to (result_name, counts_as_failure)."""
    if status in config["blocked_status_codes"]:
        return "blocked", bool(config["blocked_counts_as_failure"])
    if status == 429:
        return "http_429", False
    return f"http_{status}", True


def check_playlist_url(
    opener: urllib.request.OpenerDirector,
    url: str,
    headers: Dict[str, str],
    config: Dict[str, Any],
    deadline: Optional[float],
) -> Tuple[bool, Optional[str]]:
    """Fetch a variant playlist; success means it is a usable M3U8 document."""
    if deadline is not None and time.monotonic() >= deadline:
        return False, "deadline"
    try:
        status, _final_url, _ctype, body, _latency = http_get(
            opener,
            url,
            headers,
            min(config["timeout_seconds"], 10.0),
            config["max_bytes"],
        )
    except urllib.error.HTTPError as exc:
        exc.close()
        return False, f"HTTP {exc.code}"
    except (socket.timeout, TimeoutError):
        return False, "timeout"
    except urllib.error.URLError as exc:
        return False, str(exc.reason)
    except Exception as exc:  # noqa: BLE001 - a checker must never crash a worker
        return False, f"{type(exc).__name__}: {exc}"
    if status >= 400:
        return False, f"HTTP {status}"
    if playlist_kind(body.decode("utf-8", "replace")) in ("master", "media"):
        return True, None
    return False, "invalid playlist"


def segment_reachable(
    opener: urllib.request.OpenerDirector,
    url: str,
    headers: Dict[str, str],
    config: Dict[str, Any],
    deadline: Optional[float],
) -> Tuple[Optional[bool], Optional[str]]:
    """Return (True/False, error); None means the deadline was hit."""
    if deadline is not None and time.monotonic() >= deadline:
        return None, "deadline"
    try:
        status, _final_url, _ctype, body, _latency = http_get(
            opener, url, headers, config["timeout_seconds"], 4096
        )
    except urllib.error.HTTPError as exc:
        exc.close()
        return False, f"HTTP {exc.code}"
    except (socket.timeout, TimeoutError):
        return False, "timeout"
    except urllib.error.URLError as exc:
        return False, str(exc.reason)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    if status >= 400:
        return False, f"HTTP {status}"
    if looks_like_html(body):
        return False, "HTML error page"
    return True, None


def validate_hls(
    url: str,
    final_url: str,
    status: int,
    content_type: Optional[str],
    body: bytes,
    latency: int,
    headers: Dict[str, str],
    config: Dict[str, Any],
    opener: urllib.request.OpenerDirector,
    deadline: Optional[float],
) -> ProbeResult:
    base: Dict[str, Any] = {
        "http_status": status,
        "latency_ms": latency,
        "final_url": final_url,
        "content_type": content_type,
    }
    text = body.decode("utf-8", "replace")
    kind = playlist_kind(text)
    if kind is None:
        result = "html_response" if looks_like_html(body) else "invalid_playlist"
        return ProbeResult(False, result, error="response is not a valid M3U8 playlist", **base)
    if kind == "empty":
        return ProbeResult(False, "empty_playlist", error="playlist has no variants or segments", **base)
    if kind == "master":
        variants = extract_variant_urls(text, final_url or url)
        if not variants:
            return ProbeResult(False, "invalid_playlist", error="master playlist has no variant URL", **base)
        if config["probe_variants"] <= 0:
            return ProbeResult(True, "ok", **base)
        errors: List[str] = []
        deadline_hit = False
        for variant in variants[: config["probe_variants"]]:
            if deadline is not None and time.monotonic() >= deadline:
                deadline_hit = True
                break
            variant_ok, error = check_playlist_url(opener, variant, headers, config, deadline)
            if variant_ok:
                return ProbeResult(True, "ok", **base)
            if error == "deadline":
                deadline_hit = True
                break
            errors.append(f"{variant}: {error}")
        if deadline_hit:
            return ProbeResult.skipped()
        return ProbeResult(
            False,
            "variants_unreachable",
            error="none of the variant playlists responded: " + "; ".join(errors)[:400],
            **base,
        )
    if config["probe_segment"]:
        segment = first_segment_url(text, final_url or url)
        if segment:
            if deadline is not None and time.monotonic() >= deadline:
                return ProbeResult.skipped()
            segment_ok, error = segment_reachable(opener, segment, headers, config, deadline)
            if segment_ok is None:
                return ProbeResult.skipped()
            if not segment_ok:
                return ProbeResult(False, "segment_unreachable", error=f"first segment failed: {error}", **base)
    return ProbeResult(True, "ok", **base)


def probe_stream(
    url: str,
    referrer: Optional[str],
    user_agent: Optional[str],
    config: Dict[str, Any],
    opener: urllib.request.OpenerDirector,
    deadline: Optional[float],
) -> ProbeResult:
    if deadline is not None and time.monotonic() >= deadline:
        return ProbeResult.skipped()
    headers = {
        "User-Agent": user_agent or config["user_agent"],
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.5",
    }
    if referrer:
        headers["Referer"] = referrer
    started = time.monotonic()
    try:
        status, final_url, content_type, body, latency = http_get(
            opener, url, headers, config["timeout_seconds"], config["max_bytes"]
        )
    except urllib.error.HTTPError as exc:
        latency = int((time.monotonic() - started) * 1000)
        result, counts = classify_http_status(exc.code, config)
        exc.close()
        return ProbeResult(
            False,
            result,
            http_status=exc.code,
            latency_ms=latency,
            error=f"HTTP {exc.code}",
            counts_as_failure=counts,
        )
    except (socket.timeout, TimeoutError):
        return ProbeResult(False, "timeout", error="request timed out")
    except urllib.error.URLError as exc:
        reason = exc.reason
        text = str(reason)
        lowered = text.lower()
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in lowered:
            return ProbeResult(False, "timeout", error=text)
        if isinstance(reason, ssl.SSLError) or "ssl" in lowered or "certificate" in lowered:
            return ProbeResult(False, "tls", error=text)
        return ProbeResult(False, "network", error=text)
    except (http.client.HTTPException, ConnectionError, OSError) as exc:
        return ProbeResult(False, "network", error=str(exc))
    except Exception as exc:  # noqa: BLE001 - a checker must never crash a worker
        return ProbeResult(False, "network", error=f"{type(exc).__name__}: {exc}")

    if status >= 400:
        result, counts = classify_http_status(status, config)
        return ProbeResult(
            False,
            result,
            http_status=status,
            latency_ms=latency,
            final_url=final_url,
            content_type=content_type,
            error=f"HTTP {status}",
            counts_as_failure=counts,
        )
    if looks_hls(url, content_type, body):
        return validate_hls(
            url, final_url, status, content_type, body, latency, headers, config, opener, deadline
        )
    if looks_like_html(body):
        return ProbeResult(
            False,
            "html_response",
            http_status=status,
            latency_ms=latency,
            final_url=final_url,
            content_type=content_type,
            error="HTML page returned instead of media",
        )
    return ProbeResult(
        True, "ok", http_status=status, latency_ms=latency, final_url=final_url, content_type=content_type
    )


# ---------------------------------------------------------------------------
# Persistent state
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"version": 1, "updated_at_utc": None, "streams": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"warning: cannot read {path} ({exc}); starting fresh", file=sys.stderr)
        return {"version": 1, "updated_at_utc": None, "streams": {}}
    if not isinstance(state, dict) or not isinstance(state.get("streams"), dict):
        print(f"warning: {path} has an unexpected shape; starting fresh", file=sys.stderr)
        return {"version": 1, "updated_at_utc": None, "streams": {}}
    return state


def append_history(entry: Dict[str, Any], result: ProbeResult, now: str, limit: int) -> None:
    if limit <= 0:
        return
    history = entry.get("history")
    if not isinstance(history, list):
        history = []
    history.append(
        {
            "at": now,
            "ok": result.ok,
            "result": result.result,
            "status": result.http_status,
            "ms": result.latency_ms,
            "error": result.error,
        }
    )
    entry["history"] = history[-limit:]


def apply_result(
    entry: Dict[str, Any],
    url: str,
    channel_id: Optional[str],
    result: ProbeResult,
    config: Dict[str, Any],
    now: str,
) -> None:
    if channel_id:
        entry["channel_id"] = channel_id
    entry.setdefault("first_seen_utc", now)
    entry.setdefault("consecutive_failures", 0)
    entry["last_checked_utc"] = now
    entry["last_result"] = result.result
    entry["last_http_status"] = result.http_status
    entry["last_latency_ms"] = result.latency_ms
    entry["last_error"] = result.error
    if result.final_url and result.final_url != url:
        entry["final_url"] = result.final_url
    else:
        entry.pop("final_url", None)

    if result.ok:
        entry["consecutive_failures"] = 0
        entry["last_ok_utc"] = now
        entry["dead_since_utc"] = None
        entry["total_ok"] = int(entry.get("total_ok") or 0) + 1
    elif result.counts_as_failure:
        failures = int(entry.get("consecutive_failures") or 0) + 1
        entry["consecutive_failures"] = failures
        entry["total_fail"] = int(entry.get("total_fail") or 0) + 1
        if failures >= config["failure_threshold"] and not entry.get("dead_since_utc"):
            entry["dead_since_utc"] = now
    # blocked / rate-limited results keep the failure counter untouched.
    append_history(entry, result, now, config["history_limit"])


def prune_state(entries: Dict[str, Any], current_urls: Set[str], config: Dict[str, Any]) -> int:
    days = config["stale_retention_days"]
    if days <= 0:
        return 0
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    removed = 0
    for url in list(entries):
        if url in current_urls:
            continue
        entry = entries[url]
        stamp = entry.get("last_checked_utc") or entry.get("first_seen_utc") or ""
        if stamp and stamp < cutoff:
            del entries[url]
            removed += 1
    return removed


# ---------------------------------------------------------------------------
# Output generation
# ---------------------------------------------------------------------------


def health_view(entry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    view: Dict[str, Any] = {
        "state": "unknown",
        "consecutive_failures": 0,
        "last_checked_utc": None,
        "last_ok_utc": None,
        "last_http_status": None,
        "latency_ms": None,
        "last_error": None,
        "dead_since_utc": None,
    }
    if not entry or not entry.get("last_checked_utc"):
        return view
    result = entry.get("last_result")
    if entry.get("dead_since_utc"):
        state = "dead"
    elif result == "ok":
        state = "alive"
    elif result in ("blocked", "http_429", "skipped"):
        state = result
    else:
        state = "failing"
    view.update(
        {
            "state": state,
            "consecutive_failures": int(entry.get("consecutive_failures") or 0),
            "last_checked_utc": entry.get("last_checked_utc"),
            "last_ok_utc": entry.get("last_ok_utc"),
            "last_http_status": entry.get("last_http_status"),
            "latency_ms": entry.get("last_latency_ms"),
            "last_error": entry.get("last_error"),
            "dead_since_utc": entry.get("dead_since_utc"),
        }
    )
    return view


def quality_height(value: Any) -> int:
    if not value:
        return 0
    match = QUALITY_RE.search(str(value))
    return int(match.group(1)) if match else 0


def stream_sort_key(item: Dict[str, Any]) -> Tuple[int, int, int, str]:
    health = item["health"]
    rank = STATE_RANK.get(health["state"], 1)
    latency = health.get("latency_ms")
    latency = latency if isinstance(latency, int) else 10 ** 9
    return (rank, -quality_height(item.get("quality")), latency, item["url"])


def build_channel_outputs(
    channels: List[Dict[str, Any]], entries: Dict[str, Any]
) -> List[Dict[str, Any]]:
    output: List[Dict[str, Any]] = []
    for channel in channels:
        streams: List[Dict[str, Any]] = []
        for stream in channel.get("streams") or []:
            url = stream.get("url")
            if not isinstance(url, str) or not url:
                continue
            item: Dict[str, Any] = {}
            for key in ("url", "quality", "status", "updated_at", "referrer", "user_agent"):
                if key in stream:
                    item[key] = stream[key]
            for key, value in stream.items():
                if key not in item and key not in ("health", "preferred"):
                    item[key] = value
            item["health"] = health_view(entries.get(url))
            streams.append(item)
        streams.sort(key=stream_sort_key)
        # The first source that is not marked dead is the preferred one.
        preferred_assigned = False
        for item in streams:
            if item["health"]["state"] != "dead" and not preferred_assigned:
                item["preferred"] = True
                preferred_assigned = True
        channel_output = {key: value for key, value in channel.items() if key != "streams"}
        channel_output["streams"] = streams
        output.append(channel_output)
    return output


def build_m3u(channels: List[Dict[str, Any]]) -> str:
    lines = ["#EXTM3U"]
    for channel in channels:
        group = clean_group(channel)
        for item in channel.get("streams") or []:
            if item["health"]["state"] == "dead":
                continue
            attrs = [
                f'tvg-id="{m3u_quote(channel.get("id") or "")}"',
                f'group-title="{m3u_quote(group)}"',
            ]
            if channel.get("country"):
                attrs.append(f'tvg-country="{m3u_quote(channel["country"])}"')
            if item.get("quality"):
                attrs.append(f'tvg-quality="{m3u_quote(item["quality"])}"')
            lines.append(f'#EXTINF:-1 {" ".join(attrs)},{m3u_quote(channel.get("name") or "")}')
            lines.append(item["url"])
    return "\n".join(lines) + "\n"


def health_policy(config: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "failure_threshold": config["failure_threshold"],
        "blocked_status_codes": list(config["blocked_status_codes"]),
        "blocked_counts_as_failure": bool(config["blocked_counts_as_failure"]),
        "probe_variants": config["probe_variants"],
        "probe_segment": bool(config["probe_segment"]),
        "stale_retention_days": config["stale_retention_days"],
    }


def build_report(
    channels: List[Dict[str, Any]],
    entries: Dict[str, Any],
    results: Dict[str, ProbeResult],
    restored: Set[str],
    newly_dead: Set[str],
    config: Dict[str, Any],
    now: str,
) -> Dict[str, Any]:
    state_counts: Counter = Counter()
    current_urls: Set[str] = set()
    name_by_id: Dict[str, str] = {}
    for channel in channels:
        name_by_id[channel.get("id")] = channel.get("name")
        for item in channel.get("streams") or []:
            state_counts[item["health"]["state"]] += 1
            current_urls.add(item["url"])

    probed = [result for result in results.values() if result.result != "skipped"]
    summary = {
        "streams_total": sum(state_counts.values()),
        "probed": len(probed),
        "probed_ok": sum(1 for result in probed if result.ok),
        "probed_failed": sum(1 for result in probed if not result.ok and result.counts_as_failure),
        "probed_blocked": sum(1 for result in probed if not result.ok and not result.counts_as_failure),
        "probed_skipped": len(results) - len(probed),
        "alive": state_counts.get("alive", 0),
        "unknown": state_counts.get("unknown", 0),
        "failing": state_counts.get("failing", 0),
        "blocked": state_counts.get("blocked", 0) + state_counts.get("http_429", 0),
        "dead": state_counts.get("dead", 0),
        "channels_total": len(channels),
        "channels_playable": sum(
            1
            for channel in channels
            if any(item["health"]["state"] != "dead" for item in channel.get("streams") or [])
        ),
        "newly_dead": len(newly_dead),
        "restored": len(restored),
    }

    dead_rows = []
    for url, entry in entries.items():
        if not entry.get("dead_since_utc"):
            continue
        dead_rows.append(
            {
                "channel_id": entry.get("channel_id"),
                "channel_name": name_by_id.get(entry.get("channel_id")),
                "url": url,
                "dead_since_utc": entry.get("dead_since_utc"),
                "consecutive_failures": int(entry.get("consecutive_failures") or 0),
                "last_checked_utc": entry.get("last_checked_utc"),
                "last_ok_utc": entry.get("last_ok_utc"),
                "last_result": entry.get("last_result"),
                "last_http_status": entry.get("last_http_status"),
                "last_error": entry.get("last_error"),
                "in_current_playlist": url in current_urls,
                "recent_history": (entry.get("history") or [])[-5:],
            }
        )
    dead_rows.sort(key=lambda row: (row["channel_name"] or "", row["url"]))

    restored_rows = []
    for url in sorted(restored):
        entry = entries.get(url) or {}
        restored_rows.append(
            {
                "channel_id": entry.get("channel_id"),
                "channel_name": name_by_id.get(entry.get("channel_id")),
                "url": url,
                "last_ok_utc": entry.get("last_ok_utc"),
                "last_http_status": entry.get("last_http_status"),
                "latency_ms": entry.get("last_latency_ms"),
            }
        )

    empty_channels = [
        {"id": channel.get("id"), "name": channel.get("name"), "streams": len(channel.get("streams") or [])}
        for channel in channels
        if not any(item["health"]["state"] != "dead" for item in channel.get("streams") or [])
    ]

    return {
        "checked_at_utc": now,
        "policy": health_policy(config),
        "summary": summary,
        "dead_streams": dead_rows,
        "restored_streams": restored_rows,
        "channels_without_working_sources": empty_channels,
    }


def collect_streams(
    channels: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    info: Dict[str, Dict[str, Any]] = {}
    ordered: List[str] = []
    for channel in channels:
        for stream in channel.get("streams") or []:
            url = stream.get("url")
            if not isinstance(url, str) or not url:
                continue
            if url not in info:
                info[url] = {
                    "channel_id": channel.get("id"),
                    "referrer": stream.get("referrer"),
                    "user_agent": stream.get("user_agent"),
                }
                ordered.append(url)
            else:
                record = info[url]
                if not record.get("referrer") and stream.get("referrer"):
                    record["referrer"] = stream["referrer"]
                if not record.get("user_agent") and stream.get("user_agent"):
                    record["user_agent"] = stream["user_agent"]
    return info, ordered


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(temporary, path)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Health-check live IPTV streams and rebuild the playlist.")
    parser.add_argument("--config", default=str(CONFIG_PATH), help="path to config.json")
    parser.add_argument("--input", default=str(OUT / JSON_NAME), help="generated channels JSON to check")
    parser.add_argument("--output-dir", default=str(OUT), help="directory for M3U/JSON/report output")
    parser.add_argument("--state", default=str(STATE_PATH), help="path to the persistent state file")
    parser.add_argument("--limit", type=int, default=0, help="probe only the first N URLs (diagnostic; never writes)")
    parser.add_argument("--max-seconds", type=int, default=None, help="override the overall time budget")
    parser.add_argument("--timeout", type=float, default=None, help="override the per-request timeout")
    parser.add_argument("--workers", type=int, default=None, help="override the number of parallel workers")
    parser.add_argument("--offline", action="store_true", help="do not probe; rebuild output from saved state")
    parser.add_argument("--no-write", action="store_true", help="probe but do not modify state or output files")
    parser.add_argument("--quiet", action="store_true", help="suppress progress output")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    config = load_config(Path(args.config))
    if args.max_seconds is not None:
        config["max_check_seconds"] = max(0, args.max_seconds)
    if args.timeout is not None:
        config["timeout_seconds"] = max(1.0, min(120.0, args.timeout))
    if args.workers is not None:
        config["max_workers"] = max(1, min(64, args.workers))

    input_path = Path(args.input)
    if not input_path.exists():
        print(f"error: {input_path} not found; run update_playlist.py first", file=sys.stderr)
        return 2
    try:
        payload = json.loads(input_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read {input_path}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print(f"error: {input_path} does not contain a JSON object", file=sys.stderr)
        return 2

    channels = payload.get("channels") or []
    url_info, ordered_urls = collect_streams(channels)
    if not ordered_urls:
        print("No stream URLs to check.")
        return 0

    state_path = Path(args.state)
    state = load_state(state_path)
    entries: Dict[str, Any] = state.setdefault("streams", {})
    previous_dead = {url for url, entry in entries.items() if entry.get("dead_since_utc")}

    urls_to_probe = ordered_urls
    limited = False
    if 0 < args.limit < len(ordered_urls):
        urls_to_probe = ordered_urls[: args.limit]
        limited = True

    results: Dict[str, ProbeResult] = {}
    if not args.offline:
        deadline = (
            time.monotonic() + config["max_check_seconds"] if config["max_check_seconds"] > 0 else None
        )
        opener = build_opener(bool(config["verify_tls"]))
        print(f"Checking {len(urls_to_probe)} of {len(ordered_urls)} stream(s)...")
        with ThreadPoolExecutor(max_workers=int(config["max_workers"])) as pool:
            futures = {}
            for url in urls_to_probe:
                info = url_info[url]
                futures[
                    pool.submit(
                        probe_stream,
                        url,
                        info.get("referrer"),
                        info.get("user_agent"),
                        config,
                        opener,
                        deadline,
                    )
                ] = url
            done = 0
            for future in as_completed(futures):
                url = futures[future]
                try:
                    results[url] = future.result()
                except Exception as exc:  # noqa: BLE001 - never lose a whole run
                    results[url] = ProbeResult(False, "network", error=f"checker error: {exc}")
                done += 1
                if not args.quiet and done % 25 == 0:
                    print(f"  ... {done}/{len(urls_to_probe)} checked")

        checked = [result for result in results.values() if result.result != "skipped"]
        # If every probe died at the network layer, our own connectivity is
        # broken (e.g. a CI outage); updating state would mark everything dead.
        if checked and not any(result.ok for result in checked) and all(
            result.result in ("timeout", "network", "tls") for result in checked
        ):
            print(
                "error: every probe failed at the network level; refusing to update state/playlist",
                file=sys.stderr,
            )
            return 1

    now = utc_now()
    newly_dead: Set[str] = set()
    restored: Set[str] = set()
    if not args.offline:
        for url in urls_to_probe:
            result = results.get(url)
            if result is None or result.result == "skipped":
                continue
            entry = entries.setdefault(url, {})
            was_dead = bool(entry.get("dead_since_utc"))
            apply_result(entry, url, url_info.get(url, {}).get("channel_id"), result, config, now)
            if result.ok and was_dead:
                restored.add(url)
            if not was_dead and entry.get("dead_since_utc"):
                newly_dead.add(url)

    write_output = not args.no_write and not limited
    if limited:
        print("Diagnostic run (--limit): state and output files will not be modified.")

    output_channels = build_channel_outputs(channels, entries)
    report = build_report(output_channels, entries, results, restored, newly_dead, config, now)

    if write_output:
        if not args.offline:
            prune_state(entries, set(ordered_urls), config)
            state["version"] = 1
            state["updated_at_utc"] = now
            atomic_write_text(
                state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n"
            )

        all_streams = [item for channel in output_channels for item in channel.get("streams") or []]
        out_payload = dict(payload)
        out_payload["channels"] = output_channels
        out_payload["channel_count"] = len(output_channels)
        out_payload["stream_count"] = len(all_streams)
        out_payload["healthy_stream_count"] = sum(
            1 for item in all_streams if item["health"]["state"] == "alive"
        )
        out_payload["dead_stream_count"] = sum(
            1 for item in all_streams if item["health"]["state"] == "dead"
        )
        out_payload["m3u_stream_count"] = sum(
            1 for item in all_streams if item["health"]["state"] != "dead"
        )
        out_payload["health_checked_at_utc"] = now
        out_payload["health_policy"] = health_policy(config)

        output_dir = Path(args.output_dir)
        atomic_write_text(
            input_path, json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
        )
        atomic_write_text(Path(output_dir) / M3U_NAME, build_m3u(output_channels))
        atomic_write_text(
            output_dir / REPORT_NAME, json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        )

    summary = report["summary"]
    print(
        f"Probed {summary['probed']}: {summary['probed_ok']} ok, "
        f"{summary['probed_failed']} failed, {summary['probed_blocked']} blocked, "
        f"{summary['probed_skipped']} skipped"
    )
    print(
        f"Sources: {summary['streams_total']} total, {summary['alive']} alive, "
        f"{summary['failing']} failing, {summary['blocked']} blocked, {summary['dead']} dead"
    )
    print(
        f"Channels: {summary['channels_playable']}/{summary['channels_total']} with a working source"
    )
    if summary["newly_dead"]:
        print(f"Newly removed: {summary['newly_dead']}")
    if summary["restored"]:
        print(f"Restored: {summary['restored']}")
    if previous_dead - restored:
        print(f"Still dead from earlier runs: {len(previous_dead - restored)}")
    if write_output:
        print(f"Updated {input_path}")
        print(f"Updated {Path(args.output_dir) / M3U_NAME}")
        print(f"Updated {Path(args.output_dir) / REPORT_NAME}")
        if not args.offline:
            print(f"State: {state_path}")
    elif args.no_write:
        print("Dry run (--no-write): nothing was written.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130)
