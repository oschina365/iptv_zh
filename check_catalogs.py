#!/usr/bin/env python3
"""
Health-check the iptv-org region/category catalogs and export each one.

The catalog list lives in ``config.json`` (``catalogs``) together with the
``catalog_check`` settings.  The flow is:

1. download every catalog playlist (optionally through an HTTP proxy),
2. parse entries, keeping ``#EXTINF`` / ``#EXTVLCOPT`` lines intact,
3. probe every unique HTTP(S) URL once (shared across all catalogs),
4. update ``state/catalog_health.json`` and remove URLs that failed
   ``failure_threshold`` consecutive checks from the exported playlists,
5. write one M3U + one JSON per catalog under ``output/catalogs/`` plus an
   index and a combined health report.

Non-HTTP schemes (rtmp/srt) are kept as-is and reported as ``unsupported``.
Only the Python standard library is used; probing/state logic is reused from
``health_check.py``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import health_check as hc

# Windows 控制台/重定向下的默认编码可能是 GBK；统一用 UTF-8 输出。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
OUT_DIR = ROOT / "output" / "catalogs"
STATE_PATH = ROOT / "state" / "catalog_health.json"
USER_AGENT = "iptv-zh-ja-maintainer/1.0 (catalog health checker)"
KEY_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
ATTR_RE = re.compile(r'([A-Za-z0-9-]+)="([^"]*)"')
GROUP_ATTR_RE = re.compile(r'group-title="[^"]*"')
CJK_RE = re.compile(r"[぀-ヿ㐀-䶿一-鿿]")
PROGRESS_EVERY = 200
API_FALLBACK = "https://iptv-org.github.io/api"

# iptv-org 的分类名（group-title）中文对照。
GROUP_ZH = {
    "animation": "动画",
    "auto": "汽车",
    "business": "财经",
    "classic": "经典",
    "comedy": "喜剧",
    "cooking": "美食",
    "culture": "文化",
    "documentary": "纪录片",
    "drama": "戏剧",
    "education": "教育",
    "entertainment": "娱乐",
    "family": "家庭",
    "general": "综合",
    "kids": "少儿",
    "legislative": "政务",
    "lifestyle": "生活",
    "military": "军事",
    "misc": "其他",
    "movies": "电影",
    "music": "音乐",
    "news": "新闻",
    "other": "其他",
    "outdoor": "户外",
    "politics": "政治",
    "public": "公共",
    "relax": "休闲",
    "religious": "宗教",
    "science": "科学",
    "series": "连续剧",
    "shop": "购物",
    "sports": "体育",
    "travel": "旅游",
    "undefined": "未分类",
    "weather": "天气",
}


# ---------------------------------------------------------------------------
# Catalog configuration
# ---------------------------------------------------------------------------


def load_catalogs(raw: Dict[str, Any]) -> List[Dict[str, str]]:
    items = raw.get("catalogs")
    if not isinstance(items, list) or not items:
        raise ValueError("config.json 缺少 catalogs 列表")
    catalogs: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("catalogs 中的每一项都必须是对象")
        key = str(item.get("key") or "").strip().strip("/")
        name = str(item.get("name") or key).strip()
        url = str(item.get("url") or "").strip()
        if not key or not KEY_RE.match(key) or ".." in key.split("/"):
            raise ValueError(f"catalogs 中存在非法 key：{key!r}")
        if key in seen:
            raise ValueError(f"catalogs 中 key 重复：{key}")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"catalogs 中 {key} 的 url 必须是 HTTP(S) 地址")
        seen.add(key)
        catalogs.append({"key": key, "name": name, "url": url})
    return catalogs


def load_download_settings(path: Path) -> Dict[str, int]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        raw = {}
    section = raw.get("catalog_check") if isinstance(raw, dict) else None
    if not isinstance(section, dict):
        section = {}

    def number(name: str, default: int, low: int, high: int) -> int:
        try:
            return max(low, min(high, int(section.get(name, default))))
        except (TypeError, ValueError):
            return default

    return {
        "timeout": number("download_timeout_seconds", 180, 10, 900),
        "retries": number("download_retries", 2, 0, 5),
    }


# ---------------------------------------------------------------------------
# Downloading and parsing playlists
# ---------------------------------------------------------------------------


def build_download_opener(proxy: str, verify_tls: bool) -> urllib.request.OpenerDirector:
    handlers: List[Any] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    if not verify_tls:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers)


def download_playlist(
    opener: urllib.request.OpenerDirector,
    catalog: Dict[str, str],
    timeout: int,
    retries: int,
) -> str:
    request = urllib.request.Request(
        catalog["url"], headers={"User-Agent": USER_AGENT, "Accept": "text/plain,*/*"}
    )
    last_error: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read()
            text = raw.decode("utf-8", "replace")
            if not text.lstrip("﻿ \t\r\n").startswith("#EXTM3U"):
                raise ValueError("响应不是有效的 M3U 文件")
            return text
        except Exception as exc:  # noqa: BLE001 - retry any download problem
            last_error = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"{catalog['url']}: {last_error}")


def download_all(
    catalogs: List[Dict[str, str]],
    opener: urllib.request.OpenerDirector,
    timeout: int,
    retries: int,
    quiet: bool,
) -> Tuple[Dict[str, str], List[str]]:
    texts: Dict[str, str] = {}
    errors: List[str] = []
    with ThreadPoolExecutor(max_workers=min(8, len(catalogs))) as pool:
        futures = {
            pool.submit(download_playlist, opener, catalog, timeout, retries): catalog
            for catalog in catalogs
        }
        for future in as_completed(futures):
            catalog = futures[future]
            try:
                texts[catalog["key"]] = future.result()
                if not quiet:
                    print(f"  下载完成 {catalog['key']}（{len(texts[catalog['key']])} 字符）")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{catalog['key']}: {exc}")
    return texts, errors


def fetch_json(
    opener: urllib.request.OpenerDirector, url: str, timeout: int, retries: int
) -> Any:
    last_error: Optional[Exception] = None
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    for attempt in range(retries + 1):
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read()
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - retry any metadata problem
            last_error = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"{url}: {last_error}")


def cjk_name_of(channel: Dict[str, Any]) -> Optional[str]:
    aliases = channel.get("alt_names") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    for alias in aliases:
        if isinstance(alias, str) and CJK_RE.search(alias):
            return alias.strip()
    name = channel.get("name") or ""
    return name.strip() if CJK_RE.search(name) else None


class Localizer:
    """Look up iptv-org channel metadata to provide CJK names and group titles."""

    def __init__(self, channels: List[Any], streams: List[Any]) -> None:
        self.by_id = {
            channel.get("id"): channel
            for channel in channels
            if isinstance(channel, dict) and channel.get("id")
        }
        self.url_to_id: Dict[str, str] = {}
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            url = stream.get("url")
            channel_id = stream.get("channel")
            if url and channel_id:
                self.url_to_id.setdefault(url, channel_id)

    def channel_for(self, entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        tvg_id = (entry.get("tvg_id") or "").split("@")[0].strip()
        channel = self.by_id.get(tvg_id)
        if channel:
            return channel
        channel_id = self.url_to_id.get(entry["url"])
        return self.by_id.get(channel_id) if channel_id else None

    def display_name(self, entry: Dict[str, Any]) -> str:
        if CJK_RE.search(entry.get("name") or ""):
            return entry["name"]
        channel = self.channel_for(entry)
        if channel:
            name = cjk_name_of(channel)
            if name:
                return name
        return entry["name"]

    def group_name(self, group: str) -> str:
        if not group:
            return group
        translated = []
        for part in str(group).split(";"):
            key = part.strip().lower()
            translated.append(GROUP_ZH.get(key, part.strip()))
        return ";".join(translated)


def load_localizer(
    opener: urllib.request.OpenerDirector,
    api_base: str,
    timeout: int,
    retries: int,
    quiet: bool,
) -> Optional[Localizer]:
    try:
        channels = fetch_json(opener, f"{api_base}/channels.json", timeout, retries)
        streams = fetch_json(opener, f"{api_base}/streams.json", timeout, retries)
    except Exception as exc:  # noqa: BLE001 - localization is optional
        print(f"warning: 无法获取 iptv-org 频道元数据（{exc}），本轮保留英文名。", file=sys.stderr)
        return None
    if not isinstance(channels, list) or not isinstance(streams, list):
        print("warning: iptv-org 频道元数据格式异常，本轮保留英文名。", file=sys.stderr)
        return None
    if not quiet:
        print(f"  已加载频道元数据：{len(channels)} 个频道 / {len(streams)} 条流")
    return Localizer(channels, streams)


def split_extinf(line: str) -> Tuple[str, str]:
    """Split ``#EXTINF:attrs,Display Name`` at the comma outside quotes."""
    in_quote = False
    for index, char in enumerate(line):
        if char == '"':
            in_quote = not in_quote
        elif char == "," and not in_quote:
            return line[:index], line[index + 1:]
    return line, ""


