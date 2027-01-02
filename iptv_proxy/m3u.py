from __future__ import annotations

import hashlib
import logging
from pathlib import Path
import re
from typing import Any, Callable
from urllib.parse import quote

from .config import DEFAULT_LOGO_URL_TEMPLATE, SUPPORTED_SCHEMES

log = logging.getLogger("iptv")

_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"')
_EXTM3U_EPG_RE = re.compile(r'(?:x-tvg-url|url-tvg)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.IGNORECASE)

_GENERIC_GROUPS = frozenset({
    "",
    "iptv",
    "default",
    "默认",
    "默认分组",
    "未分组",
    "其他",
    "其它",
    "直播",
    "live",
    "all",
    "全部",
    "频道",
})

_PARENS_SUFFIX_RE = re.compile(r"[\(（][^\)）]*[\)）]")
_QUALITY_SUFFIX_RE = re.compile(
    r"(?:超高清|全高清|蓝光|高清|超清|标清|普清|4K|8K|UHD|FHD|HD|SD|\s)+$",
    re.IGNORECASE,
)
_CCTV_RE = re.compile(r"^cctv[-_\s]*((?:4|8)k|\d+\+?)(.*)$", re.IGNORECASE)
_CETV_RE = re.compile(r"^cetv[-_\s]*(\d+)(.*)$", re.IGNORECASE)

_KIDS_EDU_KEYWORDS = (
    "少儿",
    "卡通",
    "动画",
    "教育",
    "中学生",
    "优优宝贝",
    "cetv",
    "卡酷",
    "金鹰",
    "嘉佳",
    "炫动",
    "哈哈",
    "早教",
    "宝贝",
)

_LOCAL_PREFIXES = (
    "重庆",
    "cqtv",
    "北京",
    "brtv",
    "btv",
    "上海",
    "广东",
    "浙江",
    "江苏",
    "四川",
    "湖南",
    "湖北",
    "山东",
    "福建",
    "河南",
    "河北",
    "陕西",
    "山西",
    "辽宁",
    "吉林",
    "黑龙江",
    "安徽",
    "江西",
    "广西",
    "云南",
    "贵州",
    "海南",
    "甘肃",
    "宁夏",
    "青海",
    "新疆",
    "西藏",
    "内蒙古",
    "天津",
    "深圳",
    "广州",
    "南京",
    "杭州",
    "成都",
    "武汉",
    "西安",
    "长沙",
    "青岛",
    "厦门",
    "大连",
    "苏州",
)

_MOVIE_FEATURE_KEYWORDS = (
    "chc",
    "影院",
    "剧场",
    "影视",
    "电影",
    "纪录",
    "记录",
    "体育",
    "垂钓",
    "茶",
    "交通",
    "财富",
    "时尚",
    "法治",
    "游戏",
    "动漫",
    "金色",
    "探索",
    "求索",
    "欢笑",
    "精彩",
    "戏曲",
    "音乐",
    "财经",
    "兵器",
    "风云",
    "谍战",
    "地理",
    "军事",
    "国学",
    "怀旧",
    "剧迷",
)


def _split_extinf(line: str) -> tuple[str, str]:
    """Split an #EXTINF line at the first comma outside double quotes."""
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            return line[:idx], line[idx + 1:].strip()
    return line, ""


def make_channel_slug(url: str, used_slugs: set[str] | None = None) -> str:
    """Create a deterministic, filesystem-safe slug based on the source URL."""
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
    base = f"ch_{digest}"
    if used_slugs is None:
        return base
    slug = base
    suffix = 2
    while slug in used_slugs:
        slug = f"{base}_{suffix}"
        suffix += 1
    used_slugs.add(slug)
    return slug


# Backward-compatible internal alias
_make_channel_slug = make_channel_slug


def normalize_channel_name(name: str) -> str:
    """Normalize a Chinese IPTV channel name for logo & EPG lookup.

    Examples:
      'CCTV-1高清' -> 'CCTV1'
      'CCTV5+高清' -> 'CCTV5+'
      'CCTV-14少儿高清' -> 'CCTV14'
      '东方卫视4K' -> '东方卫视'
      '都市剧场HD' -> '都市剧场'
      '爱上4K(轮播频道)' -> '爱上4K'
    """
    cleaned = name.strip()
    if not cleaned:
        return ""
    # Strip trailing parenthetical annotations like "(轮播频道)"
    without_parens = _PARENS_SUFFIX_RE.sub("", cleaned).strip()
    if without_parens:
        cleaned = without_parens

    m_cctv = _CCTV_RE.match(cleaned)
    if m_cctv:
        return f"CCTV{m_cctv.group(1).upper()}"

    m_cetv = _CETV_RE.match(cleaned)
    if m_cetv:
        return f"CETV{m_cetv.group(1)}"

    # Strip trailing quality tags unless that would erase the whole name (e.g. "爱上4K")
    stripped = _QUALITY_SUFFIX_RE.sub("", cleaned).strip("-_ ")
    if stripped and len(stripped) >= 2:
        # Don't strip "4K" from "爱上4K" / "CCTV4K"
        if cleaned.lower().endswith("4k") and stripped in {"爱上", "cctv", "CCTV"}:
            return cleaned
        cleaned = stripped

    return cleaned


def channel_match_key(name: str) -> str:
    """Canonical lowercase alphanumeric/CJK key for fuzzy EPG matching."""
    norm = normalize_channel_name(name)
    return re.sub(r"[\s\-_]+", "", norm).lower()


def classify_channel_group(name: str, original_group: str = "") -> str:
    """Assign a clean Chinese IPTV group if original_group is empty or generic."""
    orig = original_group.strip()
    if orig and orig.lower() not in _GENERIC_GROUPS:
        return orig

    text = name.strip()
    low = text.lower()

    if "轮播" in text:
        return "轮播频道"
    if "4k" in low or "8k" in low or "uhd" in low or "2160" in low:
        return "4K频道"
    if "cctv" in low or "cgtn" in low:
        return "央视频道"
    if "卫视" in text:
        return "卫视频道"
    if any(k in low for k in ("教育", "cetv", "中学生")):
        return "少儿教育"
    if any(low.startswith(prefix) for prefix in _LOCAL_PREFIXES):
        return "地方频道"
    if any(k in low for k in _KIDS_EDU_KEYWORDS):
        return "少儿教育"
    if any(k in low for k in _MOVIE_FEATURE_KEYWORDS):
        return "影视特色"
    return "其他频道"


def resolve_channel_metadata(
    ch: dict[str, Any],
    *,
    auto_group: bool = True,
    auto_logo: bool = True,
    logo_url_template: str = DEFAULT_LOGO_URL_TEMPLATE,
    epg_lookup: Callable[[str, str], tuple[str | None, str | None]] | None = None,
    optimize_tvg_name: bool = True,
) -> dict[str, str]:
    """Return effective (tvg-id, tvg-name, tvg-logo, group-title) for a channel without mutating source."""
    ext = ch.get("extras") or {}
    name = ch["name"]
    raw_tvg_id = ext.get("tvg-id", "")
    raw_tvg_name = ext.get("tvg-name", "")
    raw_logo = ext.get("tvg-logo", "")
    raw_group = ext.get("group-title", "")

    effective_group = raw_group
    if auto_group and not ch.get("group_resolved"):
        effective_group = classify_channel_group(name, raw_group)

    epg_name: str | None = None
    epg_icon: str | None = None
    if epg_lookup is not None:
        epg_name, epg_icon = epg_lookup(raw_tvg_name, name)

    ov = ch.get("override") if isinstance(ch.get("override"), dict) else None
    has_custom_tvg_name = bool(ov and ov.get("custom_tvg_name"))
    if has_custom_tvg_name:
        effective_tvg_name = raw_tvg_name
    else:
        effective_tvg_name = (epg_name or raw_tvg_name) if optimize_tvg_name else raw_tvg_name

    effective_logo = raw_logo
    if not effective_logo and auto_logo:
        if epg_icon:
            effective_logo = epg_icon
        elif logo_url_template:
            logo_key = normalize_channel_name(epg_name or raw_tvg_name or name)
            if logo_key:
                effective_logo = logo_url_template.replace("{name}", quote(logo_key, safe="+"))

    result: dict[str, str] = {}
    if raw_tvg_id:
        result["tvg-id"] = raw_tvg_id
    if effective_tvg_name:
        result["tvg-name"] = effective_tvg_name
    if effective_logo:
        result["tvg-logo"] = effective_logo
    if effective_group:
        result["group-title"] = effective_group
    return result


def _detect_playlist_format(lines: list[str]) -> str:
    """Detect whether playlist text is M3U or Chinese IPTV TXT (#genre# / name,url)."""
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("#EXTM3U") or upper.startswith("#EXTINF:"):
            return "m3u"
        if ",#genre#" in line.lower():
            return "txt"
    return "txt"


def _parse_m3u_lines(lines: list[str]) -> tuple[list[dict[str, Any]], str | None]:
    channels: list[dict[str, Any]] = []
    source_epg_url: str | None = None
    used_slugs: set[str] = set()
    pending: dict[str, Any] | None = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        upper = line.upper()
        if upper.startswith("#EXTM3U"):
            m = _EXTM3U_EPG_RE.search(line)
            if m:
                extracted = (m.group(1) or m.group(2) or "").strip()
                if extracted:
                    # Some M3U headers list comma-separated fallback EPG URLs; pick first valid HTTP(S) URL
                    parts = [p.strip() for p in extracted.split(",") if p.strip()]
                    http_parts = [p for p in parts if p.lower().startswith(("http://", "https://"))]
                    source_epg_url = http_parts[0] if http_parts else (parts[0] if parts else None)
            continue

        if upper.startswith("#EXTINF:"):
            meta_part, display = _split_extinf(line)
            extras: dict[str, str] = {}
            user_agent = ""
            referer = ""
            for m in _ATTR_RE.finditer(meta_part):
                key = m.group(1).lower()
                val = m.group(2).strip()
                if key in {"tvg-id", "tvg-name", "tvg-logo", "group-title"} and val:
                    extras[key] = val
                elif key == "http-user-agent" and val:
                    user_agent = val
                elif key in {"http-referrer", "http-referer"} and val:
                    referer = val
            pending = {
                "display": display,
                "extras": extras,
                "user_agent": user_agent,
                "referer": referer,
            }
            continue

        if upper.startswith("#EXTGRP:"):
            grp = line.split(":", 1)[1].strip()
            if pending is not None and grp and not pending["extras"].get("group-title"):
                pending["extras"]["group-title"] = grp
            continue

        if upper.startswith("#EXTVLCOPT:"):
            opt = line.split(":", 1)[1].strip()
            if pending is not None and "=" in opt:
                ok, ov = opt.split("=", 1)
                ok_low = ok.strip().lower()
                ov_clean = ov.strip()
                if ok_low == "http-user-agent" and ov_clean and not pending["user_agent"]:
                    pending["user_agent"] = ov_clean
                elif ok_low in {"http-referrer", "http-referer"} and ov_clean and not pending["referer"]:
                    pending["referer"] = ov_clean
            continue

        if line.startswith("#"):
            # Skip intervening directives like #KODIPROP: or comments
            continue

        if pending is None:
            continue

        url = line
        meta = pending
        pending = None

        if not url.lower().startswith(SUPPORTED_SCHEMES):
            log.warning("Skipping unsupported stream URL: %s", url)
            continue

        slug = make_channel_slug(url, used_slugs)
        name = meta["display"] or meta["extras"].get("tvg-name") or slug
        entry: dict[str, Any] = {
            "slug": slug,
            "name": name,
            "url": url,
            "extras": meta["extras"],
        }
        if meta["user_agent"]:
            entry["user_agent"] = meta["user_agent"]
        if meta["referer"]:
            entry["referer"] = meta["referer"]
        channels.append(entry)

    return channels, source_epg_url


def _parse_txt_lines(lines: list[str], *, allow_bare_urls: bool = False) -> list[dict[str, Any]]:
    """Parse Chinese IPTV TXT format ('Group,#genre#' and 'Name,URL[#URL2]')."""
    channels: list[dict[str, Any]] = []
    used_slugs: set[str] = set()
    current_group = ""

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue

        # Group header: "央视频道,#genre#"
        if ",#genre#" in line.lower():
            grp_part = line.split(",", 1)[0].strip()
            current_group = grp_part
            continue

        if "," in line:
            name_part, url_part = line.split(",", 1)
            name = name_part.strip()
            raw_urls = url_part.strip()
            if not raw_urls:
                continue
            # Support multi-source '#' separated URLs on a single TXT line (common in China IPTV lists)
            # Only split on '#' when the next segment starts with a valid stream scheme
            url_candidates: list[str] = []
            parts = raw_urls.split("#")
            buf = parts[0]
            for nxt in parts[1:]:
                if nxt.strip().lower().startswith(SUPPORTED_SCHEMES):
                    url_candidates.append(buf.strip())
                    buf = nxt
                else:
                    buf = buf + "#" + nxt
            url_candidates.append(buf.strip())

            for candidate in url_candidates:
                # Strip optional "$remark" suffix used in some TVBox/DIYP TXT playlists
                # Only strip '$' when it clearly acts as a trailing label (not inside query parameters)
                clean_url = candidate
                if "$" in clean_url:
                    before_dollar, after_dollar = clean_url.split("$", 1)
                    if (
                        before_dollar.lower().startswith(SUPPORTED_SCHEMES)
                        and after_dollar
                        and not after_dollar.startswith("/")
                        and "&" not in after_dollar
                        and "=" not in after_dollar
                    ):
                        clean_url = before_dollar.strip()
                if not clean_url.lower().startswith(SUPPORTED_SCHEMES):
                    log.warning("Skipping unsupported stream URL: %s", clean_url)
                    continue
                slug = make_channel_slug(clean_url, used_slugs)
                extras: dict[str, str] = {}
                if current_group:
                    extras["group-title"] = current_group
                channels.append({
                    "slug": slug,
                    "name": name or slug,
                    "url": clean_url,
                    "extras": extras,
                })
        elif allow_bare_urls and line.lower().startswith(SUPPORTED_SCHEMES):
            slug = make_channel_slug(line, used_slugs)
            extras = {"group-title": current_group} if current_group else {}
            channels.append({
                "slug": slug,
                "name": slug,
                "url": line,
                "extras": extras,
            })

    return channels


def parse_playlist_text(
    text: str,
    *,
    fmt: str = "auto",
    allow_bare_urls: bool = False,
) -> tuple[list[dict[str, Any]], str | None]:
    """Parse M3U/M3U8 or Chinese IPTV TXT playlist text and return (channels, source_epg_url)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines()
    chosen = fmt.lower().strip() if fmt else "auto"
    if chosen == "auto":
        chosen = _detect_playlist_format(lines)
    if chosen == "m3u":
        return _parse_m3u_lines(lines)
    return _parse_txt_lines(lines, allow_bare_urls=allow_bare_urls), None


def parse_m3u(path: str | Path) -> tuple[list[dict[str, Any]], str | None]:
    """Parse a playlist file (M3U/M3U8 or TXT) and return (channels, source_epg_url)."""
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        text = f.read()
    lines = text.splitlines()
    has_extinf = any(ln.strip().upper().startswith("#EXTINF:") for ln in lines if ln.strip())
    has_genre = any(",#genre#" in ln.lower() for ln in lines if ln.strip())
    if has_extinf:
        return _parse_m3u_lines(lines)
    if has_genre:
        return _parse_txt_lines(lines), None
    if str(path).lower().endswith((".m3u", ".m3u8")):
        return _parse_m3u_lines(lines)
    return _parse_txt_lines(lines), None


def generate_proxy_m3u(
    channels: list[dict[str, Any]],
    base_url: str,
    epg_url: str,
    *,
    auto_group: bool = False,
    auto_logo: bool = False,
    logo_url_template: str = DEFAULT_LOGO_URL_TEMPLATE,
    epg_lookup: Callable[[str, str], tuple[str | None, str | None]] | None = None,
    optimize_tvg_name: bool = True,
) -> str:
    """Generate a standards-compliant M3U pointing to this proxy's endpoints (or direct URLs)."""
    if epg_url:
        safe_epg = epg_url.replace('"', "")
        lines = [f'#EXTM3U x-tvg-url="{safe_epg}"']
    else:
        lines = ["#EXTM3U"]

    for ch in channels:
        if "resolved_extras" in ch and isinstance(ch["resolved_extras"], dict):
            ext = ch["resolved_extras"]
        elif auto_group or auto_logo or epg_lookup is not None:
            ext = resolve_channel_metadata(
                ch,
                auto_group=auto_group,
                auto_logo=auto_logo,
                logo_url_template=logo_url_template,
                epg_lookup=epg_lookup,
                optimize_tvg_name=optimize_tvg_name,
            )
        else:
            ext = ch.get("extras") or {}

        attrs: list[str] = []
        for key in ("tvg-id", "tvg-name", "tvg-logo", "group-title"):
            val = ext.get(key)
            if val:
                safe_val = val.replace('"', "'")
                attrs.append(f'{key}="{safe_val}"')

        extinf = "#EXTINF:-1"
        if attrs:
            extinf += " " + " ".join(attrs)
        extinf += f",{ch['name']}"

        out_url = ch.get("stream_url") or f"{base_url}/{ch['slug']}/index.m3u8"
        lines.append(extinf)
        lines.append(out_url)
        lines.append("")

    return "\n".join(lines)


def generate_proxy_txt(
    channels: list[dict[str, Any]],
    base_url: str,
    *,
    auto_group: bool = False,
    epg_lookup: Callable[[str, str], tuple[str | None, str | None]] | None = None,
    optimize_tvg_name: bool = True,
) -> str:
    """Generate a Chinese IPTV TXT playlist grouped by 'Group,#genre#'."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    group_order: list[str] = []

    for ch in channels:
        if "resolved_extras" in ch and isinstance(ch["resolved_extras"], dict):
            ext = ch["resolved_extras"]
        elif auto_group or epg_lookup is not None:
            ext = resolve_channel_metadata(
                ch,
                auto_group=auto_group,
                auto_logo=False,
                epg_lookup=epg_lookup,
                optimize_tvg_name=optimize_tvg_name,
            )
        else:
            ext = ch.get("extras") or {}

        grp = (ext.get("group-title") or "其他频道").replace(",", " ").strip() or "其他频道"
        if grp not in grouped:
            grouped[grp] = []
            group_order.append(grp)

        clean_name = ch["name"].replace(",", " ").strip() or ch["slug"]
        out_url = ch.get("stream_url") or f"{base_url}/{ch['slug']}/index.m3u8"
        grouped[grp].append((clean_name, out_url))

    lines: list[str] = []
    for grp in group_order:
        lines.append(f"{grp},#genre#")
        for nm, u in grouped[grp]:
            lines.append(f"{nm},{u}")
        lines.append("")

    return "\n".join(lines)
