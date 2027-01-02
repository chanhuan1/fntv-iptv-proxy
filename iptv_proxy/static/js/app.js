(function() {
  "use strict";

  const VIEW_TITLES = {
    overview: "概览与监控",
    sources: "播放源管理",
    channels: "频道与分组",
    subscriptions: "订阅分发",
    settings: "系统设置",
    logs: "实时日志",
  };

  const MODE_LABELS = {
    ffmpeg: "FFmpeg 代理",
    http_proxy: "HTTP 转发",
    direct: "直连",
  };

  const SOURCE_TYPE_LABELS = {
    local: "本地文件",
    remote: "远程订阅",
    upload: "上传文件",
    manual: "手动维护",
  };

  const HIDE_REASON_LABELS = {
    manual_disabled: "已手动隐藏",
    group_disabled: "分组已停用",
    auto_hidden_dead: "连续测活失败自动隐藏",
    filter_rule: "命中关键词黑名单",
  };

  const PAGE_SIZE = 100;

  const state = {
    view: "overview",
    chSubtab: "list",
    status: null,
    sources: [],
    channels: [],
    groups: [],
    filters: [],
    subsData: null,
    history: [],
    logs: [],
    settingsData: null,
    settingsOriginal: {},
    selectedSlugs: new Set(),
    page: 1,
    timer: null,
    refreshing: false,
    refreshPending: false,
    switchingProfile: false,
    wizardShownOnce: false,
    wizardStep: 1,
    editingSourceOrigRaw: "",
    hlsInstance: null,
    previewSlug: null,
    sigs: {
      presets: "",
      history: "",
      logs: "",
      groupsOpt: "",
      sourcesOpt: "",
      channelsPage: "",
    },
  };

  const $ = (id) => document.getElementById(id);

  function showToast(msg, isErr) {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast show" + (isErr ? " err" : "");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("show"), 2600);
  }

  async function copyText(text, label) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      showToast("已复制" + (label || ""));
    } catch (e) {
      showToast("复制失败，请手动复制", true);
    }
  }

  async function fetchJson(url, opts) {
    const r = await fetch(url, opts);
    if (r.status === 401) {
      window.location.replace("/login");
      throw new Error("Unauthorized");
    }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      throw new Error(data.error || ("HTTP " + r.status));
    }
    return data;
  }

  function makeBadge(text, cls) {
    const span = document.createElement("span");
    span.className = "badge" + (cls ? " " + cls : "");
    span.textContent = text;
    return span;
  }

  function fmtDur(sec) {
    sec = Math.max(0, Math.round(sec || 0));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    if (h > 0) return h + "h" + m + "m" + s + "s";
    if (m > 0) return m + "m" + s + "s";
    return s + "s";
  }

  function fmtTime(epoch) {
    if (!epoch) return "未更新";
    const d = new Date(epoch * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }

  function fmtBitrate(kbps) {
    if (!kbps || kbps <= 0) return "-";
    if (kbps >= 1000) return (kbps / 1000).toFixed(2) + " Mbps";
    return Math.round(kbps) + " kbps";
  }

  function fmtReason(r) {
    const map = {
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
    };
    return map[r] || r || "-";
  }

  function openModal(id) {
    const el = $(id);
    if (el) el.classList.add("show");
  }

  function closeModal(id) {
    const el = $(id);
    if (el) el.classList.remove("show");
    if (id === "modal-player") {
      teardownPlayer();
    }
  }

  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.getAttribute("data-close")));
  });
  document.querySelectorAll(".modal-mask").forEach((mask) => {
    mask.addEventListener("click", (e) => {
      if (e.target === mask && mask.id !== "modal-wizard") closeModal(mask.id);
    });
  });

  // ------------------------------------------------------------------
  // Navigation & Sidebar
  // ------------------------------------------------------------------
  function closeMobileSidebar() {
    $("sidebar").classList.remove("open");
    $("sidebar-backdrop").classList.remove("show");
  }

  $("btn-menu").onclick = () => {
    $("sidebar").classList.toggle("open");
    $("sidebar-backdrop").classList.toggle("show");
  };
  $("sidebar-backdrop").onclick = closeMobileSidebar;

  function switchView(viewName) {
    if (!VIEW_TITLES[viewName]) return;
    state.view = viewName;
    $("page-title").textContent = VIEW_TITLES[viewName];
    document.querySelectorAll("#sb-nav .nav-item").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-view") === viewName);
    });
    document.querySelectorAll(".view").forEach((v) => {
      v.classList.toggle("active", v.id === "view-" + viewName);
    });
    closeMobileSidebar();
    loadActiveViewData(true);
  }

  document.querySelectorAll("#sb-nav .nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.getAttribute("data-view")));
  });

  document.querySelectorAll("#ch-subtabs .subtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.chSubtab = btn.getAttribute("data-subtab");
      document.querySelectorAll("#ch-subtabs .subtab").forEach((b) => {
        b.classList.toggle("active", b.getAttribute("data-subtab") === state.chSubtab);
      });
      document.querySelectorAll(".subview").forEach((v) => {
        v.classList.toggle("active", v.id === "subview-" + state.chSubtab);
      });
      if (state.chSubtab === "groups") loadGroups();
      if (state.chSubtab === "filters") loadFilters();
    });
  });

  // ------------------------------------------------------------------
  // Overview: Status, Presets, Streams, History
  // ------------------------------------------------------------------
  async function selectPlaybackProfile(profileId, label) {
    if (state.switchingProfile) return;
    state.switchingProfile = true;
    for (const btn of $("preset-grid").querySelectorAll("button")) btn.disabled = true;
    $("btn-preset-env").disabled = true;
    try {
      const r = await fetchJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ playback_profile: profileId }),
      });
      const suffix = r.persisted === false ? "（只读挂载，仅本次运行生效）" : "";
      if (r.restarted_streams > 0) {
        showToast("已切换至「" + label + "」，正在无缝重启 " + r.restarted_streams + " 路活跃流" + suffix);
      } else {
        showToast("已切换至「" + label + "」" + suffix);
      }
      await refreshAll(true);
    } catch (e) {
      showToast("切换预设失败：" + e.message, true);
    } finally {
      state.switchingProfile = false;
      for (const btn of $("preset-grid").querySelectorAll("button")) btn.disabled = false;
      $("btn-preset-env").disabled = false;
    }
  }

  function renderPresets(st) {
    const profiles = st.playback_profiles || [];
    const active = st.playback_profile || "balanced";
    const eff = st.effective_playback || {};
    const storage = st.settings_storage || {};

    const effParts = [];
    effParts.push(eff.max_height > 0 ? ("≤" + eff.max_height + "p") : "原分辨率");
    if (eff.hls_time) {
      effParts.push("切片 " + (eff.hls_init_time || 1) + "s/" + eff.hls_time + "s · 起播 " + (eff.hls_ready_segments || 2) + " 片");
    }
    if (eff.maxrate) {
      effParts.push((eff.vaapi_bitrate ? ("均值 " + eff.vaapi_bitrate + " / ") : "") + "峰值 " + eff.maxrate);
    }
    if (eff.stall_timeout > 0) {
      effParts.push("假死 " + Math.round(eff.stall_timeout) + "s 自愈");
    }
    const prefix = active === "env" ? "当前生效（环境变量）：" : (active === "custom" ? "当前生效（自定义参数）：" : "当前生效：");
    $("preset-eff-summary").textContent = prefix + effParts.join(" · ");

    const envBtn = $("btn-preset-env");
    if (st.has_custom_playback_env && active !== "env") {
      envBtn.style.display = "";
    } else {
      envBtn.style.display = "none";
    }

    const noteEl = $("persist-note");
    const roWarn = $("ro-warn");
    if (storage && storage.writable === false) {
      const msg = "提示：配置目录不可写（" + (storage.db_path || storage.path || "/config") +
        "），面板修改仅本次运行生效；如需持久化请在 docker-compose.yml 中移除 /config 的 :ro。";
      noteEl.textContent = msg;
      noteEl.classList.add("show");
      roWarn.textContent = msg;
      roWarn.classList.add("show");
    } else {
      noteEl.classList.remove("show");
      roWarn.classList.remove("show");
    }

    const sig = active + "|" + JSON.stringify(profiles);
    if (sig === state.sigs.presets) return;
    state.sigs.presets = sig;

    const grid = $("preset-grid");
    grid.textContent = "";
    for (const p of profiles) {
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
      if (isAct) head.appendChild(makeBadge("当前生效", "info"));
      btn.appendChild(head);

      const desc = document.createElement("div");
      desc.className = "p-desc";
      desc.textContent = p.desc;
      btn.appendChild(desc);

      btn.onclick = () => {
        if (!isAct) selectPlaybackProfile(p.id, p.label);
      };
      grid.appendChild(btn);
    }
  }

  function renderStatus(st) {
    state.status = st;

    const warnEl = $("https-warn");
    if (window.location.protocol === "https:" && st.effective_base_url && st.effective_base_url.startsWith("http://")) {
      warnEl.textContent = "提醒：当前通过 HTTPS 访问面板，但识别到的地址为 " + st.effective_base_url +
        "（反代可能未转发 X-Forwarded-Proto: https）。建议在「系统设置」中填写对外访问地址 " + window.location.origin;
      warnEl.classList.add("show");
    } else {
      warnEl.classList.remove("show");
    }

    $("summary-line").textContent =
      st.channels + " channels, " + st.active_streams + " active streams (hwaccel: " + st.hwaccel + ")";
    $("nav-badge-streams").textContent = String(st.active_streams);
    $("nav-badge-sources").textContent = String(st.sources_total || 0);
    $("nav-badge-channels").textContent = String(st.channels);

    $("card-channels").textContent = String(st.channels);
    const hiddenTxt = st.hidden_channels > 0 ? (" · 隐藏 " + st.hidden_channels) : "";
    $("card-channels-meta").textContent =
      "已启用 " + (st.sources_enabled || 0) + "/" + (st.sources_total || 0) + " 个源" + hiddenTxt;

    const sys = st.system || {};
    const entries = Object.entries(st.streams || {});
    const uniqueClients = new Set();
    for (const [, info] of entries) {
      for (const c of (info.clients || [])) uniqueClients.add(c.ip);
    }
    const bwText = sys.egress_mbps >= 0.05
      ? (sys.egress_mbps.toFixed(2) + " Mbps")
      : ((sys.egress_kbps || 0).toFixed(0) + " kbps");
    $("card-streams").textContent = st.active_streams + " / " + st.max_concurrent;
    $("card-streams-meta").textContent =
      "出站 " + bwText + " · 在线 " + uniqueClients.size + " 台 · 累计 " + (sys.total_sent_mb || 0) + " MB";

    $("card-sys").textContent = sys.cpu_pct != null ? ("CPU " + sys.cpu_pct + "%") : "CPU -";
    const memPart = sys.proc_rss_mb != null
      ? ("进程 " + sys.proc_rss_mb + " MB" + (sys.mem_used_mb != null ? " / 容器 " + sys.mem_used_mb + " MB" : ""))
      : (sys.mem_used_mb != null ? ("内存 " + sys.mem_used_mb + " MB") : "内存 -");
    const hlsPart = "HLS " + (sys.hls_used_mb || 0) + (sys.hls_total_mb ? "/" + Math.round(sys.hls_total_mb) : "") + " MB";
    $("card-sys-meta").textContent = memPart + " · " + hlsPart;

    const hwLabelMap = { vaapi_full: "VAAPI 全硬解+硬编", vaapi: "VAAPI 硬编", software: "CPU 软编" };
    $("card-hw").textContent = hwLabelMap[st.hwaccel] || st.hwaccel;
    $("card-hw-meta").textContent = st.max_height > 0 ? ("4K 自动限制 ≤" + st.max_height + "p") : "保持源分辨率";
    renderPresets(st);

    if (typeof st.epg_optimize_tvg_name === "boolean" && !$("chk-merge-lines").disabled) {
      $("chk-merge-lines").checked = st.epg_optimize_tvg_name;
    }

    const epg = st.epg || {};
    if (!epg.enabled) {
      $("card-epg").textContent = "已关闭";
      $("card-epg-meta").textContent = "可在系统设置中开启";
    } else if (epg.cached) {
      $("card-epg").textContent = epg.channels_indexed + " 频道";
      $("card-epg-meta").textContent = epg.size_kb + " KB · " + fmtTime(epg.updated_at);
    } else {
      $("card-epg").textContent = epg.error ? "拉取失败" : "等待拉取";
      $("card-epg-meta").textContent = epg.error || (epg.source_url || "未配置 EPG");
    }

    const job = st.probe_job || {};
    const bar = $("probe-bar");
    const showBar = job.running || (job.total > 0 && job.completed > 0);
    bar.classList.toggle("show", !!showBar);
    $("btn-probe-cancel").disabled = !job.running;
    $("btn-probe-all").disabled = !!job.running;
    $("btn-probe-filtered").disabled = !!job.running;
    if (showBar) {
      const pct = job.total > 0 ? Math.round((job.completed / job.total) * 100) : 0;
      $("probe-fill").style.width = pct + "%";
      $("probe-text").textContent =
        (job.running ? "测活进行中: " : (job.cancelled ? "测活已取消: " : "最近测活完成: ")) +
        job.completed + "/" + job.total + "（可用 " + job.ok + " · 失效 " + job.failed + "）";
    }

    // Active streams table
    const tbody = $("streams-body");
    tbody.textContent = "";
    if (entries.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty";
      td.textContent = "当前没有正在播放的频道";
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      for (const [slug, info] of entries) {
        const tr = document.createElement("tr");

        const tdName = document.createElement("td");
        const title = document.createElement("div");
        title.style.fontWeight = "600";
        title.textContent = (info.name || slug) + " ";
        title.appendChild(makeBadge(info.ready ? "播放中" : "启动中", info.ready ? "ok" : "warn"));
        if (info.stall_restarts > 0) {
          title.appendChild(document.createTextNode(" "));
          title.appendChild(makeBadge("自愈 " + info.stall_restarts + "次", "warn"));
        }
        const sub = document.createElement("div");
        sub.className = "slug";
        sub.textContent = slug + (info.group ? " · " + info.group : "");
        tdName.appendChild(title);
        tdName.appendChild(sub);
        if (info.stderr_tail && info.stderr_tail.length > 0) {
          const errDiv = document.createElement("div");
          errDiv.className = "slug";
          errDiv.style.color = "#fcd34d";
          errDiv.textContent = "ffmpeg: " + info.stderr_tail[info.stderr_tail.length - 1];
          tdName.appendChild(errDiv);
        }
        tr.appendChild(tdName);

        const tdPerf = document.createElement("td");
        const row1 = document.createElement("div");
        row1.className = "metric-row";
        row1.appendChild(makeBadge(info.video + " / " + info.audio, "info"));
        if (info.fps != null) row1.appendChild(makeBadge(info.fps + " fps", ""));
        if (info.speed != null) row1.appendChild(makeBadge(info.speed.toFixed(2) + "x", info.speed < 0.95 ? "warn" : "ok"));
        tdPerf.appendChild(row1);
        if (info.drop_frames > 0) {
          const df = document.createElement("div");
          df.className = "slug";
          df.style.color = "#fcd34d";
          df.textContent = "丢帧: " + info.drop_frames;
          tdPerf.appendChild(df);
        }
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
        if (!cList.length) {
          tdClients.className = "slug";
          tdClients.textContent = "-";
        } else {
          const wrapC = document.createElement("div");
          wrapC.className = "client-list";
          for (const c of cList) wrapC.appendChild(makeBadge(c.ip, ""));
          tdClients.appendChild(wrapC);
        }
        tr.appendChild(tdClients);

        const tdTime = document.createElement("td");
        tdTime.textContent = fmtDur(info.uptime_s) + " / 空闲 " + fmtDur(info.idle_s);
        tr.appendChild(tdTime);

        const tdAct = document.createElement("td");
        const stopBtn = document.createElement("button");
        stopBtn.type = "button";
        stopBtn.className = "btn sm danger";
        stopBtn.textContent = "停止";
        stopBtn.onclick = async () => {
          stopBtn.disabled = true;
          try {
            await fetchJson("/api/streams/" + encodeURIComponent(slug) + "/stop", { method: "POST" });
            showToast("已停止 " + (info.name || slug));
            refreshAll(true);
          } catch (e) {
            showToast("停止失败", true);
            stopBtn.disabled = false;
          }
        };
        tdAct.appendChild(stopBtn);
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      }
    }
    $("streams-updated").textContent = "更新于 " + fmtTime(Date.now() / 1000);

    // Trigger onboarding wizard once on fresh deployment
    if (st.needs_setup && !state.wizardShownOnce) {
      state.wizardShownOnce = true;
      openWizard();
    }

    // Dynamically show/hide logout button when Web password is toggled at runtime
    const footer = document.querySelector(".sb-footer");
    if (st.auth_enabled && !$("btn-logout") && footer) {
      const lb = document.createElement("button");
      lb.type = "button";
      lb.className = "btn danger full-w";
      lb.id = "btn-logout";
      lb.textContent = "退出登录";
      lb.onclick = async () => {
        lb.disabled = true;
        try { await fetch("/api/logout", { method: "POST" }); } catch (e) {}
        window.location.replace("/login");
      };
      footer.appendChild(lb);
    } else if (!st.auth_enabled && $("btn-logout")) {
      $("btn-logout").remove();
    }
  }

  function renderHistory() {
    const list = state.history || [];
    $("history-count").textContent = list.length > 0 ? ("共 " + list.length + " 条") : "";
    const sig = JSON.stringify(list);
    if (sig === state.sigs.history) return;
    state.sigs.history = sig;
    const tbody = $("history-body");
    tbody.textContent = "";
    if (!list.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty";
      td.textContent = "暂无观看记录";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    for (const item of list) {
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
      if (item.group) {
        const g = document.createElement("div");
        g.className = "slug";
        g.textContent = item.group;
        tdCh.appendChild(g);
      }
      tr.appendChild(tdCh);

      const tdCli = document.createElement("td");
      const cliArr = item.clients || [];
      if (!cliArr.length) {
        tdCli.className = "slug";
        tdCli.textContent = "-";
      } else {
        const wrapC = document.createElement("div");
        wrapC.className = "client-list";
        for (const ip of cliArr) wrapC.appendChild(makeBadge(ip, ""));
        tdCli.appendChild(wrapC);
      }
      tr.appendChild(tdCli);

      const tdCodec = document.createElement("td");
      tdCodec.appendChild(makeBadge(item.video + "/" + item.audio, "info"));
      if (item.bitrate_kbps) {
        const br = document.createElement("div");
        br.className = "slug";
        br.textContent = fmtBitrate(item.bitrate_kbps);
        tdCodec.appendChild(br);
      }
      tr.appendChild(tdCodec);

      const tdDur = document.createElement("td");
      tdDur.textContent = fmtDur(item.duration_s) + (item.bytes_served_mb > 0 ? (" · " + item.bytes_served_mb + " MB") : "");
      tr.appendChild(tdDur);

      const tdReason = document.createElement("td");
      tdReason.className = "slug";
      tdReason.textContent = fmtReason(item.reason);
      if (item.stall_restarts > 0) {
        tdReason.appendChild(document.createTextNode(" "));
        tdReason.appendChild(makeBadge("自愈 " + item.stall_restarts + "次", "warn"));
      }
      tr.appendChild(tdReason);
      tbody.appendChild(tr);
    }
  }

  // ------------------------------------------------------------------
  // Sources View & Modal
  // ------------------------------------------------------------------
  async function loadSources() {
    try {
      const data = await fetchJson("/api/sources");
      state.sources = data.sources || [];
      renderSources();
    } catch (e) {
      showToast("加载播放源失败：" + e.message, true);
    }
  }

  function renderSources() {
    const tbody = $("sources-body");
    tbody.textContent = "";
    if (!state.sources.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.className = "empty";
      td.textContent = "暂无播放源，请点击右上角「+ 添加播放源」上传 M3U/TXT 文件或填写远程订阅地址";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    state.sources.forEach((src, idx) => {
      const tr = document.createElement("tr");
      if (!src.enabled) tr.classList.add("row-hidden");

      const tdPri = document.createElement("td");
      const pWrap = document.createElement("div");
      pWrap.className = "toolbar";
      const upBtn = document.createElement("button");
      upBtn.type = "button";
      upBtn.className = "btn sm";
      upBtn.textContent = "↑";
      upBtn.disabled = idx === 0;
      upBtn.onclick = () => moveSource(idx, -1);
      const dnBtn = document.createElement("button");
      dnBtn.type = "button";
      dnBtn.className = "btn sm";
      dnBtn.textContent = "↓";
      dnBtn.disabled = idx === state.sources.length - 1;
      dnBtn.onclick = () => moveSource(idx, 1);
      pWrap.appendChild(upBtn);
      pWrap.appendChild(dnBtn);
      tdPri.appendChild(pWrap);
      tr.appendChild(tdPri);

      const tdName = document.createElement("td");
      const nmRow = document.createElement("div");
      nmRow.style.fontWeight = "600";
      nmRow.textContent = src.name + " ";
      const typeCls = src.source_type === "remote" ? "info" : (src.source_type === "local" ? "purple" : "");
      nmRow.appendChild(makeBadge(SOURCE_TYPE_LABELS[src.source_type] || src.source_type, typeCls));
      tdName.appendChild(nmRow);
      if (src.url_masked) {
        const uDiv = document.createElement("div");
        uDiv.className = "slug";
        uDiv.textContent = src.url_masked.slice(0, 80);
        tdName.appendChild(uDiv);
      }
      if (src.last_error) {
        const errDiv = document.createElement("div");
        errDiv.className = "slug";
        errDiv.style.color = "#fca5a5";
        errDiv.textContent = "错误: " + src.last_error.slice(0, 90);
        tdName.appendChild(errDiv);
      }
      tr.appendChild(tdName);

      const tdMode = document.createElement("td");
      const mCls = src.proxy_mode === "direct" ? "ok" : (src.proxy_mode === "http_proxy" ? "warn" : "info");
      tdMode.appendChild(makeBadge(MODE_LABELS[src.proxy_mode] || src.proxy_mode, mCls));
      if (src.video_mode || src.audio_mode) {
        const sub = document.createElement("div");
        sub.className = "slug";
        sub.textContent = "v:" + (src.video_mode || "默认") + " / a:" + (src.audio_mode || "默认");
        tdMode.appendChild(sub);
      }
      tr.appendChild(tdMode);

      const tdCnt = document.createElement("td");
      tdCnt.textContent = String(src.channel_count || 0);
      tr.appendChild(tdCnt);

      const tdSync = document.createElement("td");
      const ivTxt = src.source_type === "remote"
        ? (src.refresh_interval_hours > 0 ? ("每 " + src.refresh_interval_hours + "h 自动刷新") : "手动刷新")
        : (src.source_type === "local" ? "文件热加载" : "静态托管");
      const d1 = document.createElement("div");
      d1.textContent = ivTxt;
      const d2 = document.createElement("div");
      d2.className = "slug";
      d2.textContent = src.last_updated_at ? fmtTime(src.last_updated_at) : "-";
      tdSync.appendChild(d1);
      tdSync.appendChild(d2);
      tr.appendChild(tdSync);

      const tdEn = document.createElement("td");
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = !!src.enabled;
      chk.onchange = async () => {
        try {
          await fetchJson("/api/sources/" + encodeURIComponent(src.id), {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: chk.checked }),
          });
          showToast(src.name + (chk.checked ? " 已启用" : " 已停用"));
          await loadSources();
          await refreshAll(true);
        } catch (e) {
          chk.checked = !chk.checked;
          showToast("切换失败：" + e.message, true);
        }
      };
      tdEn.appendChild(chk);
      tr.appendChild(tdEn);

      const tdAct = document.createElement("td");
      const actWrap = document.createElement("div");
      actWrap.className = "toolbar";
      if (src.source_type === "remote" || src.source_type === "local") {
        const rfBtn = document.createElement("button");
        rfBtn.type = "button";
        rfBtn.className = "btn sm";
        rfBtn.textContent = src.refreshing ? "刷新中..." : "刷新";
        rfBtn.disabled = !!src.refreshing;
        rfBtn.onclick = async () => {
          rfBtn.disabled = true;
          rfBtn.textContent = "刷新中...";
          try {
            const res = await fetchJson("/api/sources/" + encodeURIComponent(src.id) + "/refresh", { method: "POST" });
            showToast(src.name + " 刷新成功" + (res.channels != null ? ("（" + res.channels + " 个频道）") : ""));
          } catch (e) {
            showToast("刷新失败：" + e.message, true);
          } finally {
            await loadSources();
            await refreshAll(true);
          }
        };
        actWrap.appendChild(rfBtn);
      }

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn sm";
      editBtn.textContent = "编辑";
      editBtn.onclick = () => openEditSource(src.id);
      actWrap.appendChild(editBtn);

      if (src.id !== "builtin_local") {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn sm danger";
        delBtn.textContent = "删除";
        delBtn.onclick = async () => {
          if (!confirm("确定删除播放源「" + src.name + "」及其关联频道？")) return;
          try {
            await fetchJson("/api/sources/" + encodeURIComponent(src.id), { method: "DELETE" });
            showToast("已删除播放源 " + src.name);
            await loadSources();
            await refreshAll(true);
          } catch (e) {
            showToast("删除失败：" + e.message, true);
          }
        };
        actWrap.appendChild(delBtn);
      }
      tdAct.appendChild(actWrap);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  }

  async function moveSource(idx, delta) {
    const arr = state.sources.map((s) => s.id);
    const swap = idx + delta;
    if (swap < 0 || swap >= arr.length) return;
    [arr[idx], arr[swap]] = [arr[swap], arr[idx]];
    try {
      await fetchJson("/api/sources/reorder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source_ids: arr }),
      });
      await loadSources();
      showToast("播放源优先级已更新");
    } catch (e) {
      showToast("更新排序失败：" + e.message, true);
    }
  }

  function updateSourceModalFields() {
    const t = $("src-type").value;
    $("src-remote-wrap").style.display = t === "remote" ? "" : "none";
    $("src-interval-wrap").style.display = t === "remote" ? "" : "none";
    $("src-upload-wrap").style.display = (t === "upload" || t === "manual") ? "" : "none";
  }
  $("src-type").addEventListener("change", updateSourceModalFields);

  function openAddSource() {
    $("modal-source-title").textContent = "添加播放源";
    $("src-id").value = "";
    state.editingSourceOrigRaw = "";
    $("src-type").disabled = false;
    $("src-type").value = "remote";
    $("src-name").value = "";
    $("src-url").value = "";
    $("src-interval").value = "24";
    $("src-file").value = "";
    $("src-raw").value = "";
    $("src-proxy-mode").value = "ffmpeg";
    $("src-priority").value = "";
    $("src-video-mode").value = "";
    $("src-audio-mode").value = "";
    $("src-ua").value = "";
    $("src-referer").value = "";
    updateSourceModalFields();
    openModal("modal-source");
  }

  async function openEditSource(sourceId) {
    try {
      const data = await fetchJson("/api/sources/" + encodeURIComponent(sourceId));
      const src = data.source;
      $("modal-source-title").textContent = "编辑播放源 - " + src.name;
      $("src-id").value = src.id;
      $("src-type").value = src.source_type;
      $("src-type").disabled = true;
      $("src-name").value = src.name || "";
      $("src-url").value = src.url || "";
      $("src-interval").value = String(src.refresh_interval_hours || 0);
      $("src-file").value = "";
      state.editingSourceOrigRaw = src.raw_content || "";
      $("src-raw").value = state.editingSourceOrigRaw;
      $("src-proxy-mode").value = src.proxy_mode || "ffmpeg";
      $("src-priority").value = String(src.priority || "");
      $("src-video-mode").value = src.video_mode || "";
      $("src-audio-mode").value = src.audio_mode || "";
      $("src-ua").value = src.user_agent || "";
      $("src-referer").value = src.referer || "";

      $("src-remote-wrap").style.display = src.source_type === "remote" ? "" : "none";
      $("src-interval-wrap").style.display = src.source_type === "remote" ? "" : "none";
      $("src-upload-wrap").style.display = src.source_type === "upload" ? "" : "none";
      openModal("modal-source");
    } catch (e) {
      showToast("加载播放源详情失败：" + e.message, true);
    }
  }

  $("btn-add-source").onclick = openAddSource;
  $("btn-refresh-all-sources").onclick = async () => {
    const remotes = state.sources.filter((s) => s.enabled && s.source_type === "remote");
    if (!remotes.length) {
      showToast("当前没有已启用的远程订阅源");
      return;
    }
    showToast("开始刷新 " + remotes.length + " 个远程源...");
    let ok = 0;
    for (const s of remotes) {
      try {
        await fetchJson("/api/sources/" + encodeURIComponent(s.id) + "/refresh", { method: "POST" });
        ok++;
      } catch (e) {}
    }
    showToast("远程源刷新完成：" + ok + "/" + remotes.length + " 成功");
    await loadSources();
    await refreshAll(true);
  };

  $("form-source").addEventListener("submit", async (e) => {
    e.preventDefault();
    const sid = $("src-id").value.trim();
    const stype = $("src-type").value;
    const btn = $("btn-submit-source");
    btn.disabled = true;
    btn.textContent = "保存中...";
    try {
      const fileInput = $("src-file");
      const hasFile = fileInput.files && fileInput.files.length > 0;
      const endpoint = sid ? ("/api/sources/" + encodeURIComponent(sid)) : "/api/sources";
      const method = sid ? "PUT" : "POST";

      if (hasFile) {
        const fd = new FormData();
        fd.append("file", fileInput.files[0]);
        fd.append("name", $("src-name").value.trim());
        fd.append("source_type", stype);
        fd.append("proxy_mode", $("src-proxy-mode").value);
        if ($("src-priority").value.trim()) fd.append("priority", $("src-priority").value.trim());
        fd.append("video_mode", $("src-video-mode").value);
        fd.append("audio_mode", $("src-audio-mode").value);
        fd.append("user_agent", $("src-ua").value.trim());
        fd.append("referer", $("src-referer").value.trim());
        await fetchJson(endpoint, { method, body: fd });
      } else {
        const payload = {
          name: $("src-name").value.trim(),
          source_type: stype,
          proxy_mode: $("src-proxy-mode").value,
          video_mode: $("src-video-mode").value,
          audio_mode: $("src-audio-mode").value,
          user_agent: $("src-ua").value.trim(),
          referer: $("src-referer").value.trim(),
        };
        if ($("src-priority").value.trim()) payload.priority = Number($("src-priority").value);
        if (stype === "remote") {
          payload.url = $("src-url").value.trim();
          payload.refresh_interval_hours = Number($("src-interval").value || 0);
        }
        const curRaw = $("src-raw").value;
        if (
          (!sid && (stype === "upload" || stype === "manual") && curRaw.trim()) ||
          (sid && stype === "upload" && curRaw !== state.editingSourceOrigRaw)
        ) {
          payload.raw_content = curRaw;
        }
        await fetchJson(endpoint, {
          method,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      }
      closeModal("modal-source");
      showToast(sid ? "播放源已更新" : "播放源已添加");
      await loadSources();
      await refreshAll(true);
    } catch (err) {
      showToast("保存失败：" + err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "保存播放源";
    }
  });

  // ------------------------------------------------------------------
  // Channels List, Batch Actions, Add/Edit, Preview Player
  // ------------------------------------------------------------------
  async function loadChannels() {
    try {
      const data = await fetchJson("/api/channels?include_hidden=1");
      state.channels = data.channels || [];
      renderChannels();
    } catch (e) {
      // ignore transient poll error
    }
  }

  function getFilteredChannels() {
    const q = $("ch-search").value.trim().toLowerCase();
    const src = $("ch-source-filter").value;
    const grp = $("ch-group").value;
    const pf = $("ch-probe-filter").value;
    const vf = $("ch-vis-filter").value;
    return state.channels.filter((ch) => {
      if (src && ch.source_id !== src) return false;
      if (grp && ch.group !== grp) return false;
      if (vf === "visible" && !ch.visible) return false;
      if (vf === "hidden" && ch.visible) return false;
      if (pf === "ok" && !(ch.probe && ch.probe.ok)) return false;
      if (pf === "fail" && !(ch.probe && !ch.probe.ok)) return false;
      if (pf === "untested" && ch.probe) return false;
      if (q) {
        const hay = (ch.name + " " + ch.slug + " " + ch.group + " " + ch.tvg_name + " " + ch.source_name).toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function updateBatchLabel() {
    $("batch-selected-label").textContent = "已选 " + state.selectedSlugs.size + " 项";
  }

  function renderChannels() {
    const groups = new Map();
    const sources = new Map();
    for (const ch of state.channels) {
      const g = ch.group || "未分组";
      groups.set(g, (groups.get(g) || 0) + 1);
      if (ch.source_id) {
        sources.set(ch.source_id, { name: ch.source_name || ch.source_id, count: (sources.get(ch.source_id)?.count || 0) + 1 });
      }
    }

    // Update group dropdown & datalist
    const gSig = state.channels.length + "|" + [...groups.entries()].map(([g, c]) => g + ":" + c).join("|");
    if (gSig !== state.sigs.groupsOpt) {
      state.sigs.groupsOpt = gSig;
      const sel = $("ch-group");
      const cur = sel.value;
      sel.textContent = "";
      const optAll = document.createElement("option");
      optAll.value = "";
      optAll.textContent = "全部分组 (" + state.channels.length + ")";
      sel.appendChild(optAll);
      const dl = $("group-datalist");
      dl.textContent = "";
      for (const [g, cnt] of groups.entries()) {
        const o = document.createElement("option");
        o.value = g;
        o.textContent = g + " (" + cnt + ")";
        sel.appendChild(o);
        const dopt = document.createElement("option");
        dopt.value = g;
        dl.appendChild(dopt);
      }
      if ([...sel.options].some((o) => o.value === cur)) sel.value = cur;
    }

    // Update source filter dropdown
    const sSig = [...sources.entries()].map(([id, v]) => id + ":" + v.name + ":" + v.count).join("|");
    if (sSig !== state.sigs.sourcesOpt) {
      state.sigs.sourcesOpt = sSig;
      const selS = $("ch-source-filter");
      const curS = selS.value;
      selS.textContent = "";
      const optAll = document.createElement("option");
      optAll.value = "";
      optAll.textContent = "全部播放源";
      selS.appendChild(optAll);
      for (const [id, v] of sources.entries()) {
        const o = document.createElement("option");
        o.value = id;
        o.textContent = v.name + " (" + v.count + ")";
        selS.appendChild(o);
      }
      if ([...selS.options].some((o) => o.value === curS)) selS.value = curS;
    }

    const list = getFilteredChannels();
    const totalPages = Math.max(1, Math.ceil(list.length / PAGE_SIZE));
    if (state.page > totalPages) state.page = totalPages;
    const start = (state.page - 1) * PAGE_SIZE;
    const pageSlice = list.slice(start, start + PAGE_SIZE);

    $("ch-count-label").textContent = "匹配 " + list.length + " / 共 " + state.channels.length;
    updateBatchLabel();

    const pageSig = state.page + "|" + totalPages + "|" + [...state.selectedSlugs].sort().join(",") + "|" + JSON.stringify(pageSlice);
    if (pageSig === state.sigs.channelsPage) return;
    state.sigs.channelsPage = pageSig;

    const tbody = $("channels-body");
    tbody.textContent = "";
    if (!pageSlice.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.className = "empty";
      td.textContent = "没有匹配的频道";
      tr.appendChild(td);
      tbody.appendChild(tr);
      $("ch-pager").textContent = "";
      return;
    }

    const allChecked = pageSlice.every((c) => state.selectedSlugs.has(c.slug));
    $("chk-select-all").checked = allChecked;

    for (const ch of pageSlice) {
      const tr = document.createElement("tr");
      if (!ch.visible) tr.classList.add("row-hidden");

      const tdChk = document.createElement("td");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = state.selectedSlugs.has(ch.slug);
      cb.onchange = () => {
        if (cb.checked) state.selectedSlugs.add(ch.slug);
        else state.selectedSlugs.delete(ch.slug);
        updateBatchLabel();
      };
      tdChk.appendChild(cb);
      tr.appendChild(tdChk);

      const tdCh = document.createElement("td");
      const box = document.createElement("div");
      box.className = "ch-cell";
      if (ch.tvg_logo && /^https?:\/\//i.test(ch.tvg_logo)) {
        const img = document.createElement("img");
        img.className = "ch-logo";
        img.src = ch.tvg_logo;
        img.alt = "";
        img.loading = "lazy";
        img.referrerPolicy = "no-referrer";
        img.onerror = () => { img.style.display = "none"; };
        box.appendChild(img);
      }
      const txt = document.createElement("div");
      const nm = document.createElement("div");
      nm.textContent = ch.name;
      nm.style.fontWeight = ch.active ? "700" : "500";
      if (ch.pinned) {
        nm.appendChild(document.createTextNode(" "));
        nm.appendChild(makeBadge("置顶", "purple"));
      }
      if (ch.active) {
        nm.appendChild(document.createTextNode(" "));
        nm.appendChild(makeBadge("播放中", "ok"));
      }
      if (!ch.visible) {
        nm.appendChild(document.createTextNode(" "));
        const rText = (ch.hide_reasons || []).map((r) => HIDE_REASON_LABELS[r] || r).join(" / ") || "已隐藏";
        nm.appendChild(makeBadge(rText, "warn"));
      }
      const sl = document.createElement("div");
      sl.className = "slug";
      sl.textContent = ch.slug + (ch.scheme ? (" · " + ch.scheme.toUpperCase()) : "");
      txt.appendChild(nm);
      txt.appendChild(sl);
      box.appendChild(txt);
      tdCh.appendChild(box);
      tr.appendChild(tdCh);

      const tdSrc = document.createElement("td");
      const sName = document.createElement("div");
      sName.textContent = ch.source_name || "-";
      const mCls = ch.effective_proxy_mode === "direct" ? "ok" : (ch.effective_proxy_mode === "http_proxy" ? "warn" : "info");
      const mRow = document.createElement("div");
      mRow.style.marginTop = "2px";
      mRow.appendChild(makeBadge(MODE_LABELS[ch.effective_proxy_mode] || ch.effective_proxy_mode, mCls));
      tdSrc.appendChild(sName);
      tdSrc.appendChild(mRow);
      tr.appendChild(tdSrc);

      const tdGrp = document.createElement("td");
      tdGrp.appendChild(makeBadge(ch.group || "-", ""));
      tr.appendChild(tdGrp);

      const tdEpg = document.createElement("td");
      tdEpg.className = "slug";
      tdEpg.textContent = ch.tvg_name || "-";
      tr.appendChild(tdEpg);

      const tdProbe = document.createElement("td");
      if (!ch.probe) {
        tdProbe.appendChild(makeBadge("未检测", ""));
      } else if (ch.probe.ok) {
        const res = ch.probe.height ? (ch.probe.height + "p ") : "";
        const vc = ch.probe.video_codec || "?";
        const ac = ch.probe.audio_codec || "?";
        const ms = ch.probe.latency_ms ? (" " + ch.probe.latency_ms + "ms") : "";
        tdProbe.appendChild(makeBadge(res + vc + "/" + ac + ms, "ok"));
      } else {
        const failLbl = ch.consecutive_failures > 1 ? ("失效 x" + ch.consecutive_failures) : "失效";
        const b = makeBadge(failLbl, "err");
        b.title = ch.probe.error || "不可用";
        tdProbe.appendChild(b);
        if (ch.probe.error) {
          const eDiv = document.createElement("div");
          eDiv.className = "slug";
          eDiv.style.color = "#fca5a5";
          eDiv.textContent = ch.probe.error.slice(0, 48);
          tdProbe.appendChild(eDiv);
        }
      }
      tr.appendChild(tdProbe);

      const tdAct = document.createElement("td");
      const wrapBtn = document.createElement("div");
      wrapBtn.className = "toolbar";

      const prevBtn = document.createElement("button");
      prevBtn.type = "button";
      prevBtn.className = "btn sm primary";
      prevBtn.textContent = "试播";
      prevBtn.onclick = () => openPreviewPlayer(ch);

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn sm";
      editBtn.textContent = "编辑";
      editBtn.onclick = () => openEditChannel(ch.slug);

      const visBtn = document.createElement("button");
      visBtn.type = "button";
      visBtn.className = "btn sm";
      visBtn.textContent = ch.visible ? "隐藏" : "启用";
      visBtn.onclick = async () => {
        try {
          await fetchJson("/api/channels/" + encodeURIComponent(ch.slug), {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: !ch.visible }),
          });
          showToast(ch.name + (ch.visible ? " 已隐藏" : " 已启用"));
          await loadChannels();
          refreshAll(false);
        } catch (e) {
          showToast("操作失败：" + e.message, true);
        }
      };

      const probeBtn = document.createElement("button");
      probeBtn.type = "button";
      probeBtn.className = "btn sm";
      probeBtn.textContent = "测活";
      probeBtn.onclick = async () => {
        try {
          const r = await fetchJson("/api/probe", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ slugs: [ch.slug] }),
          });
          showToast(r.already_running ? "已有测活任务进行中" : ("已开始检测 " + ch.name));
          setTimeout(() => refreshAll(true), 600);
        } catch (e) {
          showToast("启动测活失败", true);
        }
      };

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn sm";
      copyBtn.textContent = "复制";
      copyBtn.onclick = () => copyText(ch.play_url, " " + ch.name + " 播放链接");

      wrapBtn.appendChild(prevBtn);
      wrapBtn.appendChild(editBtn);
      wrapBtn.appendChild(visBtn);
      wrapBtn.appendChild(probeBtn);
      wrapBtn.appendChild(copyBtn);
      tdAct.appendChild(wrapBtn);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }

    // Pager
    const pager = $("ch-pager");
    pager.textContent = "";
    if (totalPages > 1) {
      const prevP = document.createElement("button");
      prevP.type = "button";
      prevP.className = "btn sm";
      prevP.textContent = "上一页";
      prevP.disabled = state.page <= 1;
      prevP.onclick = () => { state.page--; renderChannels(); };

      const lbl = document.createElement("span");
      lbl.className = "slug";
      lbl.textContent = "第 " + state.page + " / " + totalPages + " 页";

      const nextP = document.createElement("button");
      nextP.type = "button";
      nextP.className = "btn sm";
      nextP.textContent = "下一页";
      nextP.disabled = state.page >= totalPages;
      nextP.onclick = () => { state.page++; renderChannels(); };

      pager.appendChild(prevP);
      pager.appendChild(lbl);
      pager.appendChild(nextP);
    }
  }

  $("chk-select-all").addEventListener("change", () => {
    const list = getFilteredChannels();
    const start = (state.page - 1) * PAGE_SIZE;
    const pageSlice = list.slice(start, start + PAGE_SIZE);
    const checked = $("chk-select-all").checked;
    for (const ch of pageSlice) {
      if (checked) state.selectedSlugs.add(ch.slug);
      else state.selectedSlugs.delete(ch.slug);
    }
    renderChannels();
  });

  async function runBatch(action, extra, requireSelection) {
    const slugs = [...state.selectedSlugs];
    if (requireSelection && !slugs.length) {
      showToast("请先勾选至少一个频道", true);
      return;
    }
    try {
      const res = await fetchJson("/api/channels/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, slugs: slugs.length ? slugs : undefined, ...(extra || {}) }),
      });
      showToast("批量操作完成，共影响 " + (res.affected || 0) + " 个频道");
      state.selectedSlugs.clear();
      await loadChannels();
      refreshAll(false);
    } catch (e) {
      showToast("操作失败：" + e.message, true);
    }
  }

  $("btn-batch-enable").onclick = () => runBatch("enable", {}, true);
  $("btn-batch-disable").onclick = () => runBatch("disable", {}, true);
  $("btn-batch-reset").onclick = () => runBatch("reset_override", {}, true);
  $("btn-batch-hide-failed").onclick = () => runBatch("hide_failed", {}, false);
  $("btn-batch-restore-auto").onclick = () => runBatch("restore_auto_hidden", {}, false);
  $("btn-batch-group").onclick = () => {
    if (!state.selectedSlugs.size) { showToast("请先勾选频道", true); return; }
    const grp = prompt("请输入目标分组名称（例如：央视频道）：");
    if (grp && grp.trim()) runBatch("set_group", { group: grp.trim() }, true);
  };
  $("btn-batch-mode").onclick = () => {
    if (!state.selectedSlugs.size) { showToast("请先勾选频道", true); return; }
    const mode = prompt("请输入转发模式（ffmpeg / http_proxy / direct，留空恢复跟随播放源）：", "ffmpeg");
    if (mode !== null) runBatch("set_proxy_mode", { proxy_mode: mode.trim() }, true);
  };

  // Manual add channel modal
  let addChMode = "single";
  document.querySelectorAll("#add-ch-mode-tabs .subtab").forEach((b) => {
    b.addEventListener("click", () => {
      addChMode = b.getAttribute("data-mode");
      document.querySelectorAll("#add-ch-mode-tabs .subtab").forEach((x) => {
        x.classList.toggle("active", x.getAttribute("data-mode") === addChMode);
      });
      $("add-ch-single-name").style.display = addChMode === "single" ? "" : "none";
      $("add-ch-single-url").style.display = addChMode === "single" ? "" : "none";
      $("add-ch-batch-wrap").style.display = addChMode === "batch" ? "" : "none";
    });
  });

  $("btn-open-add-channel").onclick = () => {
    $("add-ch-name").value = "";
    $("add-ch-group").value = "";
    $("add-ch-url").value = "";
    $("add-ch-raw").value = "";
    $("add-ch-mode").value = "";
    $("add-ch-logo").value = "";
    openModal("modal-add-channel");
  };

  $("form-add-channel").addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      group: $("add-ch-group").value.trim(),
      proxy_mode: $("add-ch-mode").value,
      tvg_logo: $("add-ch-logo").value.trim(),
    };
    if (addChMode === "batch") {
      payload.raw_text = $("add-ch-raw").value;
    } else {
      payload.name = $("add-ch-name").value.trim();
      payload.url = $("add-ch-url").value.trim();
    }
    try {
      const res = await fetchJson("/api/channels", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      closeModal("modal-add-channel");
      showToast("已添加 " + (res.added || 1) + " 个频道");
      await loadChannels();
      await loadSources();
      refreshAll(false);
    } catch (err) {
      showToast("添加失败：" + err.message, true);
    }
  });

  // Edit channel modal
  async function openEditChannel(slug) {
    try {
      const data = await fetchJson("/api/channels/" + encodeURIComponent(slug));
      const ch = data.channel;
      $("edit-ch-slug").value = ch.slug;
      $("edit-ch-name").value = ch.name || "";
      $("edit-ch-group").value = ch.group || "";
      $("edit-ch-tvg-name").value = ch.tvg_name || "";
      $("edit-ch-tvg-id").value = ch.tvg_id || "";
      $("edit-ch-logo").value = ch.tvg_logo || "";
      $("edit-ch-url").value = ch.url || "";
      $("edit-ch-url").disabled = !ch.editable_url;
      $("edit-ch-mode").value = (ch.override && ch.override.proxy_mode) || "";
      $("edit-ch-sort").value = ch.sort_order != null ? String(ch.sort_order) : "";
      $("edit-ch-enabled").checked = ch.visible;
      $("edit-ch-pinned").checked = !!ch.pinned;
      $("btn-delete-channel").textContent = ch.editable_url ? "永久删除此频道" : "重置自定义覆写";
      openModal("modal-edit-channel");
    } catch (e) {
      showToast("获取频道详情失败：" + e.message, true);
    }
  }

  $("form-edit-channel").addEventListener("submit", async (e) => {
    e.preventDefault();
    const slug = $("edit-ch-slug").value;
    const payload = {
      name: $("edit-ch-name").value.trim(),
      group: $("edit-ch-group").value.trim(),
      tvg_name: $("edit-ch-tvg-name").value.trim(),
      tvg_id: $("edit-ch-tvg-id").value.trim(),
      tvg_logo: $("edit-ch-logo").value.trim(),
      proxy_mode: $("edit-ch-mode").value,
      sort_order: $("edit-ch-sort").value.trim() === "" ? null : Number($("edit-ch-sort").value),
      enabled: $("edit-ch-enabled").checked,
      pinned: $("edit-ch-pinned").checked,
    };
    if (!$("edit-ch-url").disabled) {
      payload.url = $("edit-ch-url").value.trim();
    }
    try {
      await fetchJson("/api/channels/" + encodeURIComponent(slug), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      closeModal("modal-edit-channel");
      showToast("频道修改已保存");
      await loadChannels();
      refreshAll(false);
    } catch (err) {
      showToast("保存失败：" + err.message, true);
    }
  });

  $("btn-delete-channel").onclick = async () => {
    const slug = $("edit-ch-slug").value;
    if (!slug) return;
    try {
      const res = await fetchJson("/api/channels/" + encodeURIComponent(slug), { method: "DELETE" });
      closeModal("modal-edit-channel");
      showToast(res.action === "deleted" ? "频道已删除" : (res.action === "override_reset" ? "已重置频道自定义覆写" : "频道已隐藏"));
      await loadChannels();
      refreshAll(false);
    } catch (e) {
      showToast("操作失败：" + e.message, true);
    }
  };

  // Built-in HLS Preview Player
  function teardownPlayer() {
    if (state.hlsInstance) {
      try { state.hlsInstance.destroy(); } catch (e) {}
      state.hlsInstance = null;
    }
    const video = $("preview-video");
    if (video) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
  }

  function openPreviewPlayer(ch) {
    teardownPlayer();
    state.previewSlug = ch.slug;
    $("player-title").textContent = "试播预览 - " + ch.name;
    $("player-sub").textContent = (ch.source_name || "") + " · " + (MODE_LABELS[ch.effective_proxy_mode] || ch.effective_proxy_mode) + " · " + ch.slug;
    $("player-status").textContent = "正在连接并缓冲 HLS 直播流（首次起播通常需 2~5 秒）...";
    openModal("modal-player");

    let streamUrl = ch.preview_url || ("/" + encodeURIComponent(ch.slug) + "/index.m3u8?preview=1");
    const tok = state.settingsData && state.settingsData.values ? state.settingsData.values.stream_token : "";
    if (tok && !streamUrl.includes("token=")) {
      streamUrl += (streamUrl.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(tok);
    }

    const video = $("preview-video");
    if (window.Hls && window.Hls.isSupported()) {
      const hls = new window.Hls({
        enableWorker: true,
        lowLatencyMode: false,
        manifestLoadingTimeOut: 20000,
        levelLoadingTimeOut: 20000,
      });
      state.hlsInstance = hls;
      hls.loadSource(streamUrl);
      hls.attachMedia(video);
      hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
        $("player-status").textContent = "已就绪，正在播放（本地 hls.js）";
        video.play().catch(() => {
          $("player-status").textContent = "已就绪，请点击播放器播放按钮（浏览器限制自动有声播放）";
        });
      });
      hls.on(window.Hls.Events.ERROR, (_ev, data) => {
        if (data && data.fatal) {
          const code = data.response && data.response.code ? (" HTTP " + data.response.code) : "";
          $("player-status").textContent = "播放失败：" + (data.details || data.type || "源不可用或超时") + code + "，可在实时日志中查看 FFmpeg 详情";
        }
      });
    } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = streamUrl;
      video.onloadedmetadata = () => {
        $("player-status").textContent = "已就绪，正在播放（浏览器原生 HLS）";
        video.play().catch(() => {});
      };
      video.onerror = () => {
        $("player-status").textContent = "播放失败：源不可用或超时";
      };
    } else {
      $("player-status").textContent = "当前浏览器不支持 HLS 播放";
    }
  }

  $("btn-player-stop-stream").onclick = async () => {
    const slug = state.previewSlug;
    teardownPlayer();
    if (!slug) return;
    try {
      await fetchJson("/api/streams/" + encodeURIComponent(slug) + "/stop", { method: "POST" });
      showToast("已停止该频道后台转码进程");
      refreshAll(false);
    } catch (e) {}
  };

  // ------------------------------------------------------------------
  // Groups & Filter Rules Subtabs
  // ------------------------------------------------------------------
  async function loadGroups() {
    try {
      const data = await fetchJson("/api/groups");
      state.groups = data.groups || [];
      renderGroups();
    } catch (e) {
      showToast("加载分组失败：" + e.message, true);
    }
  }

  function renderGroups() {
    const tbody = $("groups-body");
    tbody.textContent = "";
    if (!state.groups.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty";
      td.textContent = "暂无分组";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    state.groups.forEach((g, idx) => {
      const tr = document.createElement("tr");
      if (!g.enabled) tr.classList.add("row-hidden");

      const tdOrd = document.createElement("td");
      const oWrap = document.createElement("div");
      oWrap.className = "toolbar";
      const up = document.createElement("button");
      up.type = "button";
      up.className = "btn sm";
      up.textContent = "↑";
      up.disabled = idx === 0;
      up.onclick = async () => {
        [state.groups[idx - 1], state.groups[idx]] = [state.groups[idx], state.groups[idx - 1]];
        renderGroups();
        await saveGroupOrder(true);
      };
      const dn = document.createElement("button");
      dn.type = "button";
      dn.className = "btn sm";
      dn.textContent = "↓";
      dn.disabled = idx === state.groups.length - 1;
      dn.onclick = async () => {
        [state.groups[idx + 1], state.groups[idx]] = [state.groups[idx], state.groups[idx + 1]];
        renderGroups();
        await saveGroupOrder(true);
      };
      oWrap.appendChild(up);
      oWrap.appendChild(dn);
      tdOrd.appendChild(oWrap);
      tr.appendChild(tdOrd);

      const tdName = document.createElement("td");
      tdName.style.fontWeight = "600";
      tdName.textContent = g.name;
      tr.appendChild(tdName);

      const tdDisp = document.createElement("td");
      const row = document.createElement("div");
      row.className = "input-row";
      const inp = document.createElement("input");
      inp.type = "text";
      inp.value = g.display_name || "";
      inp.placeholder = "重命名或合并到的目标组名";
      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "btn sm";
      saveBtn.textContent = "应用";
      saveBtn.onclick = async () => {
        try {
          await fetchJson("/api/groups/" + encodeURIComponent(g.name), {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ display_name: inp.value.trim() }),
          });
          showToast("分组映射已保存");
          await loadGroups();
          await loadChannels();
        } catch (e) {
          showToast("保存失败：" + e.message, true);
        }
      };
      row.appendChild(inp);
      row.appendChild(saveBtn);
      tdDisp.appendChild(row);
      tr.appendChild(tdDisp);

      const tdCnt = document.createElement("td");
      tdCnt.appendChild(makeBadge("发布 " + g.visible, "ok"));
      if (g.hidden > 0) {
        tdCnt.appendChild(document.createTextNode(" "));
        tdCnt.appendChild(makeBadge("隐藏 " + g.hidden, "warn"));
      }
      tr.appendChild(tdCnt);

      const tdEn = document.createElement("td");
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = !!g.enabled;
      chk.onchange = async () => {
        try {
          await fetchJson("/api/groups/" + encodeURIComponent(g.name), {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: chk.checked }),
          });
          showToast("分组「" + g.name + "」" + (chk.checked ? "已启用" : "已隐藏"));
          await loadGroups();
          await loadChannels();
          refreshAll(false);
        } catch (e) {
          chk.checked = !chk.checked;
          showToast("切换失败", true);
        }
      };
      tdEn.appendChild(chk);
      tr.appendChild(tdEn);

      const tdAct = document.createElement("td");
      if (g.is_custom) {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn sm danger";
        delBtn.textContent = "重置/删除";
        delBtn.onclick = async () => {
          await fetchJson("/api/groups/" + encodeURIComponent(g.name), { method: "DELETE" });
          showToast("已重置分组配置");
          await loadGroups();
          await loadChannels();
        };
        tdAct.appendChild(delBtn);
      } else {
        tdAct.className = "slug";
        tdAct.textContent = "自动识别";
      }
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  }

  $("btn-create-group").onclick = async () => {
    const nm = $("new-group-name").value.trim();
    if (!nm) { showToast("请输入分组名称", true); return; }
    try {
      await fetchJson("/api/groups", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: nm }),
      });
      $("new-group-name").value = "";
      showToast("分组「" + nm + "」已创建");
      await loadGroups();
    } catch (e) {
      showToast("创建失败：" + e.message, true);
    }
  };

  async function saveGroupOrder(silent) {
    const names = state.groups.map((g) => g.name);
    try {
      await fetchJson("/api/groups/reorder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ names }),
      });
      if (!silent) showToast("分组输出顺序已保存");
      await loadGroups();
      await loadChannels();
    } catch (e) {
      showToast("保存排序失败：" + e.message, true);
    }
  }

  $("btn-save-group-order").onclick = () => saveGroupOrder(false);

  async function loadFilters() {
    try {
      const data = await fetchJson("/api/filters");
      state.filters = data.rules || [];
      renderFilters();
    } catch (e) {
      showToast("加载规则失败：" + e.message, true);
    }
  }

  function renderFilters() {
    const tbody = $("filters-body");
    tbody.textContent = "";
    if (!state.filters.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.className = "empty";
      td.textContent = "暂无关键词黑名单规则";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    const fieldMap = { any: "名称 + 分组", name: "仅频道名", group: "仅分组名", url: "源 URL" };
    for (const r of state.filters) {
      const tr = document.createElement("tr");
      if (!r.enabled) tr.classList.add("row-hidden");

      const tdPat = document.createElement("td");
      tdPat.style.fontWeight = "600";
      tdPat.textContent = r.pattern;
      tr.appendChild(tdPat);

      const tdF = document.createElement("td");
      tdF.textContent = fieldMap[r.match_field] || r.match_field;
      tr.appendChild(tdF);

      const tdM = document.createElement("td");
      tdM.appendChild(makeBadge(r.is_regex ? "正则" : "关键词包含", r.is_regex ? "purple" : "info"));
      tr.appendChild(tdM);

      const tdEn = document.createElement("td");
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = !!r.enabled;
      chk.onchange = async () => {
        await fetchJson("/api/filters/" + r.id, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: chk.checked }),
        });
        await loadFilters();
        await loadChannels();
        refreshAll(false);
      };
      tdEn.appendChild(chk);
      tr.appendChild(tdEn);

      const tdAct = document.createElement("td");
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn sm danger";
      delBtn.textContent = "删除";
      delBtn.onclick = async () => {
        await fetchJson("/api/filters/" + r.id, { method: "DELETE" });
        showToast("规则已删除");
        await loadFilters();
        await loadChannels();
        refreshAll(false);
      };
      tdAct.appendChild(delBtn);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }
  }

  $("filter-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const pat = $("filter-pattern").value.trim();
    if (!pat) return;
    try {
      await fetchJson("/api/filters", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pattern: pat,
          match_field: $("filter-field").value,
          is_regex: $("filter-regex").checked,
        }),
      });
      $("filter-pattern").value = "";
      $("filter-regex").checked = false;
      showToast("黑名单规则已添加并生效");
      await loadFilters();
      await loadChannels();
      refreshAll(false);
    } catch (err) {
      showToast("添加失败：" + err.message, true);
    }
  });

  // ------------------------------------------------------------------
  // Subscriptions View & Modal
  // ------------------------------------------------------------------
  async function loadSubscriptions() {
    try {
      const data = await fetchJson("/api/subscriptions");
      state.subsData = data;
      renderSubscriptions();
    } catch (e) {
      showToast("加载订阅失败：" + e.message, true);
    }
  }

  function renderSubscriptions() {
    const data = state.subsData;
    if (!data) return;
    const main = data.main || {};

    // Update sidebar quick links with token if enabled
    if (main.m3u_url) $("link-m3u").href = main.m3u_url;
    if (main.epg_url) $("link-epg").href = main.epg_url;

    const cards = $("main-sub-cards");
    cards.textContent = "";
    const mainItems = [
      { title: "飞牛影视 / 通用 M3U 订阅", url: main.m3u_url, dl: (main.m3u_url || "") + (main.m3u_url && main.m3u_url.includes("?") ? "&download=1" : "?download=1") },
      { title: "通用 TXT 分组订阅 (#genre#)", url: main.txt_url, dl: (main.txt_url || "") + (main.txt_url && main.txt_url.includes("?") ? "&download=1" : "?download=1") },
      { title: "本地 EPG 节目单地址", url: main.epg_url, dl: "" },
    ];
    for (const item of mainItems) {
      const c = document.createElement("div");
      c.className = "sub-card";
      const h = document.createElement("div");
      h.style.fontWeight = "600";
      h.textContent = item.title;
      const box = document.createElement("div");
      box.className = "sub-url-box";
      box.textContent = item.url || "未开启";
      const bar = document.createElement("div");
      bar.className = "toolbar";
      const cp = document.createElement("button");
      cp.type = "button";
      cp.className = "btn sm primary";
      cp.textContent = "复制地址";
      cp.disabled = !item.url;
      cp.onclick = () => copyText(item.url, " " + item.title);
      bar.appendChild(cp);
      if (item.dl) {
        const a = document.createElement("a");
        a.className = "btn sm";
        a.href = item.dl;
        a.textContent = "下载文件";
        bar.appendChild(a);
      }
      c.appendChild(h);
      c.appendChild(box);
      c.appendChild(bar);
      cards.appendChild(c);
    }

    const tbody = $("subs-body");
    tbody.textContent = "";
    const subs = data.subscriptions || [];
    if (!subs.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty";
      td.textContent = "暂未创建自定义子订阅，点击右上角「+ 新建子订阅」按设备或分组定制输出";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    for (const sub of subs) {
      const tr = document.createElement("tr");
      if (!sub.enabled) tr.classList.add("row-hidden");

      const tdNm = document.createElement("td");
      const nm = document.createElement("div");
      nm.style.fontWeight = "600";
      nm.textContent = sub.name;
      const sl = document.createElement("div");
      sl.className = "slug";
      sl.textContent = "/sub/" + sub.slug + ".m3u";
      tdNm.appendChild(nm);
      tdNm.appendChild(sl);
      tr.appendChild(tdNm);

      const tdScope = document.createElement("td");
      const parts = [];
      parts.push(sub.source_ids.length ? (sub.source_ids.length + " 个指定源") : "全部已启用源");
      parts.push(sub.groups.length ? ("分组: " + sub.groups.join("、")) : "全部分组");
      tdScope.textContent = parts.join(" · ");
      tr.appendChild(tdScope);

      const tdOpt = document.createElement("td");
      const wrapO = document.createElement("div");
      wrapO.className = "metric-row";
      wrapO.appendChild(makeBadge(sub.proxy_mode_override ? MODE_LABELS[sub.proxy_mode_override] : "跟随默认", "info"));
      if (sub.only_healthy) wrapO.appendChild(makeBadge("仅可用频道", "ok"));
      tdOpt.appendChild(wrapO);
      tr.appendChild(tdOpt);

      const tdLinks = document.createElement("td");
      const lBar = document.createElement("div");
      lBar.className = "toolbar";
      const cpM = document.createElement("button");
      cpM.type = "button";
      cpM.className = "btn sm primary";
      cpM.textContent = "复制 M3U";
      cpM.onclick = () => copyText(sub.m3u_url, " " + sub.name + " (M3U)");
      const cpT = document.createElement("button");
      cpT.type = "button";
      cpT.className = "btn sm";
      cpT.textContent = "复制 TXT";
      cpT.onclick = () => copyText(sub.txt_url, " " + sub.name + " (TXT)");
      lBar.appendChild(cpM);
      lBar.appendChild(cpT);
      tdLinks.appendChild(lBar);
      tr.appendChild(tdLinks);

      const tdEn = document.createElement("td");
      tdEn.appendChild(makeBadge(sub.enabled ? "已启用" : "已停用", sub.enabled ? "ok" : "warn"));
      tr.appendChild(tdEn);

      const tdAct = document.createElement("td");
      const aBar = document.createElement("div");
      aBar.className = "toolbar";
      const ed = document.createElement("button");
      ed.type = "button";
      ed.className = "btn sm";
      ed.textContent = "编辑";
      ed.onclick = () => openSubModal(sub);
      const del = document.createElement("button");
      del.type = "button";
      del.className = "btn sm danger";
      del.textContent = "删除";
      del.onclick = async () => {
        if (!confirm("确定删除子订阅「" + sub.name + "」？")) return;
        await fetchJson("/api/subscriptions/" + encodeURIComponent(sub.id), { method: "DELETE" });
        showToast("子订阅已删除");
        await loadSubscriptions();
      };
      aBar.appendChild(ed);
      aBar.appendChild(del);
      tdAct.appendChild(aBar);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }
  }

  async function openSubModal(existing) {
    if (!state.sources.length) await loadSources();
    if (!state.groups.length) await loadGroups();

    $("modal-sub-title").textContent = existing ? ("编辑子订阅 - " + existing.name) : "新建自定义子订阅";
    $("sub-id").value = existing ? existing.id : "";
    $("sub-name").value = existing ? existing.name : "";
    $("sub-slug").value = existing ? existing.slug : "";
    $("sub-mode").value = existing ? (existing.proxy_mode_override || "") : "";
    $("sub-merge").value = existing && existing.merge_lines !== null ? String(existing.merge_lines) : "";
    $("sub-only-healthy").checked = existing ? !!existing.only_healthy : false;
    $("sub-enabled").checked = existing ? !!existing.enabled : true;

    const selSources = new Set(existing ? (existing.source_ids || []) : []);
    const sBox = $("sub-sources-box");
    sBox.textContent = "";
    for (const s of state.sources) {
      const lbl = document.createElement("label");
      lbl.className = "chk";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = s.id;
      cb.checked = selSources.has(s.id);
      lbl.appendChild(cb);
      lbl.appendChild(document.createTextNode(s.name));
      sBox.appendChild(lbl);
    }

    const selGroups = new Set(existing ? (existing.groups || []) : []);
    const gBox = $("sub-groups-box");
    gBox.textContent = "";
    for (const g of state.groups) {
      const lbl = document.createElement("label");
      lbl.className = "chk";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = g.name;
      cb.checked = selGroups.has(g.name);
      lbl.appendChild(cb);
      lbl.appendChild(document.createTextNode(g.name));
      gBox.appendChild(lbl);
    }

    openModal("modal-sub");
  }

  $("btn-add-sub").onclick = () => openSubModal(null);

  $("form-sub").addEventListener("submit", async (e) => {
    e.preventDefault();
    const sid = $("sub-id").value.trim();
    const sourceIds = [...$("sub-sources-box").querySelectorAll("input:checked")].map((i) => i.value);
    const groups = [...$("sub-groups-box").querySelectorAll("input:checked")].map((i) => i.value);
    const mergeRaw = $("sub-merge").value;
    const payload = {
      name: $("sub-name").value.trim(),
      slug: $("sub-slug").value.trim(),
      source_ids: sourceIds,
      groups,
      proxy_mode_override: $("sub-mode").value,
      merge_lines: mergeRaw === "" ? null : (mergeRaw === "true"),
      only_healthy: $("sub-only-healthy").checked,
      enabled: $("sub-enabled").checked,
    };
    try {
      const url = sid ? ("/api/subscriptions/" + encodeURIComponent(sid)) : "/api/subscriptions";
      await fetchJson(url, {
        method: sid ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      closeModal("modal-sub");
      showToast(sid ? "子订阅已更新" : "子订阅已创建");
      await loadSubscriptions();
    } catch (err) {
      showToast("保存失败：" + err.message, true);
    }
  });

  // ------------------------------------------------------------------
  // System Settings, Password, Token & Backup
  // ------------------------------------------------------------------
  const SETTING_KEYS = [
    "public_base_url", "epg_url", "epg_cache_ttl", "logo_url_template",
    "epg_proxy", "epg_optimize_tvg_name", "auto_group", "auto_logo", "sort_lines_by_health",
    "max_concurrent", "idle_timeout", "ffmpeg_hwaccel", "ffmpeg_hwdecode",
    "ffmpeg_video_mode", "ffmpeg_audio_mode", "ffmpeg_max_height", "ffmpeg_scale",
    "ffmpeg_maxrate", "ffmpeg_vaapi_bitrate", "ffmpeg_bufsize", "ffmpeg_crf",
    "ffmpeg_preset", "ffmpeg_threads", "ffmpeg_audio_bitrate", "ffmpeg_gop",
    "hls_init_time", "hls_time", "hls_ready_segments", "hls_list_size",
    "stall_timeout", "segment_retention_s", "wait_playlist_timeout", "dead_source_cooldown",
    "ffmpeg_timeout", "http_proxy_timeout", "ffmpeg_deinterlace", "ffmpeg_low_latency",
    "probe_concurrency", "auto_probe_enabled", "auto_probe_interval_hours",
    "auto_hide_fail_threshold", "auto_restore_on_probe_ok", "stream_token",
  ];

  async function loadSettings() {
    try {
      const data = await fetchJson("/api/settings");
      state.settingsData = data;
      const vals = data.values || {};
      state.settingsOriginal = {};
      for (const k of SETTING_KEYS) {
        const el = $("set-" + k);
        if (!el) continue;
        const v = vals[k];
        if (el.type === "checkbox") {
          el.checked = !!v;
          state.settingsOriginal[k] = !!v;
        } else {
          const s = v == null ? "" : String(v);
          el.value = s;
          state.settingsOriginal[k] = s;
        }
      }
      const st = data.storage || {};
      $("settings-db-info").textContent = st.writable
        ? ("SQLite 数据库：" + (st.db_path || "/config/iptv.db") + "（持久化正常）")
        : ("只读模式：" + (st.error || "配置目录不可写"));

      const srcLabel = data.auth_source === "env" ? "已开启 · 环境变量锁定" : (data.auth_source === "web" ? "已开启 · Web 托管" : "未开启");
      $("auth-source-label").textContent = srcLabel;
      $("pw-change-box").style.display = data.env_managed ? "none" : "flex";
      $("pw-env-hint").style.display = data.env_managed ? "" : "none";
      $("pw-current").style.display = data.auth_enabled ? "" : "none";
    } catch (e) {
      showToast("加载系统设置失败：" + e.message, true);
    }
  }

  $("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const patch = {};
    for (const k of SETTING_KEYS) {
      const el = $("set-" + k);
      if (!el) continue;
      const cur = el.type === "checkbox" ? el.checked : el.value;
      if (cur !== state.settingsOriginal[k]) {
        patch[k] = el.type === "checkbox" ? cur : (el.type === "number" && cur !== "" ? Number(cur) : cur);
      }
    }
    if (!Object.keys(patch).length) {
      showToast("没有需要保存的改动");
      return;
    }
    const btn = $("btn-save-settings");
    btn.disabled = true;
    try {
      const res = await fetchJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      const extra = res.restarted_streams > 0 ? ("，已无缝重启 " + res.restarted_streams + " 路活跃流") : "";
      showToast("系统设置已保存" + extra);
      await loadSettings();
      await loadSubscriptions();
      refreshAll(true);
    } catch (err) {
      showToast("保存失败：" + err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $("btn-gen-token").onclick = async () => {
    try {
      const res = await fetchJson("/api/settings/token/generate", { method: "POST" });
      $("set-stream_token").value = res.stream_token;
      state.settingsOriginal.stream_token = res.stream_token;
      showToast("已生成并启用防盗链 Token，请前往「订阅分发」复制新链接");
      await loadSubscriptions();
      refreshAll(false);
    } catch (e) {
      showToast("生成失败：" + e.message, true);
    }
  };

  $("btn-clear-token").onclick = async () => {
    try {
      await fetchJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ stream_token: "" }),
      });
      $("set-stream_token").value = "";
      state.settingsOriginal.stream_token = "";
      showToast("已关闭订阅防盗链 Token");
      await loadSubscriptions();
      refreshAll(false);
    } catch (e) {
      showToast("操作失败：" + e.message, true);
    }
  };

  $("btn-save-password").onclick = async () => {
    const cur = $("pw-current").value;
    const nw = $("pw-new").value;
    try {
      const res = await fetchJson("/api/auth/password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ current_password: cur, new_password: nw }),
      });
      $("pw-current").value = "";
      $("pw-new").value = "";
      showToast(res.auth_enabled ? "后台管理密码已更新" : "已关闭后台登录密码");
      await loadSettings();
    } catch (e) {
      showToast("修改密码失败：" + e.message, true);
    }
  };

  $("backup-file-input").addEventListener("change", async () => {
    const input = $("backup-file-input");
    if (!input.files || !input.files.length) return;
    if (!confirm("导入备份将覆盖当前的播放源、频道覆写、分组、规则、子订阅与系统设置，确定继续？")) {
      input.value = "";
      return;
    }
    const fd = new FormData();
    fd.append("file", input.files[0]);
    try {
      const res = await fetchJson("/api/backup/import", { method: "POST", body: fd });
      showToast("配置恢复成功：" + (res.imported.sources || 0) + " 个源，" + (res.imported.subscriptions || 0) + " 个子订阅");
      await Promise.all([loadSources(), loadChannels(), loadGroups(), loadFilters(), loadSubscriptions(), loadSettings()]);
      refreshAll(true);
    } catch (e) {
      showToast("恢复备份失败：" + e.message, true);
    } finally {
      input.value = "";
    }
  });

  // ------------------------------------------------------------------
  // Logs View
  // ------------------------------------------------------------------
  function renderLogs() {
    const q = $("log-filter").value.trim().toLowerCase();
    const filtered = q
      ? state.logs.filter((e) => (e.ts + " " + e.level + " " + e.message).toLowerCase().includes(q))
      : state.logs;
    const sig = JSON.stringify(filtered);
    if (sig === state.sigs.logs) return;
    state.sigs.logs = sig;

    const box = $("log-box");
    const wasBottom = Math.abs(box.scrollHeight - box.clientHeight - box.scrollTop) < 35;
    box.textContent = "";
    if (!filtered.length) {
      box.textContent = "暂无匹配的日志";
      return;
    }
    const frag = document.createDocumentFragment();
    for (const e of filtered) {
      const div = document.createElement("div");
      div.className = "log-line " + e.level;
      div.textContent = e.ts + " " + e.level + " " + e.message;
      frag.appendChild(div);
    }
    box.appendChild(frag);
    if ($("chk-log-tail").checked && wasBottom) {
      box.scrollTop = box.scrollHeight;
    }
  }

  $("btn-clear-logs").onclick = async () => {
    await fetchJson("/api/logs/clear", { method: "POST" });
    state.logs = [];
    renderLogs();
    showToast("日志缓冲区已清空");
  };

  // ------------------------------------------------------------------
  // 3-Step First-run Setup Wizard
  // ------------------------------------------------------------------
  function setWizardStep(step) {
    state.wizardStep = step;
    document.querySelectorAll(".wiz-step").forEach((el) => {
      el.classList.toggle("active", Number(el.getAttribute("data-step")) === step);
    });
    for (let i = 1; i <= 3; i++) {
      $("wiz-pane-" + i).classList.toggle("active", i === step);
    }
    $("btn-wiz-prev").style.visibility = step > 1 ? "visible" : "hidden";
    $("btn-wiz-next").textContent = step === 3 ? "完成配置" : "下一步";
  }

  function openWizard() {
    $("wiz-pw").value = "";
    $("wiz-src-url").value = "";
    $("wiz-src-raw").value = "";
    $("wiz-src-file").value = "";
    setWizardStep(1);
    openModal("modal-wizard");
  }

  $("btn-open-wizard").onclick = openWizard;

  $("wiz-src-type").addEventListener("change", () => {
    const t = $("wiz-src-type").value;
    $("wiz-remote-wrap").style.display = t === "remote" ? "" : "none";
    $("wiz-upload-wrap").style.display = t === "upload" ? "" : "none";
  });

  $("btn-wizard-skip-all").onclick = async () => {
    try { await fetchJson("/api/setup/complete", { method: "POST" }); } catch (e) {}
    closeModal("modal-wizard");
  };

  $("btn-wiz-prev").onclick = () => {
    if (state.wizardStep > 1) setWizardStep(state.wizardStep - 1);
  };

  $("btn-wiz-next").onclick = async () => {
    const btn = $("btn-wiz-next");
    btn.disabled = true;
    try {
      if (state.wizardStep === 1) {
        const pw = $("wiz-pw").value;
        if (pw) {
          await fetchJson("/api/auth/password", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ new_password: pw }),
          });
          showToast("管理密码已设置");
        }
        setWizardStep(2);
      } else if (state.wizardStep === 2) {
        const stype = $("wiz-src-type").value;
        const name = $("wiz-src-name").value.trim() || "我的直播源";
        if (stype === "remote" && $("wiz-src-url").value.trim()) {
          await fetchJson("/api/sources", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              name,
              source_type: "remote",
              url: $("wiz-src-url").value.trim(),
              refresh_interval_hours: 24,
              proxy_mode: "ffmpeg",
            }),
          });
          showToast("首个远程播放源已添加");
        } else if (stype === "upload") {
          const f = $("wiz-src-file").files && $("wiz-src-file").files[0];
          const raw = $("wiz-src-raw").value.trim();
          if (f) {
            const fd = new FormData();
            fd.append("file", f);
            fd.append("name", name);
            fd.append("source_type", "upload");
            await fetchJson("/api/sources", { method: "POST", body: fd });
            showToast("首个本地文件源已上传");
          } else if (raw) {
            await fetchJson("/api/sources", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ name, source_type: "upload", raw_content: raw }),
            });
            showToast("首个播放源已保存");
          }
        }
        setWizardStep(3);
      } else {
        const patch = { playback_profile: $("wiz-profile").value, setup_completed: true };
        const epg = $("wiz-epg").value.trim();
        if (epg) patch.epg_url = epg;
        await fetchJson("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(patch),
        });
        await fetchJson("/api/setup/complete", { method: "POST" });
        closeModal("modal-wizard");
        showToast("初始化配置完成！");
        await Promise.all([loadSources(), loadChannels(), loadSubscriptions(), loadSettings()]);
        refreshAll(true);
      }
    } catch (e) {
      showToast("操作失败：" + e.message, true);
    } finally {
      btn.disabled = false;
    }
  };

  // ------------------------------------------------------------------
  // Global Toolbar Actions & Polling
  // ------------------------------------------------------------------
  $("btn-copy-m3u").onclick = () => {
    const url = (state.subsData && state.subsData.main && state.subsData.main.m3u_url) || (window.location.origin + "/iptv.m3u");
    copyText(url, " M3U 订阅地址");
  };

  $("btn-reload").onclick = async () => {
    try {
      const r = await fetchJson("/api/reload", { method: "POST" });
      showToast("已重载：" + r.channels + " 个发布频道");
      loadActiveViewData(true);
    } catch (e) {
      showToast("重载失败：" + e.message, true);
    }
  };

  $("btn-epg").onclick = async () => {
    $("btn-epg").disabled = true;
    try {
      const r = await fetchJson("/api/epg/refresh", { method: "POST" });
      showToast(r.ok ? "EPG 刷新成功" : "EPG 刷新失败", !r.ok);
      refreshAll(true);
    } catch (e) {
      showToast("EPG 刷新失败", true);
    } finally {
      $("btn-epg").disabled = false;
    }
  };

  $("chk-merge-lines").addEventListener("change", async () => {
    const enabled = $("chk-merge-lines").checked;
    $("chk-merge-lines").disabled = true;
    try {
      const r = await fetchJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ epg_optimize_tvg_name: enabled }),
      });
      $("chk-merge-lines").checked = !!r.epg_optimize_tvg_name;
      showToast(enabled ? "已开启合并同名线路，请在飞牛影视刷新直播源" : "已关闭线路合并，高清/标清独立显示");
      refreshAll(true);
    } catch (e) {
      $("chk-merge-lines").checked = !enabled;
      showToast("切换失败", true);
    } finally {
      $("chk-merge-lines").disabled = false;
    }
  });

  $("btn-preset-env").onclick = () => selectPlaybackProfile("env", "环境变量默认");

  const logoutBtn = $("btn-logout");
  if (logoutBtn) {
    logoutBtn.onclick = async () => {
      logoutBtn.disabled = true;
      try { await fetch("/api/logout", { method: "POST" }); } catch (e) {}
      window.location.replace("/login");
    };
  }

  $("btn-probe-all").onclick = async () => {
    try {
      const r = await fetchJson("/api/probe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ include_hidden: true }),
      });
      showToast(r.already_running ? "已有测活任务进行中" : "已启动全量低并发测活");
      refreshAll(true);
    } catch (e) {
      showToast("启动测活失败", true);
    }
  };

  $("btn-probe-filtered").onclick = async () => {
    const slugs = getFilteredChannels().map((c) => c.slug);
    if (!slugs.length) { showToast("当前筛选结果为空", true); return; }
    try {
      const r = await fetchJson("/api/probe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slugs }),
      });
      showToast(r.already_running ? "已有测活任务进行中" : ("已启动 " + slugs.length + " 个频道测活"));
      refreshAll(true);
    } catch (e) {
      showToast("启动测活失败", true);
    }
  };

  $("btn-probe-cancel").onclick = async () => {
    await fetchJson("/api/probe/cancel", { method: "POST" });
    showToast("正在取消测活");
    refreshAll(true);
  };

  $("btn-clear-history").onclick = async () => {
    await fetchJson("/api/history/clear", { method: "POST" });
    showToast("已清空观看记录");
    refreshAll(true);
  };

  ["ch-search", "ch-source-filter", "ch-group", "ch-probe-filter", "ch-vis-filter"].forEach((id) => {
    $(id).addEventListener(id === "ch-search" ? "input" : "change", () => {
      state.page = 1;
      renderChannels();
    });
  });

  $("log-level").addEventListener("change", () => refreshAll(true));
  $("log-filter").addEventListener("input", renderLogs);

  async function loadActiveViewData(manual) {
    if (state.view === "sources") await loadSources();
    else if (state.view === "channels") {
      await loadChannels();
      if (state.chSubtab === "groups") await loadGroups();
      if (state.chSubtab === "filters") await loadFilters();
    } else if (state.view === "subscriptions") await loadSubscriptions();
    else if (state.view === "settings") await loadSettings();
    await refreshAll(manual);
  }

  async function refreshAll(manual) {
    if (state.refreshing) {
      if (manual) state.refreshPending = true;
      return;
    }
    state.refreshing = true;
    try {
      const reqs = [fetchJson("/api/status")];
      const needHistory = state.view === "overview";
      const needChannels = state.view === "channels" && state.chSubtab === "list";
      const needLogs = state.view === "logs";
      if (needHistory) reqs.push(fetchJson("/api/history?limit=50"));
      if (needChannels) reqs.push(fetchJson("/api/channels?include_hidden=1"));
      if (needLogs) reqs.push(fetchJson("/api/logs?level=" + encodeURIComponent($("log-level").value) + "&limit=300"));

      const results = await Promise.all(reqs);
      let idx = 0;
      renderStatus(results[idx++]);
      if (needHistory) {
        state.history = (results[idx++].entries) || [];
        renderHistory();
      }
      if (needChannels) {
        state.channels = (results[idx++].channels) || [];
        renderChannels();
      }
      if (needLogs) {
        state.logs = (results[idx++].entries) || [];
        renderLogs();
      }
    } catch (e) {
      // ignore transient errors
    } finally {
      state.refreshing = false;
      if (state.refreshPending) {
        state.refreshPending = false;
        refreshAll(false);
      }
    }
  }

  function schedule() {
    clearInterval(state.timer);
    if ($("chk-auto").checked) {
      state.timer = setInterval(() => {
        if (!document.hidden) refreshAll(false);
      }, 3000);
    }
  }
  $("chk-auto").addEventListener("change", schedule);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && $("chk-auto").checked) refreshAll(false);
  });

  // Initial load: status + history + subscriptions (for token-aware copy link) + settings
  refreshAll(false);
  loadSubscriptions();
  loadSettings();
  schedule();
})();