def parse_m3u(text: str) -> Tuple[str, List[Dict[str, Any]]]:
    header = "#EXTM3U"
    entries: List[Dict[str, Any]] = []
    pending: Optional[Dict[str, Any]] = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            header = line
            continue
        if line.startswith("#EXTINF"):
            pending = {"extinf": line, "referrer": None, "user_agent": None}
            continue
        if line.startswith("#EXTVLCOPT:"):
            option = line[len("#EXTVLCOPT:"):]
            if pending is not None:
                if option.startswith("http-referrer="):
                    pending["referrer"] = option[len("http-referrer="):].strip()
                elif option.startswith("http-user-agent="):
                    pending["user_agent"] = option[len("http-user-agent="):].strip()
            continue
        if line.startswith("#"):
            continue
        if pending is None:
            continue
        attrs_part, display_name = split_extinf(pending["extinf"])
        attrs = dict(ATTR_RE.findall(attrs_part))
        entries.append(
            {
                "extinf": pending["extinf"],
                "name": display_name.strip() or attrs.get("tvg-name") or "",
                "group": attrs.get("group-title") or "",
                "tvg_id": attrs.get("tvg-id") or "",
                "tvg_logo": attrs.get("tvg-logo") or "",
                "url": line,
                "referrer": pending["referrer"],
                "user_agent": pending["user_agent"],
            }
        )
        pending = None
    return header, entries


