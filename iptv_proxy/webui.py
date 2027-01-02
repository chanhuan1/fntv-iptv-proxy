from __future__ import annotations

import html
from pathlib import Path
from typing import Any

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def _read_template(name: str) -> str:
    return (_TEMPLATES_DIR / name).read_text(encoding="utf-8")


def render_login_html(
    lockout_info: dict[str, Any] | None = None,
    *,
    max_attempts: int = 3,
    lockout_minutes: int = 10,
) -> str:
    """Render a self-contained, zero-CDN responsive login page for the admin dashboard."""
    info = lockout_info or {}
    init_retry = max(0, int(info.get("retry_after") or 0))
    init_locked = "true" if info.get("locked") and init_retry > 0 else "false"
    max_att = max(1, int(max_attempts))
    lock_min = max(1, int(lockout_minutes))

    tpl = _read_template("login.html")
    return (
        tpl.replace("__MAX_ATTEMPTS__", str(max_att))
        .replace("__LOCKOUT_MINUTES__", str(lock_min))
        .replace("__INIT_RETRY__", str(init_retry))
        .replace("__INIT_LOCKED__", init_locked)
    )


def render_dashboard_html(status: dict[str, Any], *, auth_enabled: bool = False) -> str:
    """Render the zero-CDN modular IPTV management dashboard shell."""
    channels_count = html.escape(str(status.get("channels", 0)))
    active_count = html.escape(str(status.get("active_streams", 0)))
    hwaccel = html.escape(str(status.get("hwaccel", "software")))
    merge_checked = " checked" if status.get("epg_optimize_tvg_name", True) else ""
    logout_btn_html = (
        '<button class="btn danger full-w" id="btn-logout" type="button">退出登录</button>'
        if auth_enabled
        else ""
    )

    tpl = _read_template("dashboard.html")
    return (
        tpl.replace("__CHANNELS_COUNT__", channels_count)
        .replace("__ACTIVE_COUNT__", active_count)
        .replace("__HWACCEL__", hwaccel)
        .replace("__MERGE_CHECKED__", merge_checked)
        .replace("__LOGOUT_BTN__", logout_btn_html)
    )
