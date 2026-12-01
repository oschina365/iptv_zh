#!/usr/bin/env python3
"""
Build a Chinese/Japanese-only IPTV playlist from the public iptv-org API.
Uses only Python's standard library. It does not host or proxy streams.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
API = "https://iptv-org.github.io/api"
LANG_CODES = {"zho", "jpn"}  # ISO 639-3: Chinese, Japanese
CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")
USER_AGENT = "iptv-zh-ja-maintainer/1.0 (playlist generator)"


def fetch_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=45) as response:
        return json.loads(response.read().decode("utf-8"))


def has_cjk(value: str) -> bool:
    return bool(CJK_RE.search(value or ""))


def choose_name(channel: dict) -> str:
    """Prefer a CJK alias; otherwise retain the channel's canonical name."""
    aliases = channel.get("alt_names") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    for alias in aliases:
        if isinstance(alias, str) and has_cjk(alias):
            return alias.strip()
    return (channel.get("name") or channel.get("id") or "Unknown").strip()


def language_codes(channel: dict) -> set[str]:
    langs = channel.get("languages") or []
    result = set()
    for lang in langs:
        if isinstance(lang, str):
            # API normally uses ISO 639-3 values; tolerate objects too.
            result.add(lang.lower())
        elif isinstance(lang, dict):
            code = lang.get("code") or lang.get("id")
            if code:
                result.add(str(code).lower())
    return result


def clean_group(channel: dict) -> str:
    country = channel.get("country") or "INT"
    cats = channel.get("categories") or []
    category = str(cats[0]).replace("_", " ").title() if cats else "General"
    return f"{country} · {category}"


def m3u_quote(value: str) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").replace('"', "'")


def main() -> int:
    OUT.mkdir(exist_ok=True)
    print("Downloading iptv-org channel and stream indexes...")
    channels = fetch_json(f"{API}/channels.json")
    streams = fetch_json(f"{API}/streams.json")

    channel_by_id = {c.get("id"): c for c in channels if c.get("id")}
    selected: dict[str, dict] = {}
    for channel in channels:
        langs = language_codes(channel)
        # Strict language filter: include only channels tagged Chinese/Japanese.
        # Also include CJK-named channels where metadata is incomplete.
        name = choose_name(channel)
        if langs.intersection(LANG_CODES) or has_cjk(name):
            selected[channel["id"]] = channel

    rows = []
    for stream in streams:
        channel_id = stream.get("channel")
        channel = selected.get(channel_id)
        url = stream.get("url")
        if not channel or not url or not str(url).startswith(("http://", "https://")):
            continue
        rows.append({
            "channel_id": channel_id,
            "name": choose_name(channel),
            "original_name": channel.get("name"),
            "country": channel.get("country"),
            "languages": sorted(language_codes(channel)),
            "categories": channel.get("categories") or [],
            "stream_url": url,
            "quality": stream.get("quality"),
            "referrer": stream.get("http_referrer"),
            "user_agent": stream.get("user_agent"),
            "status": stream.get("status"),
            "updated_at": stream.get("updated_at"),
        })

    # Deduplicate identical channel+URL pairs, preserving upstream order.
    seen = set()
    unique = []
    for row in rows:
        key = (row["channel_id"], row["stream_url"])
        if key not in seen:
            seen.add(key)
            unique.append(row)

    unique.sort(key=lambda r: (r["country"] or "ZZ", r["name"].casefold(), r["stream_url"]))
    channel_summary = {}
    for row in unique:
        channel_summary.setdefault(row["channel_id"], {
            "id": row["channel_id"],
            "name": row["name"],
            "original_name": row["original_name"],
            "country": row["country"],
            "languages": row["languages"],
            "categories": row["categories"],
            "streams": [],
        })
        stream_entry = {
            "url": row["stream_url"],
            "quality": row["quality"],
            "status": row["status"],
            "updated_at": row["updated_at"],
        }
        # Keep playback hints so the health checker can probe the stream the
        # same way a player would.
        if row.get("referrer"):
            stream_entry["referrer"] = row["referrer"]
        if row.get("user_agent"):
            stream_entry["user_agent"] = row["user_agent"]
        channel_summary[row["channel_id"]]["streams"].append(stream_entry)

    payload = {
        "source": "https://github.com/iptv-org/iptv",
        "api": API,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "language_filter": sorted(LANG_CODES),
        "notes": "Public community playlist metadata. Stream availability and rights vary by broadcaster and region.",
        "channel_count": len(channel_summary),
        "stream_count": len(unique),
        "channels": list(channel_summary.values()),
    }
    (OUT / "channels-zh-ja.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    with (OUT / "channels-zh-ja.m3u").open("w", encoding="utf-8", newline="\n") as f:
        f.write("#EXTM3U\n")
        for row in unique:
            attrs = [
                f'tvg-id="{m3u_quote(row["channel_id"])}"',
                f'group-title="{m3u_quote(clean_group(channel_by_id[row["channel_id"]]))}"',
            ]
            if row.get("country"):
                attrs.append(f'tvg-country="{m3u_quote(row["country"])}"')
            if row.get("quality"):
                attrs.append(f'tvg-quality="{m3u_quote(row["quality"])}"')
            f.write(f'#EXTINF:-1 {" ".join(attrs)},{m3u_quote(row["name"])}\n')
            f.write(row["stream_url"] + "\n")

    print(f"Done: {len(channel_summary)} channels, {len(unique)} stream URLs")
    print(f"M3U:  {OUT / 'channels-zh-ja.m3u'}")
    print(f"JSON: {OUT / 'channels-zh-ja.json'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"Download/parse failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