# ---------------------------------------------------------------------------
# Health state helpers
# ---------------------------------------------------------------------------


def is_http(url: str) -> bool:
    return url.lower().startswith(("http://", "https://"))


def unsupported_health() -> Dict[str, Any]:
    return {
        "state": "unsupported",
        "consecutive_failures": 0,
        "last_checked_utc": None,
        "last_ok_utc": None,
        "last_http_status": None,
        "latency_ms": None,
        "last_error": "non-HTTP stream; health check skipped",
        "dead_since_utc": None,
    }


def summarize_entries(entries: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = Counter(entry["health"]["state"] for entry in entries)
    return {
        "entries": len(entries),
        "alive": counts.get("alive", 0),
        "failing": counts.get("failing", 0),
        "blocked": counts.get("blocked", 0) + counts.get("http_429", 0),
        "unknown": counts.get("unknown", 0),
        "unsupported": counts.get("unsupported", 0),
        "dead": counts.get("dead", 0),
        "m3u_entries": len(entries) - counts.get("dead", 0),
        "cjk_names": sum(1 for entry in entries if CJK_RE.search(entry.get("name") or "")),
    }


def render_m3u(
    header: str,
    entries: List[Dict[str, Any]],
    views: Dict[str, Dict[str, Any]],
    localizer: Optional[Localizer],
    localize_names: bool,
    localize_groups: bool,
) -> str:
    lines = [header if header.startswith("#EXTM3U") else "#EXTM3U"]
    for entry in entries:
        if views[entry["url"]]["state"] == "dead":
            continue
        name = localizer.display_name(entry) if (localizer and localize_names) else entry["name"]
        group = localizer.group_name(entry["group"]) if (localizer and localize_groups) else entry["group"]
        if group != entry["group"]:
            attrs_part, _display = split_extinf(entry["extinf"])
            attrs_part = GROUP_ATTR_RE.sub(lambda _match: f'group-title="{group}"', attrs_part, count=1)
            lines.append(f"{attrs_part},{name}")
        elif name != entry["name"]:
            attrs_part, _display = split_extinf(entry["extinf"])
            lines.append(f"{attrs_part},{name}")
        else:
            lines.append(entry["extinf"])
        if entry.get("referrer"):
            lines.append(f'#EXTVLCOPT:http-referrer={entry["referrer"]}')
        if entry.get("user_agent"):
            lines.append(f'#EXTVLCOPT:http-user-agent={entry["user_agent"]}')
        lines.append(entry["url"])
    return "\n".join(lines) + "\n"


def json_entry(
    entry: Dict[str, Any],
    view: Dict[str, Any],
    localizer: Optional[Localizer],
    localize_names: bool,
    localize_groups: bool,
) -> Dict[str, Any]:
    name = localizer.display_name(entry) if (localizer and localize_names) else entry["name"]
    group = localizer.group_name(entry["group"]) if (localizer and localize_groups) else entry["group"]
    return {
        "name": name,
        "original_name": entry["name"],
        "name_cjk": bool(CJK_RE.search(name)),
        "group": group,
        "original_group": entry["group"],
        "tvg_id": entry["tvg_id"],
        "tvg_logo": entry["tvg_logo"],
        "url": entry["url"],
        "referrer": entry.get("referrer"),
        "user_agent": entry.get("user_agent"),
        "health": view,
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="下载 iptv-org 分类/地区列表，检测全部直播源并按分类导出。"
    )
    parser.add_argument("--config", default=str(CONFIG_PATH), help="配置文件（读取 catalogs / catalog_check）")
    parser.add_argument("--output-dir", default=str(OUT_DIR), help="分类导出目录")
    parser.add_argument("--state", default=str(STATE_PATH), help="分类检测状态文件")
    parser.add_argument("--proxy", default=os.environ.get("IPTV_PROXY", ""), help="下载播放列表使用的 HTTP 代理（探测不受影响）")
    parser.add_argument("--no-localize", action="store_true", help="保留 iptv-org 原始英文频道名/分类")
    parser.add_argument("--no-probe", action="store_true", help="不重新探测，按现有状态重建导出")
    parser.add_argument("--limit", type=int, default=0, help="只探测前 N 个唯一 URL（诊断用，不写文件）")
    parser.add_argument("--max-seconds", type=int, default=None, help="覆盖整轮探测时间预算")
    parser.add_argument("--timeout", type=float, default=None, help="覆盖单个源探测超时")
    parser.add_argument("--workers", type=int, default=None, help="覆盖并发数")
    parser.add_argument("--no-write", action="store_true", help="只探测，不修改状态或输出")
    parser.add_argument("--quiet", action="store_true", help="减少进度输出")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    config_path = Path(args.config)

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: 无法读取 {config_path}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(raw, dict):
        print(f"error: {config_path} 不是 JSON 对象", file=sys.stderr)
        return 2
    try:
        catalogs = load_catalogs(raw)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    config = hc.load_config(config_path, "catalog_check")
    download = load_download_settings(config_path)
    section = raw.get("catalog_check") if isinstance(raw.get("catalog_check"), dict) else {}
    localize_names = bool(section.get("localize_names", True)) and not args.no_localize
    localize_groups = bool(section.get("localize_groups", True)) and not args.no_localize
    api_base = str(raw.get("source") or API_FALLBACK).rstrip("/")
    if args.max_seconds is not None:
        config["max_check_seconds"] = max(0, args.max_seconds)
    if args.timeout is not None:
        config["timeout_seconds"] = max(1.0, min(120.0, args.timeout))
    if args.workers is not None:
        config["max_workers"] = max(1, min(64, args.workers))

    # ---- download -----------------------------------------------------------
    print(f"下载 {len(catalogs)} 个分类列表" + (f"（代理 {args.proxy}）" if args.proxy else "") + "...")
    opener = build_download_opener(args.proxy, bool(config["verify_tls"]))
    texts, errors = download_all(
        catalogs, opener, download["timeout"], download["retries"], args.quiet
    )
    if errors:
        print("error: 以下列表下载失败，本轮不做任何写入：", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 2

    parsed: Dict[str, Dict[str, Any]] = {}
    for catalog in catalogs:
        header, entries = parse_m3u(texts[catalog["key"]])
        parsed[catalog["key"]] = {"header": header, "entries": entries}
        if not args.quiet:
            print(f"  解析 {catalog['key']}：{len(entries)} 条")

    # ---- unique URL index ---------------------------------------------------
    url_info: Dict[str, Dict[str, Any]] = {}
    ordered_urls: List[str] = []
    for catalog in catalogs:
        for entry in parsed[catalog["key"]]["entries"]:
            url = entry["url"]
            if url not in url_info:
                url_info[url] = {
                    "name": entry["name"],
                    "group": entry["group"],
                    "tvg_id": entry["tvg_id"],
                    "referrer": entry.get("referrer"),
                    "user_agent": entry.get("user_agent"),
                    "catalogs": [],
                }
                ordered_urls.append(url)
            info = url_info[url]
            if catalog["key"] not in info["catalogs"]:
                info["catalogs"].append(catalog["key"])
            if not info["name"] and entry["name"]:
                info["name"] = entry["name"]
            if not info.get("referrer") and entry.get("referrer"):
                info["referrer"] = entry["referrer"]
            if not info.get("user_agent") and entry.get("user_agent"):
                info["user_agent"] = entry["user_agent"]

    http_urls = [url for url in ordered_urls if is_http(url)]
    unsupported = len(ordered_urls) - len(http_urls)
    print(
        f"共 {len(ordered_urls)} 个唯一地址（HTTP(S) {len(http_urls)}，"
        f"非 HTTP {unsupported}），开始检测..."
    )

    # ---- probe --------------------------------------------------------------
    state_path = Path(args.state)
    state = hc.load_state(state_path)
    entries_state: Dict[str, Any] = state.setdefault("streams", {})
    previous_dead = {url for url, entry in entries_state.items() if entry.get("dead_since_utc")}

    probe_urls = http_urls
    limited = False
    if 0 < args.limit < len(http_urls):
        probe_urls = http_urls[: args.limit]
        limited = True
        print(f"诊断模式：只探测前 {args.limit} 个唯一地址，不写入任何文件。")

    results: Dict[str, hc.ProbeResult] = {}
    if probe_urls and not args.no_probe:
        deadline = (
            time.monotonic() + config["max_check_seconds"] if config["max_check_seconds"] > 0 else None
        )
        probe_opener = hc.build_opener(bool(config["verify_tls"]))
        with ThreadPoolExecutor(max_workers=int(config["max_workers"])) as pool:
            futures = {}
            for url in probe_urls:
                info = url_info.get(url, {})
                futures[
                    pool.submit(
                        hc.probe_stream,
                        url,
                        info.get("referrer"),
                        info.get("user_agent"),
                        config,
                        probe_opener,
                        deadline,
                    )
                ] = url
            done = 0
            for future in as_completed(futures):
                url = futures[future]
                try:
                    results[url] = future.result()
                except Exception as exc:  # noqa: BLE001 - never lose a whole run
                    results[url] = hc.ProbeResult(False, "network", error=f"checker error: {exc}")
                done += 1
                if not args.quiet and done % PROGRESS_EVERY == 0:
                    print(f"  ... {done}/{len(probe_urls)} 已检测")

    checked = [result for result in results.values() if result.result != "skipped"]
    if checked and not any(result.ok for result in checked) and all(
        result.result in ("timeout", "network", "tls") for result in checked
    ):
        print(
            "error: 所有探测都在网络层失败，拒绝更新状态和输出（检查本机网络）。",
            file=sys.stderr,
        )
        return 1

    now = hc.utc_now()
    newly_dead: Set[str] = set()
    restored: Set[str] = set()
    for url in probe_urls:
        result = results.get(url)
        if result is None or result.result == "skipped":
            continue
        entry = entries_state.setdefault(url, {})
        was_dead = bool(entry.get("dead_since_utc"))
        hc.apply_result(entry, url, url_info.get(url, {}).get("tvg_id"), result, config, now)
        if result.ok and was_dead:
            restored.add(url)
        if not was_dead and entry.get("dead_since_utc"):
            newly_dead.add(url)

    # ---- build exports ------------------------------------------------------
    view_cache: Dict[str, Dict[str, Any]] = {}

    def view_of(url: str) -> Dict[str, Any]:
        if url not in view_cache:
            if is_http(url):
                view_cache[url] = hc.health_view(entries_state.get(url))
            else:
                view_cache[url] = unsupported_health()
        return view_cache[url]

    catalog_entries: Dict[str, List[Dict[str, Any]]] = {}
    catalog_summaries: Dict[str, Dict[str, int]] = {}

    localizer: Optional[Localizer] = None
    if localize_names or localize_groups:
        localizer = load_localizer(
            opener, api_base, download["timeout"], download["retries"], args.quiet
        )
        if localizer is None:
            localize_names = False
            localize_groups = False

    for catalog in catalogs:
        entries = parsed[catalog["key"]]["entries"]
        catalog_entries[catalog["key"]] = [
            json_entry(entry, view_of(entry["url"]), localizer, localize_names, localize_groups)
            for entry in entries
        ]
        catalog_summaries[catalog["key"]] = summarize_entries(catalog_entries[catalog["key"]])

    aggregate = Counter()
    for summary in catalog_summaries.values():
        for key, value in summary.items():
            aggregate[key] += value

    probed = [result for result in results.values() if result.result != "skipped"]
    alive_unique = sum(1 for url in http_urls if view_of(url)["state"] == "alive")
    dead_unique = sum(1 for url in http_urls if view_of(url)["state"] == "dead")
    unknown_unique = sum(1 for url in http_urls if view_of(url)["state"] == "unknown")

    report = {
        "checked_at_utc": now,
        "policy": hc.health_policy(config),
        "summary": {
            "catalogs": len(catalogs),
            "unique_urls": len(ordered_urls),
            "http_urls": len(http_urls),
            "unsupported_urls": unsupported,
            "probed": len(probed),
            "probed_ok": sum(1 for result in probed if result.ok),
            "probed_failed": sum(1 for result in probed if not result.ok and result.counts_as_failure),
            "probed_blocked": sum(1 for result in probed if not result.ok and not result.counts_as_failure),
            "probed_skipped": len(results) - len(probed),
            "alive": alive_unique,
            "dead": dead_unique,
            "unknown": unknown_unique,
            "entries_total": aggregate["entries"],
            "entries_alive": aggregate["alive"],
            "entries_failing": aggregate["failing"],
            "entries_blocked": aggregate["blocked"],
            "entries_dead": aggregate["dead"],
            "entries_unsupported": aggregate["unsupported"],
            "entries_cjk_names": aggregate["cjk_names"],
            "newly_dead": len(newly_dead),
            "restored": len(restored),
        },
        "dead_streams": [],
        "restored_streams": [],
    }

    for url, entry in entries_state.items():
        if not entry.get("dead_since_utc"):
            continue
        info = url_info.get(url, {})
        report["dead_streams"].append(
            {
                "channel_id": entry.get("channel_id"),
                "channel_name": info.get("name"),
                "catalogs": info.get("catalogs", []),
                "url": url,
                "dead_since_utc": entry.get("dead_since_utc"),
                "consecutive_failures": int(entry.get("consecutive_failures") or 0),
                "last_checked_utc": entry.get("last_checked_utc"),
                "last_ok_utc": entry.get("last_ok_utc"),
                "last_result": entry.get("last_result"),
                "last_http_status": entry.get("last_http_status"),
                "last_error": entry.get("last_error"),
                "in_current_catalogs": url in url_info,
                "recent_history": (entry.get("history") or [])[-5:],
            }
        )
    report["dead_streams"].sort(key=lambda row: (row["channel_name"] or "", row["url"]))

    for url in sorted(restored):
        entry = entries_state.get(url) or {}
        info = url_info.get(url, {})
        report["restored_streams"].append(
            {
                "channel_id": entry.get("channel_id"),
                "channel_name": info.get("name"),
                "catalogs": info.get("catalogs", []),
                "url": url,
                "last_ok_utc": entry.get("last_ok_utc"),
                "last_http_status": entry.get("last_http_status"),
                "latency_ms": entry.get("last_latency_ms"),
            }
        )

    # ---- write --------------------------------------------------------------
    write_output = not args.no_write and not limited
    index_catalogs: List[Dict[str, Any]] = []
    if write_output:
        if not args.no_probe:
            hc.prune_state(entries_state, set(http_urls), config)
            state["version"] = 1
            state["updated_at_utc"] = now
            hc.atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")

        output_dir = Path(args.output_dir)
        for catalog in catalogs:
            key = catalog["key"]
            data = parsed[key]
            m3u_text = render_m3u(
                data["header"],
                data["entries"],
                view_cache,
                localizer,
                localize_names,
                localize_groups,
            )
            hc.atomic_write_text(output_dir / f"{key}.m3u", m3u_text)

            payload = {
                "key": key,
                "name": catalog["name"],
                "source_url": catalog["url"],
                "generated_at_utc": now,
                "health_policy": hc.health_policy(config),
                "summary": catalog_summaries[key],
                "entries": catalog_entries[key],
            }
            hc.atomic_write_text(
                output_dir / f"{key}.json",
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            )
            index_catalogs.append(
                {
                    "key": key,
                    "name": catalog["name"],
                    "source_url": catalog["url"],
                    "m3u": f"{key}.m3u",
                    "json": f"{key}.json",
                    **catalog_summaries[key],
                }
            )

        index = {
            "generated_at_utc": now,
            "health_policy": hc.health_policy(config),
            "summary": dict(aggregate),
            "catalogs": index_catalogs,
        }
        hc.atomic_write_text(
            output_dir / "index.json", json.dumps(index, ensure_ascii=False, indent=2) + "\n"
        )
        hc.atomic_write_text(
            output_dir / "health-report.json",
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        )

    # ---- console summary ----------------------------------------------------
    summary = report["summary"]
    if args.no_probe:
        print("已跳过探测（--no-probe），按现有状态重建导出。")
    print(
        f"探测 {summary['probed']} 个唯一地址：{summary['probed_ok']} 正常，"
        f"{summary['probed_failed']} 失败，{summary['probed_blocked']} 受限，"
        f"{summary['probed_skipped']} 跳过"
    )
    print(
        f"唯一地址：{summary['alive']} 可用，{summary['dead']} 已剔除，"
        f"{summary['unknown']} 未检测；非 HTTP {summary['unsupported_urls']} 个"
    )
    print(f"中文名条目：{summary['entries_cjk_names']}/{summary['entries_total']}")
    for item in index_catalogs:
        print(
            f"  {item['key']}: {item['entries']} 条 → 导出 {item['m3u_entries']} 条"
            f"（可用 {item['alive']} / 剔除 {item['dead']} / 中文名 {item['cjk_names']}）"
        )
    if summary["newly_dead"]:
        print(f"新剔除：{summary['newly_dead']}")
    if summary["restored"]:
        print(f"已恢复：{summary['restored']}")
    if write_output:
        print(f"输出目录：{Path(args.output_dir)}")
        print(f"状态文件：{state_path}")
    elif limited:
        print("诊断运行（--limit）：未写入任何文件。")
    else:
        print("已按 --no-write 跳过写入。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        raise SystemExit(130)
