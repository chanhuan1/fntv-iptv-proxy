from __future__ import annotations

import html
from typing import Any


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

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录 - IPTV Proxy 运维面板</title>
<style>
  :root {{
    --bg: #0f172a;
    --surface: #1e293b;
    --surface-2: #0b1220;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-2: #0ea5e9;
    --warn: #f59e0b;
    --err: #ef4444;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 20px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 14px;
  }}
  .box {{
    width: 100%;
    max-width: 390px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 26px 24px 22px;
    box-shadow: 0 20px 50px rgba(0,0,0,.45);
  }}
  h1 {{ margin: 0 0 6px; font-size: 20px; font-weight: 700; }}
  .sub {{ margin: 0 0 20px; color: var(--muted); font-size: 13px; }}
  label {{ display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; }}
  .pw-row {{ display: flex; gap: 8px; margin-bottom: 14px; }}
  input[type="password"], input[type="text"] {{
    flex: 1;
    width: 100%;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 10px 12px;
    border-radius: 8px;
    font-size: 14px;
    outline: none;
  }}
  input:focus {{ border-color: var(--accent); }}
  button {{
    appearance: none;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text);
    padding: 9px 14px;
    border-radius: 8px;
    font-size: 14px;
    cursor: pointer;
    transition: background .15s, border-color .15s, opacity .15s;
  }}
  button:hover:not(:disabled) {{ background: #273449; }}
  button:disabled {{ opacity: .55; cursor: not-allowed; }}
  button.primary {{
    width: 100%;
    background: var(--accent-2);
    border-color: var(--accent-2);
    color: #fff;
    font-weight: 600;
    padding: 10px 14px;
  }}
  button.primary:hover:not(:disabled) {{ background: #0284c7; }}
  .msg {{
    display: none;
    margin-bottom: 14px;
    padding: 10px 12px;
    border-radius: 8px;
    font-size: 13px;
    line-height: 1.45;
  }}
  .msg.show {{ display: block; }}
  .msg.err {{ background: rgba(239,68,68,.15); border: 1px solid rgba(239,68,68,.45); color: #fecaca; }}
  .msg.warn {{ background: rgba(245,158,11,.15); border: 1px solid rgba(245,158,11,.45); color: #fde68a; }}
  .hint {{
    margin-top: 14px;
    color: var(--muted);
    font-size: 12px;
    line-height: 1.5;
  }}
</style>
</head>
<body>
<div class="box">
  <h1>IPTV Proxy 后台登录</h1>
  <p class="sub">请输入管理密码进入运维面板</p>
  <div class="msg" id="msg"></div>
  <form id="login-form" autocomplete="off">
    <label for="pw">管理密码</label>
    <div class="pw-row">
      <input type="password" id="pw" name="password" placeholder="输入管理密码" required autofocus>
      <button type="button" id="btn-eye" title="显示/隐藏密码">显示</button>
    </div>
    <button type="submit" class="primary" id="btn-submit">登录</button>
  </form>
  <div class="hint">
    安全策略：每连续 {max_att} 次密码错误将锁定 {lock_min} 分钟（再次连续错误将递增延长 {lock_min} 分钟）。直播订阅与播放不受影响。
  </div>
</div>
<script>
(function() {{
  const form = document.getElementById("login-form");
  const pwInput = document.getElementById("pw");
  const submitBtn = document.getElementById("btn-submit");
  const eyeBtn = document.getElementById("btn-eye");
  const msgEl = document.getElementById("msg");
  let lockTimer = null;
  let lockLeft = {init_retry};

  function fmtCountdown(sec) {{
    sec = Math.max(0, Math.ceil(sec));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? (h + ":" + pad(m) + ":" + pad(s)) : (pad(m) + ":" + pad(s));
  }}

  function showMsg(text, type) {{
    msgEl.textContent = text;
    msgEl.className = "msg show " + type;
  }}

  function clearMsg() {{
    msgEl.className = "msg";
    msgEl.textContent = "";
  }}

  function startLockout(seconds, baseMsg) {{
    clearInterval(lockTimer);
    lockLeft = Math.max(1, Math.ceil(seconds));
    const tick = () => {{
      if (lockLeft <= 0) {{
        clearInterval(lockTimer);
        lockTimer = null;
        submitBtn.disabled = false;
        pwInput.disabled = false;
        submitBtn.textContent = "登录";
        showMsg("锁定已解除，请重新输入管理密码", "warn");
        pwInput.focus();
        return;
      }}
      submitBtn.disabled = true;
      pwInput.disabled = true;
      submitBtn.textContent = "已锁定 (" + fmtCountdown(lockLeft) + ")";
      showMsg((baseMsg ? (baseMsg + " · ") : "登录已临时锁定 · ") + "剩余 " + fmtCountdown(lockLeft), "warn");
      lockLeft -= 1;
    }};
    tick();
    lockTimer = setInterval(tick, 1000);
  }}

  eyeBtn.onclick = () => {{
    const isPw = pwInput.type === "password";
    pwInput.type = isPw ? "text" : "password";
    eyeBtn.textContent = isPw ? "隐藏" : "显示";
    pwInput.focus();
  }};

  form.addEventListener("submit", async (e) => {{
    e.preventDefault();
    if (lockTimer) return;
    const pw = pwInput.value;
    if (!pw) return;
    submitBtn.disabled = true;
    submitBtn.textContent = "验证中...";
    clearMsg();
    try {{
      const r = await fetch("/api/login", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ password: pw }}),
      }});
      const data = await r.json().catch(() => ({{}}));
      if (r.ok && data.ok) {{
        window.location.replace("/");
        return;
      }}
      pwInput.value = "";
      if (r.status === 429 && data.retry_after > 0) {{
        startLockout(data.retry_after, data.error || "密码错误次数过多，已锁定");
      }} else {{
        submitBtn.disabled = false;
        submitBtn.textContent = "登录";
        showMsg(data.error || "密码错误，请重试", "err");
        pwInput.focus();
      }}
    }} catch (err) {{
      submitBtn.disabled = false;
      submitBtn.textContent = "登录";
      showMsg("网络错误，无法连接服务", "err");
    }}
  }});

  if ({init_locked} && lockLeft > 0) {{
    startLockout(lockLeft, "密码错误次数过多，已锁定");
  }}
}})();
</script>
</body>
</html>"""


def render_dashboard_html(status: dict[str, Any], *, auth_enabled: bool = False) -> str:
    """Render a self-contained, zero-CDN responsive Web monitoring & ops dashboard."""
    channels_count = html.escape(str(status.get("channels", 0)))
    active_count = html.escape(str(status.get("active_streams", 0)))
    hwaccel = html.escape(str(status.get("hwaccel", "software")))
    merge_checked = " checked" if status.get("epg_optimize_tvg_name", True) else ""
    logout_btn_html = '\n      <button class="danger" id="btn-logout">退出登录</button>' if auth_enabled else ""

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IPTV Proxy 运维面板</title>
<style>
  :root {{
    --bg: #0f172a;
    --surface: #1e293b;
    --surface-2: #0b1220;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-2: #0ea5e9;
    --ok: #22c55e;
    --warn: #f59e0b;
    --err: #ef4444;
    --radius: 10px;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 14px;
    line-height: 1.5;
  }}
  .wrap {{ max-width: 1280px; margin: 0 auto; padding: 18px 16px 40px; }}
  header {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 16px;
  }}
  .brand h1 {{ margin: 0; font-size: 20px; font-weight: 700; display: flex; align-items: center; gap: 8px; }}
  .brand .sub {{ color: var(--muted); font-size: 12px; margin-top: 2px; }}
  .toolbar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  button, a.btn {{
    appearance: none; border: 1px solid var(--border); background: var(--surface);
    color: var(--text); padding: 6px 12px; border-radius: 7px; font-size: 13px;
    cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; gap: 6px;
    transition: background .15s, border-color .15s;
  }}
  button:hover, a.btn:hover {{ background: #273449; border-color: #475569; }}
  button:disabled {{ opacity: .5; cursor: not-allowed; }}
  button.primary {{ background: var(--accent-2); border-color: var(--accent-2); color: #fff; }}
  button.primary:hover {{ background: #0284c7; }}
  button.danger {{ border-color: rgba(239,68,68,.5); color: #fca5a5; }}
  button.danger:hover {{ background: rgba(239,68,68,.18); }}
  button.sm {{ padding: 4px 8px; font-size: 12px; }}

  .cards {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 12px; margin-bottom: 18px;
  }}
  .card {{
    background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 14px 16px;
  }}
  .card .label {{ color: var(--muted); font-size: 12px; margin-bottom: 6px; }}
  .card .val {{ font-size: 22px; font-weight: 700; }}
  .card .meta {{ color: var(--muted); font-size: 12px; margin-top: 6px; word-break: break-word; }}

  section {{
    background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
    margin-bottom: 16px; overflow: hidden;
  }}
  .sec-head {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--border);
  }}
  .sec-head h2 {{ margin: 0; font-size: 15px; font-weight: 600; }}
  .sec-body {{ padding: 12px 16px; }}

  .controls {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 12px; }}
  input[type="text"], select {{
    background: var(--surface-2); border: 1px solid var(--border); color: var(--text);
    padding: 6px 10px; border-radius: 7px; font-size: 13px; outline: none;
  }}
  input[type="text"]:focus, select:focus {{ border-color: var(--accent); }}
  input[type="text"] {{ min-width: 200px; flex: 1; max-width: 320px; }}

  .table-wrap {{ overflow-x: auto; max-height: 460px; overflow-y: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid rgba(51,65,85,.6); vertical-align: middle; }}
  th {{ position: sticky; top: 0; background: var(--surface); color: var(--muted); font-weight: 600; z-index: 1; }}
  tr:hover td {{ background: rgba(56,189,248,.05); }}

  .badge {{
    display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 600;
    background: rgba(148,163,184,.16); color: var(--text); white-space: nowrap;
  }}
  .badge.ok {{ background: rgba(34,197,94,.18); color: #86efac; }}
  .badge.warn {{ background: rgba(245,158,11,.18); color: #fcd34d; }}
  .badge.err {{ background: rgba(239,68,68,.18); color: #fca5a5; }}
  .badge.info {{ background: rgba(56,189,248,.18); color: #7dd3fc; }}

  .ch-cell {{ display: flex; align-items: center; gap: 8px; }}
  .ch-logo {{ width: 28px; height: 28px; object-fit: contain; border-radius: 4px; background: rgba(255,255,255,.06); flex-shrink: 0; }}
  .slug {{ color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }}
  .empty {{ color: var(--muted); text-align: center; padding: 20px 10px; }}

  .probe-bar {{
    display: none; align-items: center; gap: 10px; padding: 8px 12px; margin-bottom: 10px;
    background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px; font-size: 12px;
  }}
  .probe-bar.show {{ display: flex; flex-wrap: wrap; }}
  .progress {{ flex: 1; min-width: 140px; height: 8px; background: #1e293b; border-radius: 999px; overflow: hidden; }}
  .progress > span {{ display: block; height: 100%; background: var(--accent); width: 0%; transition: width .25s; }}

  .log-box {{
    background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
    height: 280px; overflow-y: auto; padding: 10px 12px; white-space: pre-wrap; word-break: break-word;
  }}
  .log-line {{ padding: 1px 0; }}
  .log-line.WARNING {{ color: #fcd34d; }}
  .log-line.ERROR, .log-line.CRITICAL {{ color: #fca5a5; }}
  .log-line.DEBUG {{ color: #94a3b8; }}

  .toast {{
    position: fixed; right: 16px; bottom: 16px; background: #0284c7; color: #fff;
    padding: 9px 14px; border-radius: 8px; font-size: 13px; opacity: 0; pointer-events: none;
    transition: opacity .2s; z-index: 99; box-shadow: 0 8px 24px rgba(0,0,0,.4);
  }}
  .toast.show {{ opacity: 1; }}
  label.chk {{ display: inline-flex; align-items: center; gap: 5px; color: var(--muted); font-size: 12px; cursor: pointer; }}
  .switch-wrap {{
    display: inline-flex; align-items: center; gap: 8px; padding: 5px 10px;
    background: var(--surface); border: 1px solid var(--border); border-radius: 7px;
    font-size: 13px; color: var(--text); cursor: pointer; user-select: none;
  }}
  .switch-wrap input {{ accent-color: var(--accent-2); width: 15px; height: 15px; cursor: pointer; margin: 0; }}
  .alert-banner {{
    display: none; margin-bottom: 14px; padding: 10px 14px; border-radius: 8px;
    background: rgba(245,158,11,.15); border: 1px solid rgba(245,158,11,.45); color: #fde68a; font-size: 13px;
  }}
  .alert-banner.show {{ display: block; }}
  .client-list {{ display: flex; flex-wrap: wrap; gap: 4px; }}
  .metric-row {{ display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }}

  .preset-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
    gap: 10px;
  }}
  .preset-card {{
    text-align: left; display: flex; flex-direction: column; align-items: flex-start; gap: 5px;
    padding: 12px 14px; border-radius: 9px; background: var(--surface-2);
    border: 1px solid var(--border); color: var(--text); cursor: pointer;
    transition: border-color .15s, background .15s, box-shadow .15s;
  }}
  .preset-card:hover {{ border-color: #64748b; background: #131f33; }}
  .preset-card.active {{
    border-color: var(--accent); background: rgba(14,165,233,.13);
    box-shadow: 0 0 0 1px rgba(56,189,248,.28);
  }}
  .preset-card .p-head {{
    width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }}
  .preset-card .p-title {{ font-size: 14px; font-weight: 700; }}
  .preset-card .p-desc {{ color: var(--muted); font-size: 12px; line-height: 1.45; }}
  .persist-note {{
    display: none; margin-top: 10px; padding: 8px 12px; border-radius: 7px; font-size: 12px;
    background: rgba(245,158,11,.13); border: 1px solid rgba(245,158,11,.38); color: #fde68a;
  }}
  .persist-note.show {{ display: block; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1>IPTV Proxy</h1>
      <div class="sub" id="summary-line">{channels_count} channels, {active_count} active streams (hwaccel: {hwaccel})</div>
    </div>
    <div class="toolbar">
      <button class="primary" id="btn-copy-m3u">复制 M3U 订阅地址</button>
      <a class="btn" href="/iptv.m3u" target="_blank">/iptv.m3u</a>
      <a class="btn" href="/epg.xml" target="_blank">/epg.xml</a>
      <a class="btn" href="/health" target="_blank">/health</a>
      <button id="btn-reload">重载 M3U</button>
      <button id="btn-epg">刷新 EPG</button>
      <label class="switch-wrap" title="开启后按 EPG 对齐 tvg-name（飞牛会将高清/标清合并为同一频道的多线路）；关闭则高清与标清独立显示为不同频道。切换后需在飞牛影视刷新直播源生效。">
        <input type="checkbox" id="chk-merge-lines"{merge_checked}>
        <span>合并同名线路</span>
      </label>
      <label class="chk"><input type="checkbox" id="chk-auto" checked> 自动刷新(3s)</label>{logout_btn_html}
    </div>
  </header>

  <div class="alert-banner" id="https-warn"></div>

  <div class="cards">
    <div class="card">
      <div class="label">频道总数</div>
      <div class="val" id="card-channels">{channels_count}</div>
      <div class="meta" id="card-channels-meta">加载中...</div>
    </div>
    <div class="card">
      <div class="label">实时转码流 / 出站带宽</div>
      <div class="val" id="card-streams">{active_count}</div>
      <div class="meta" id="card-streams-meta">-</div>
    </div>
    <div class="card">
      <div class="label">系统资源 (CPU / 内存 / HLS)</div>
      <div class="val" id="card-sys">-</div>
      <div class="meta" id="card-sys-meta">-</div>
    </div>
    <div class="card">
      <div class="label">硬件加速 / 分辨率上限</div>
      <div class="val" id="card-hw">{hwaccel}</div>
      <div class="meta" id="card-hw-meta">-</div>
    </div>
    <div class="card">
      <div class="label">本地 EPG 缓存</div>
      <div class="val" id="card-epg">-</div>
      <div class="meta" id="card-epg-meta">-</div>
    </div>
  </div>

  <section>
    <div class="sec-head">
      <h2>播放防抖预设</h2>
      <div class="toolbar">
        <span class="slug" id="preset-eff-summary">切换预设将无缝平滑重启当前活跃流</span>
        <button class="sm" id="btn-preset-env" style="display:none;">恢复环境变量默认</button>
      </div>
    </div>
    <div class="sec-body">
      <div class="preset-grid" id="preset-grid"></div>
      <div class="persist-note" id="persist-note"></div>
    </div>
  </section>

  <section>
    <div class="sec-head">
      <h2>实时活跃流</h2>
      <span class="slug" id="streams-updated"></span>
    </div>
    <div class="sec-body">
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>频道</th>
              <th>编码 / 性能</th>
              <th>码率 / 资源</th>
              <th>观看客户端</th>
              <th>运行 / 空闲</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="streams-body">
            <tr><td colspan="6" class="empty">当前没有正在播放的频道</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <section>
    <div class="sec-head">
      <h2>最近观看记录</h2>
      <div class="toolbar">
        <span class="slug" id="history-count"></span>
        <button class="sm" id="btn-clear-history">清空记录</button>
      </div>
    </div>
    <div class="sec-body">
      <div class="table-wrap" style="max-height:260px;">
        <table>
          <thead>
            <tr>
              <th>开始时间</th>
              <th>频道</th>
              <th>客户端 IP</th>
              <th>编码 / 码率</th>
              <th>时长 / 流量</th>
              <th>结束原因</th>
            </tr>
          </thead>
          <tbody id="history-body">
            <tr><td colspan="6" class="empty">暂无观看记录</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <section>
    <div class="sec-head">
      <h2>频道列表与测活</h2>
      <div class="toolbar">
        <button class="sm" id="btn-probe-filtered">检测当前筛选</button>
        <button class="sm primary" id="btn-probe-all">全量测活</button>
        <button class="sm danger" id="btn-probe-cancel" disabled>停止测活</button>
      </div>
    </div>
    <div class="sec-body">
      <div class="probe-bar" id="probe-bar">
        <span id="probe-text">测活中...</span>
        <div class="progress"><span id="probe-fill"></span></div>
      </div>
      <div class="controls">
        <input type="text" id="ch-search" placeholder="搜索频道名 / 分组 / slug...">
        <select id="ch-group"><option value="">全部分组</option></select>
        <select id="ch-probe-filter">
          <option value="">全部状态</option>
          <option value="ok">仅可用</option>
          <option value="fail">仅失效</option>
          <option value="untested">未检测</option>
        </select>
        <span class="slug" id="ch-count-label"></span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>频道</th>
              <th>分组</th>
              <th>EPG 名称</th>
              <th>测活结果</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="channels-body">
            <tr><td colspan="5" class="empty">正在加载频道列表...</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <section>
    <div class="sec-head">
      <h2>实时日志（最近记录）</h2>
      <div class="toolbar">
        <select id="log-level">
          <option value="ALL">全部级别</option>
          <option value="INFO">INFO+</option>
          <option value="WARNING">WARNING+</option>
          <option value="ERROR">ERROR</option>
        </select>
        <input type="text" id="log-filter" placeholder="过滤日志关键字..." style="min-width:160px;max-width:220px;">
        <label class="chk"><input type="checkbox" id="chk-log-tail" checked> 跟随底部</label>
      </div>
    </div>
    <div class="sec-body">
      <div class="log-box" id="log-box">正在加载日志...</div>
    </div>
  </section>
</div>
<div class="toast" id="toast"></div>

<script>
(function() {{
  const state = {{
    channels: [],
    status: null,
    history: [],
    logs: [],
    timer: null,
    refreshing: false,
    refreshPending: false,
    switchingProfile: false,
    groupsSig: "",
    channelsSig: "",
    historySig: "",
    logsSig: "",
    presetsSig: "",
  }};

  const $ = (id) => document.getElementById(id);

  function showToast(msg) {{
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("show"), 2200);
  }}

  async function copyText(text, label) {{
    try {{
      if (navigator.clipboard && navigator.clipboard.writeText) {{
        await navigator.clipboard.writeText(text);
      }} else {{
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }}
      showToast("已复制" + label);
    }} catch (e) {{
      showToast("复制失败，请手动复制");
    }}
  }}

  function fmtDur(sec) {{
    sec = Math.max(0, Math.round(sec || 0));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    if (h > 0) return h + "h" + m + "m" + s + "s";
    if (m > 0) return m + "m" + s + "s";
    return s + "s";
  }}

  function fmtTime(epoch) {{
    if (!epoch) return "未更新";
    const d = new Date(epoch * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return d.getFullYear() + "-" + pad(d.getMonth()+1) + "-" + pad(d.getDate()) + " " +
           pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }}

  function makeBadge(text, cls) {{
    const span = document.createElement("span");
    span.className = "badge" + (cls ? " " + cls : "");
    span.textContent = text;
    return span;
  }}

  async function fetchJson(url, opts) {{
    const r = await fetch(url, opts);
    if (r.status === 401) {{
      window.location.replace("/login");
      throw new Error("Unauthorized");
    }}
    if (!r.ok) throw new Error("HTTP " + r.status);
    return await r.json();
  }}

  function fmtBitrate(kbps) {{
    if (!kbps || kbps <= 0) return "-";
    if (kbps >= 1000) return (kbps / 1000).toFixed(2) + " Mbps";
    return Math.round(kbps) + " kbps";
  }}

  function fmtReason(r) {{
    const map = {{
      "idle timeout": "空闲自动停止",
      "manual stop": "手动停止",
      "evicted": "并发上限淘汰",
      "evicted or dead": "并发淘汰/退出",
      "dead": "异常退出",
      "shutdown": "服务停止",
      "channel removed or updated": "频道变更",
      "startup failed or timed out": "启动失败/超时",
      "stall recovery": "假死自动自愈",
      "stall limit reached": "多次假死冷却",
      "playback profile changed": "切换预设无缝重启",
    }};
    return map[r] || r || "-";
  }}

  async function selectPlaybackProfile(profileId, label) {{
    if (state.switchingProfile) return;
    state.switchingProfile = true;
    for (const btn of $("preset-grid").querySelectorAll("button")) btn.disabled = true;
    $("btn-preset-env").disabled = true;
    try {{
      const r = await fetchJson("/api/settings", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ playback_profile: profileId }}),
      }});
      const suffix = r.persisted === false ? "（只读挂载，仅本次运行生效）" : "";
      if (r.restarted_streams > 0) {{
        showToast("已切换至「" + label + "」，正在无缝重启 " + r.restarted_streams + " 路活跃流" + suffix);
      }} else {{
        showToast("已切换至「" + label + "」" + suffix);
      }}
      await refreshAll(true);
    }} catch (e) {{
      showToast("切换预设失败");
    }} finally {{
      state.switchingProfile = false;
      for (const btn of $("preset-grid").querySelectorAll("button")) btn.disabled = false;
      $("btn-preset-env").disabled = false;
    }}
  }}

  function renderPresets(st) {{
    const profiles = st.playback_profiles || [];
    const active = st.playback_profile || "balanced";
    const eff = st.effective_playback || {{}};
    const storage = st.settings_storage || {{}};

    const effParts = [];
    effParts.push(eff.max_height > 0 ? ("≤" + eff.max_height + "p") : "原分辨率");
    if (eff.hls_time) {{
      effParts.push("切片 " + (eff.hls_init_time || 1) + "s/" + eff.hls_time + "s · 起播 " + (eff.hls_ready_segments || 2) + " 片");
    }}
    if (eff.maxrate) {{
      effParts.push((eff.vaapi_bitrate ? ("均值 " + eff.vaapi_bitrate + " / ") : "") + "峰值 " + eff.maxrate);
    }}
    if (eff.stall_timeout > 0) {{
      effParts.push("假死 " + Math.round(eff.stall_timeout) + "s 自愈");
    }}
    const prefix = active === "env" ? "当前生效（环境变量）：" : "当前生效：";
    $("preset-eff-summary").textContent = prefix + effParts.join(" · ");

    const envBtn = $("btn-preset-env");
    if (st.has_custom_playback_env && active !== "env") {{
      envBtn.style.display = "";
      envBtn.textContent = "恢复环境变量默认";
    }} else {{
      envBtn.style.display = "none";
    }}

    const noteEl = $("persist-note");
    if (storage && storage.writable === false) {{
      noteEl.textContent =
        "提示：当前配置目录不可写（" + (storage.path || "/config/settings.json") +
        "），面板修改仅本次运行生效；如需重启保留，请在 docker-compose.yml 中移除 /config 挂载的 :ro 或确保写权限。";
      noteEl.classList.add("show");
    }} else {{
      noteEl.classList.remove("show");
    }}

    const sig = active + "|" + JSON.stringify(profiles);
    if (sig === state.presetsSig) return;
    state.presetsSig = sig;

    const grid = $("preset-grid");
    grid.textContent = "";
    for (const p of profiles) {{
      const isAct = p.id === active;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "preset-card" + (isAct ? " active" : "");
      btn.disabled = state.switchingProfile;

      const head = document.createElement("div");
      head.className = "p-head";
      const title = document.createElement("span");
      title.className = "p-title";
      title.textContent = p.label;
      head.appendChild(title);
      if (isAct) {{
        head.appendChild(makeBadge("当前生效", "info"));
      }}
      btn.appendChild(head);

      const desc = document.createElement("div");
      desc.className = "p-desc";
      desc.textContent = p.desc;
      btn.appendChild(desc);

      btn.onclick = () => {{
        if (!isAct) selectPlaybackProfile(p.id, p.label);
      }};
      grid.appendChild(btn);
    }}
  }}

  function renderStatus(st) {{
    state.status = st;
    const warnEl = $("https-warn");
    if (window.location.protocol === "https:" && st.effective_base_url && st.effective_base_url.startsWith("http://")) {{
      warnEl.textContent = "提醒：当前通过 HTTPS 访问面板，但代理识别到的地址为 " + st.effective_base_url +
        "（反代可能未传递 X-Forwarded-Proto: https）。为避免飞牛网页端被 Mixed Content 拦截，请在环境变量中设置 PUBLIC_BASE_URL=" +
        window.location.origin;
      warnEl.classList.add("show");
    }} else {{
      warnEl.classList.remove("show");
    }}

    $("summary-line").textContent =
      st.channels + " channels, " + st.active_streams + " active streams (hwaccel: " + st.hwaccel + ")";
    $("card-channels").textContent = String(st.channels);

    const sys = st.system || {{}};
    const entries = Object.entries(st.streams || {{}});
    const uniqueClients = new Set();
    for (const [, info] of entries) {{
      for (const c of (info.clients || [])) uniqueClients.add(c.ip);
    }}
    const bwText = sys.egress_mbps >= 0.05
      ? (sys.egress_mbps.toFixed(2) + " Mbps")
      : ((sys.egress_kbps || 0).toFixed(0) + " kbps");
    $("card-streams").textContent = st.active_streams + " / " + st.max_concurrent;
    $("card-streams-meta").textContent =
      "出站 " + bwText + " · 在线 " + uniqueClients.size + " 台设备 · 累计 " + (sys.total_sent_mb || 0) + " MB";

    const cpuStr = sys.cpu_pct != null ? ("CPU " + sys.cpu_pct + "%") : "CPU -";
    $("card-sys").textContent = cpuStr;
    const memPart = sys.proc_rss_mb != null
      ? ("进程 " + sys.proc_rss_mb + " MB" + (sys.mem_used_mb != null ? " / 容器 " + sys.mem_used_mb + " MB" : ""))
      : (sys.mem_used_mb != null ? ("内存 " + sys.mem_used_mb + (sys.mem_total_mb ? "/" + sys.mem_total_mb : "") + " MB") : "内存 -");
    const hlsPart = "HLS " + (sys.hls_used_mb || 0) + (sys.hls_total_mb ? "/" + Math.round(sys.hls_total_mb) : "") + " MB";
    $("card-sys-meta").textContent = memPart + " · " + hlsPart;

    const hwLabelMap = {{
      vaapi_full: "VAAPI 全硬解+硬编",
      vaapi: "VAAPI 硬编",
      software: "CPU 软编",
    }};
    $("card-hw").textContent = hwLabelMap[st.hwaccel] || st.hwaccel;
    $("card-hw-meta").textContent = st.max_height > 0
      ? "4K/超高分辨率自动限制 ≤" + st.max_height + "p"
      : "保持源分辨率";
    renderPresets(st);

    if (typeof st.epg_optimize_tvg_name === "boolean" && !$("chk-merge-lines").disabled) {{
      $("chk-merge-lines").checked = st.epg_optimize_tvg_name;
    }}
    const epg = st.epg || {{}};
    if (!epg.enabled) {{
      $("card-epg").textContent = "已关闭";
      $("card-epg-meta").textContent = "EPG_PROXY=false";
    }} else if (epg.cached) {{
      $("card-epg").textContent = epg.channels_indexed + " 频道";
      $("card-epg-meta").textContent = epg.size_kb + " KB · " + fmtTime(epg.updated_at);
    }} else {{
      $("card-epg").textContent = epg.error ? "拉取失败" : "等待拉取";
      $("card-epg-meta").textContent = epg.error || (epg.source_url || "未配置 EPG_URL");
    }}

    const job = st.probe_job || {{}};
    const bar = $("probe-bar");
    const showBar = job.running || (job.total > 0 && job.completed > 0);
    bar.classList.toggle("show", !!showBar);
    $("btn-probe-cancel").disabled = !job.running;
    $("btn-probe-all").disabled = !!job.running;
    $("btn-probe-filtered").disabled = !!job.running;
    if (showBar) {{
      const pct = job.total > 0 ? Math.round((job.completed / job.total) * 100) : 0;
      $("probe-fill").style.width = pct + "%";
      $("probe-text").textContent = (job.running ? "测活进行中: " : (job.cancelled ? "测活已取消: " : "最近测活完成: ")) +
        job.completed + "/" + job.total + "（可用 " + job.ok + " · 失效 " + job.failed + "）";
    }}

    const tbody = $("streams-body");
    tbody.textContent = "";
    if (entries.length === 0) {{
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty";
      td.textContent = "当前没有正在播放的频道";
      tr.appendChild(td);
      tbody.appendChild(tr);
    }} else {{
      for (const [slug, info] of entries) {{
        const tr = document.createElement("tr");

        const tdName = document.createElement("td");
        const title = document.createElement("div");
        title.style.fontWeight = "600";
        title.textContent = (info.name || slug) + " ";
        title.appendChild(makeBadge(info.ready ? "播放中" : "启动中", info.ready ? "ok" : "warn"));
        if (info.stall_restarts > 0) {{
          title.appendChild(document.createTextNode(" "));
          title.appendChild(makeBadge("自愈 " + info.stall_restarts + "次", "warn"));
        }}
        const sub = document.createElement("div");
        sub.className = "slug";
        sub.textContent = slug + (info.group ? " · " + info.group : "");
        tdName.appendChild(title);
        tdName.appendChild(sub);
        if (info.stderr_tail && info.stderr_tail.length > 0) {{
          const errDiv = document.createElement("div");
          errDiv.className = "slug";
          errDiv.style.color = "#fcd34d";
          errDiv.textContent = "ffmpeg: " + info.stderr_tail[info.stderr_tail.length - 1];
          tdName.appendChild(errDiv);
        }}
        tr.appendChild(tdName);

        const tdPerf = document.createElement("td");
        const row1 = document.createElement("div");
        row1.className = "metric-row";
        row1.appendChild(makeBadge(info.video + " / " + info.audio, "info"));
        if (info.fps != null) {{
          row1.appendChild(makeBadge(info.fps + " fps", ""));
        }}
        if (info.speed != null) {{
          const spCls = info.speed < 0.95 ? "warn" : "ok";
          row1.appendChild(makeBadge(info.speed.toFixed(2) + "x", spCls));
        }}
        tdPerf.appendChild(row1);
        if (info.drop_frames > 0) {{
          const df = document.createElement("div");
          df.className = "slug";
          df.style.color = "#fcd34d";
          df.textContent = "丢帧: " + info.drop_frames;
          tdPerf.appendChild(df);
        }}
        tr.appendChild(tdPerf);

        const tdRes = document.createElement("td");
        const brDiv = document.createElement("div");
        brDiv.style.fontWeight = "600";
        brDiv.textContent = fmtBitrate(info.bitrate_kbps);
        const procSub = document.createElement("div");
        procSub.className = "slug";
        const parts = [];
        if (info.cpu_pct != null) parts.push("CPU " + info.cpu_pct + "%");
        if (info.mem_mb != null) parts.push(info.mem_mb + " MB");
        if (info.bytes_served_mb > 0) parts.push("已传 " + info.bytes_served_mb + " MB");
        procSub.textContent = parts.length ? parts.join(" · ") : "-";
        tdRes.appendChild(brDiv);
        tdRes.appendChild(procSub);
        tr.appendChild(tdRes);

        const tdClients = document.createElement("td");
        const cList = info.clients || [];
        if (cList.length === 0) {{
          tdClients.className = "slug";
          tdClients.textContent = "-";
        }} else {{
          const wrapC = document.createElement("div");
          wrapC.className = "client-list";
          for (const c of cList) {{
            wrapC.appendChild(makeBadge(c.ip, ""));
          }}
          tdClients.appendChild(wrapC);
        }}
        tr.appendChild(tdClients);

        const tdTime = document.createElement("td");
        tdTime.textContent = fmtDur(info.uptime_s) + " / 空闲 " + fmtDur(info.idle_s);
        tr.appendChild(tdTime);

        const tdAct = document.createElement("td");
        const stopBtn = document.createElement("button");
        stopBtn.className = "sm danger";
        stopBtn.textContent = "停止";
        stopBtn.onclick = async () => {{
          stopBtn.disabled = true;
          try {{
            await fetchJson("/api/streams/" + encodeURIComponent(slug) + "/stop", {{ method: "POST" }});
            showToast("已停止 " + (info.name || slug));
            refreshAll(true);
          }} catch (e) {{
            showToast("停止失败");
            stopBtn.disabled = false;
          }}
        }};
        tdAct.appendChild(stopBtn);
        tr.appendChild(tdAct);

        tbody.appendChild(tr);
      }}
    }}
    $("streams-updated").textContent = "更新于 " + fmtTime(Date.now() / 1000);
  }}

  function renderHistory() {{
    const list = state.history || [];
    $("history-count").textContent = list.length > 0 ? ("共 " + list.length + " 条") : "";
    const sig = JSON.stringify(list);
    if (sig === state.historySig) return;
    state.historySig = sig;
    const tbody = $("history-body");
    tbody.textContent = "";
    if (list.length === 0) {{
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty";
      td.textContent = "暂无观看记录";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }}
    for (const item of list) {{
      const tr = document.createElement("tr");

      const tdTs = document.createElement("td");
      tdTs.className = "slug";
      tdTs.textContent = fmtTime(item.started_at);
      tr.appendChild(tdTs);

      const tdCh = document.createElement("td");
      const nm = document.createElement("div");
      nm.style.fontWeight = "500";
      nm.textContent = item.name || item.slug;
      tdCh.appendChild(nm);
      if (item.group) {{
        const grp = document.createElement("div");
        grp.className = "slug";
        grp.textContent = item.group;
        tdCh.appendChild(grp);
      }}
      tr.appendChild(tdCh);

      const tdCli = document.createElement("td");
      const cliArr = item.clients || [];
      if (cliArr.length === 0) {{
        tdCli.className = "slug";
        tdCli.textContent = "-";
      }} else {{
        const wrapC = document.createElement("div");
        wrapC.className = "client-list";
        for (const ip of cliArr) wrapC.appendChild(makeBadge(ip, ""));
        tdCli.appendChild(wrapC);
      }}
      tr.appendChild(tdCli);

      const tdCodec = document.createElement("td");
      tdCodec.appendChild(makeBadge(item.video + "/" + item.audio, "info"));
      if (item.bitrate_kbps) {{
        const br = document.createElement("div");
        br.className = "slug";
        br.textContent = fmtBitrate(item.bitrate_kbps);
        tdCodec.appendChild(br);
      }}
      tr.appendChild(tdCodec);

      const tdDur = document.createElement("td");
      tdDur.textContent = fmtDur(item.duration_s) + (item.bytes_served_mb > 0 ? (" · " + item.bytes_served_mb + " MB") : "");
      tr.appendChild(tdDur);

      const tdReason = document.createElement("td");
      tdReason.className = "slug";
      tdReason.textContent = fmtReason(item.reason);
      if (item.stall_restarts > 0) {{
        tdReason.appendChild(document.createTextNode(" "));
        tdReason.appendChild(makeBadge("自愈 " + item.stall_restarts + "次", "warn"));
      }}
      tr.appendChild(tdReason);

      tbody.appendChild(tr);
    }}
  }}

  function getFilteredChannels() {{
    const q = $("ch-search").value.trim().toLowerCase();
    const grp = $("ch-group").value;
    const pf = $("ch-probe-filter").value;
    return state.channels.filter((ch) => {{
      if (grp && ch.group !== grp) return false;
      if (pf === "ok" && !(ch.probe && ch.probe.ok)) return false;
      if (pf === "fail" && !(ch.probe && !ch.probe.ok)) return false;
      if (pf === "untested" && ch.probe) return false;
      if (q) {{
        const hay = (ch.name + " " + ch.slug + " " + ch.group + " " + ch.tvg_name).toLowerCase();
        if (!hay.includes(q)) return false;
      }}
      return true;
    }});
  }}

  function renderChannels() {{
    let okCount = 0, failCount = 0;
    const groups = new Map();
    for (const ch of state.channels) {{
      groups.set(ch.group || "未分组", (groups.get(ch.group || "未分组") || 0) + 1);
      if (ch.probe) {{
        if (ch.probe.ok) okCount++;
        else failCount++;
      }}
    }}
    $("card-channels-meta").textContent =
      groups.size + " 个分组" + (okCount + failCount > 0 ? " · 测活 可用 " + okCount + " / 失效 " + failCount : "");

    const sel = $("ch-group");
    const groupsSig = state.channels.length + "|" + [...groups.entries()].map(([g, c]) => g + ":" + c).join("|");
    if (groupsSig !== state.groupsSig) {{
      state.groupsSig = groupsSig;
      const curVal = sel.value;
      sel.textContent = "";
      const optAll = document.createElement("option");
      optAll.value = "";
      optAll.textContent = "全部分组 (" + state.channels.length + ")";
      sel.appendChild(optAll);
      for (const [g, cnt] of groups.entries()) {{
        const o = document.createElement("option");
        o.value = g;
        o.textContent = g + " (" + cnt + ")";
        sel.appendChild(o);
      }}
      if ([...sel.options].some((o) => o.value === curVal)) sel.value = curVal;
    }}

    const list = getFilteredChannels();
    $("ch-count-label").textContent = "显示 " + list.length + " / " + state.channels.length;

    const channelsSig = JSON.stringify(list);
    if (channelsSig === state.channelsSig) return;
    state.channelsSig = channelsSig;

    const tbody = $("channels-body");
    tbody.textContent = "";
    if (list.length === 0) {{
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.className = "empty";
      td.textContent = "没有匹配的频道";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }}

    for (const ch of list) {{
      const tr = document.createElement("tr");

      const tdCh = document.createElement("td");
      const box = document.createElement("div");
      box.className = "ch-cell";
      if (ch.tvg_logo && /^https?:\\/\\//i.test(ch.tvg_logo)) {{
        const img = document.createElement("img");
        img.className = "ch-logo";
        img.src = ch.tvg_logo;
        img.alt = "";
        img.loading = "lazy";
        img.referrerPolicy = "no-referrer";
        img.onerror = () => {{ img.style.display = "none"; }};
        box.appendChild(img);
      }}
      const txt = document.createElement("div");
      const nm = document.createElement("div");
      nm.textContent = ch.name;
      nm.style.fontWeight = ch.active ? "700" : "500";
      if (ch.active) {{
        nm.appendChild(document.createTextNode(" "));
        nm.appendChild(makeBadge("播放中", "ok"));
      }}
      const sl = document.createElement("div");
      sl.className = "slug";
      sl.textContent = ch.slug;
      txt.appendChild(nm);
      txt.appendChild(sl);
      box.appendChild(txt);
      tdCh.appendChild(box);
      tr.appendChild(tdCh);

      const tdGrp = document.createElement("td");
      tdGrp.appendChild(makeBadge(ch.group || "-", ""));
      tr.appendChild(tdGrp);

      const tdEpg = document.createElement("td");
      tdEpg.className = "slug";
      tdEpg.textContent = ch.tvg_name || "-";
      tr.appendChild(tdEpg);

      const tdProbe = document.createElement("td");
      if (!ch.probe) {{
        tdProbe.appendChild(makeBadge("未检测", ""));
      }} else if (ch.probe.ok) {{
        const res = ch.probe.height ? (ch.probe.height + "p ") : "";
        const vc = ch.probe.video_codec || "?";
        const ac = ch.probe.audio_codec || "?";
        const ms = ch.probe.latency_ms ? (" " + ch.probe.latency_ms + "ms") : "";
        tdProbe.appendChild(makeBadge(res + vc + "/" + ac + ms, "ok"));
      }} else {{
        const b = makeBadge("失效", "err");
        b.title = ch.probe.error || "不可用";
        tdProbe.appendChild(b);
        if (ch.probe.error) {{
          const errTxt = document.createElement("div");
          errTxt.className = "slug";
          errTxt.style.color = "#fca5a5";
          errTxt.textContent = ch.probe.error.slice(0, 60);
          tdProbe.appendChild(errTxt);
        }}
      }}
      tr.appendChild(tdProbe);

      const tdAct = document.createElement("td");
      const wrapBtn = document.createElement("div");
      wrapBtn.className = "toolbar";
      const copyBtn = document.createElement("button");
      copyBtn.className = "sm";
      copyBtn.textContent = "复制链接";
      copyBtn.onclick = () => copyText(ch.hls_url, " " + ch.name + " 播放链接");
      const probeBtn = document.createElement("button");
      probeBtn.className = "sm";
      probeBtn.textContent = "测活";
      probeBtn.onclick = async () => {{
        try {{
          const r = await fetchJson("/api/probe", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ slugs: [ch.slug] }}),
          }});
          showToast(r.already_running ? "已有测活任务进行中，请先停止或等待完成" : ("已开始检测 " + ch.name));
          setTimeout(() => refreshAll(true), 500);
        }} catch (e) {{
          showToast("启动测活失败");
        }}
      }};
      wrapBtn.appendChild(copyBtn);
      wrapBtn.appendChild(probeBtn);
      tdAct.appendChild(wrapBtn);
      tr.appendChild(tdAct);

      tbody.appendChild(tr);
    }}
  }}

  function renderLogs() {{
    const q = $("log-filter").value.trim().toLowerCase();
    const filtered = q
      ? state.logs.filter((e) => (e.ts + " " + e.level + " " + e.message).toLowerCase().includes(q))
      : state.logs;
    const sig = JSON.stringify(filtered);
    if (sig === state.logsSig) return;
    state.logsSig = sig;

    const box = $("log-box");
    const wasBottom = Math.abs(box.scrollHeight - box.clientHeight - box.scrollTop) < 30;
    box.textContent = "";

    if (filtered.length === 0) {{
      box.textContent = "暂无匹配的日志";
      return;
    }}
    const frag = document.createDocumentFragment();
    for (const e of filtered) {{
      const div = document.createElement("div");
      div.className = "log-line " + e.level;
      div.textContent = e.ts + " " + e.level + " " + e.message;
      frag.appendChild(div);
    }}
    box.appendChild(frag);
    if ($("chk-log-tail").checked && wasBottom) {{
      box.scrollTop = box.scrollHeight;
    }}
  }}

  async function refreshAll(manual) {{
    if (state.refreshing) {{
      if (manual) state.refreshPending = true;
      return;
    }}
    state.refreshing = true;
    try {{
      const lvl = $("log-level").value;
      const [st, chResp, histResp, logResp] = await Promise.all([
        fetchJson("/api/status"),
        fetchJson("/api/channels"),
        fetchJson("/api/history?limit=50"),
        fetchJson("/api/logs?level=" + encodeURIComponent(lvl) + "&limit=200"),
      ]);
      renderStatus(st);
      state.channels = chResp.channels || [];
      renderChannels();
      state.history = histResp.entries || [];
      renderHistory();
      state.logs = logResp.entries || [];
      renderLogs();
    }} catch (e) {{
      // Keep UI responsive if transient error occurs
    }} finally {{
      state.refreshing = false;
      if (state.refreshPending) {{
        state.refreshPending = false;
        refreshAll(false);
      }}
    }}
  }}

  $("btn-copy-m3u").onclick = () => copyText(window.location.origin + "/iptv.m3u", " M3U 订阅地址");
  $("btn-reload").onclick = async () => {{
    try {{
      const r = await fetchJson("/api/reload", {{ method: "POST" }});
      showToast("M3U 已重载：" + r.channels + " 个频道");
      refreshAll(true);
    }} catch (e) {{ showToast("重载失败"); }}
  }};
  $("btn-epg").onclick = async () => {{
    $("btn-epg").disabled = true;
    try {{
      const r = await fetchJson("/api/epg/refresh", {{ method: "POST" }});
      showToast(r.ok ? "EPG 刷新成功" : "EPG 刷新失败");
      refreshAll(true);
    }} catch (e) {{ showToast("EPG 刷新失败"); }}
    finally {{ $("btn-epg").disabled = false; }}
  }};
  $("chk-merge-lines").addEventListener("change", async () => {{
    const enabled = $("chk-merge-lines").checked;
    $("chk-merge-lines").disabled = true;
    try {{
      const r = await fetchJson("/api/settings", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ epg_optimize_tvg_name: enabled }}),
      }});
      $("chk-merge-lines").checked = !!r.epg_optimize_tvg_name;
      const suffix = r.persisted === false ? "（只读挂载，仅本次运行生效）" : "";
      showToast((enabled
        ? "已开启线路合并，请在飞牛影视刷新直播源"
        : "已关闭线路合并（高清/标清独立显示），请在飞牛影视刷新直播源") + suffix);
      refreshAll(true);
    }} catch (e) {{
      $("chk-merge-lines").checked = !enabled;
      showToast("切换失败");
    }} finally {{
      $("chk-merge-lines").disabled = false;
    }}
  }});
  $("btn-preset-env").onclick = () => selectPlaybackProfile("env", "环境变量默认");
  const logoutBtn = $("btn-logout");
  if (logoutBtn) {{
    logoutBtn.onclick = async () => {{
      logoutBtn.disabled = true;
      try {{
        await fetch("/api/logout", {{ method: "POST" }});
      }} catch (e) {{}}
      window.location.replace("/login");
    }};
  }}
  $("btn-probe-all").onclick = async () => {{
    try {{
      const r = await fetchJson("/api/probe", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{}}),
      }});
      showToast(r.already_running ? "已有测活任务进行中" : "已启动全量低并发测活");
      refreshAll(true);
    }} catch (e) {{ showToast("启动测活失败"); }}
  }};
  $("btn-probe-filtered").onclick = async () => {{
    const slugs = getFilteredChannels().map((c) => c.slug);
    if (!slugs.length) {{ showToast("当前筛选结果为空"); return; }}
    try {{
      const r = await fetchJson("/api/probe", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ slugs }}),
      }});
      showToast(r.already_running ? "已有测活任务进行中" : ("已启动 " + slugs.length + " 个频道测活"));
      refreshAll(true);
    }} catch (e) {{ showToast("启动测活失败"); }}
  }};
  $("btn-probe-cancel").onclick = async () => {{
    try {{
      await fetchJson("/api/probe/cancel", {{ method: "POST" }});
      showToast("正在取消测活");
      refreshAll(true);
    }} catch (e) {{ showToast("取消失败"); }}
  }};
  $("btn-clear-history").onclick = async () => {{
    try {{
      await fetchJson("/api/history/clear", {{ method: "POST" }});
      showToast("已清空观看记录");
      refreshAll(true);
    }} catch (e) {{ showToast("清空失败"); }}
  }};

  $("ch-search").addEventListener("input", renderChannels);
  $("ch-group").addEventListener("change", renderChannels);
  $("ch-probe-filter").addEventListener("change", renderChannels);
  $("log-level").addEventListener("change", () => refreshAll(true));
  $("log-filter").addEventListener("input", renderLogs);

  function schedule() {{
    clearInterval(state.timer);
    if ($("chk-auto").checked) {{
      state.timer = setInterval(() => {{
        if (!document.hidden) refreshAll(false);
      }}, 3000);
    }}
  }}
  $("chk-auto").addEventListener("change", schedule);
  document.addEventListener("visibilitychange", () => {{
    if (!document.hidden && $("chk-auto").checked) refreshAll(false);
  }});

  refreshAll(false);
  schedule();
}})();
</script>
</body>
</html>"""
