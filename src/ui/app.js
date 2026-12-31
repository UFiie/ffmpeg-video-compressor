// SPDX-License-Identifier: LicenseRef-MITNC-1.1
// Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

(() => {
  "use strict";

  // 单个视频可独立覆盖的参数键（编码器 encoder 与输出目录 output_dir 始终全局共用）
  const TASK_OPTION_KEYS = [
    "mode",
    "target_value",
    "target_unit",
    "quality",
    "resolution",
    "max_fps",
    "audio_mode",
    "output_ext",
    "enable_hw_scale",
    "enable_avx512",
    "cpu_affinity",
    "encoding_preset",
    "rate_control",
  ];

  const ENCODING_PRESET_KEYS = ["ultrafast", "fast", "balanced", "slow", "slower"];
  const ENCODING_PRESET_LABELS = {
    ultrafast: "极速 · 画质较糙",
    fast: "偏快 · 略降画质",
    balanced: "均衡 · 推荐",
    slow: "精细 · 耗时较长",
    slower: "极致 · 耗时最长",
  };
  const ENCODING_PRESET_HINTS = {
    ultrafast: "压制最快，但同体积下画质最粗糙，暗部和运动画面易出现色块（硬件编码差异较小）",
    fast: "速度较快，同体积下画质略低于均衡，适合赶时间出片",
    balanced: "体积已固定，速度与画质最均衡（日常推荐）",
    slow: "同体积下细节更扎实，耗时明显增加，适合大幅压缩",
    slower: "极致打磨画质，CPU 软编耗时最长且提升有限，建议小片源使用",
  };

  const RATE_CONTROL_OPTIONS = [
    { value: "abr_1pass", label: "1-pass ABR (动态平均)" },
    { value: "abr_2pass", label: "2-pass ABR (两遍动态)" },
    { value: "cbr", label: "CBR (恒定码率)" },
  ];
  const RATE_CONTROL_HINTS = {
    abr_1pass: "按平均码率分配，简单画面省下的比特让给复杂画面",
    abr_2pass: "先分析全片再编码，体积更准、静止+翻页类画面画质更好，耗时约增加 30–50%",
    cbr: "恒定码率输出，静止画面也会填满码率；仅适合严格恒定带宽场景",
  };

  const state = {
    hostname: "",
    theme: "light",
    windowState: { frameless: true, maximized: false },
    bootstrapped: false,
    pendingBackendEvents: [],
    hardware: null,
    hardwareProbing: false,
    userTouchedEncoder: false,
    ffmpegInfo: null,
    ffmpegHealth: null,
    ffmpegHealthBusy: false,
    ffmpegUpdating: false,
    ffmpegLatest: "",
    ffmpegHasUpdate: false,
    appInfo: null,
    appUpdateCheck: null,
    appUpdating: false,
    appApplying: false,
    appUpdateStage: "idle",
    appLastNoticeError: "",
    tasks: [],
    selectedTaskId: null,
    queueRunning: false,
    editScope: "global", // "global" | "task"
    options: {
      encoder: "",
      mode: "target_size",
      target_value: 2.5,
      target_unit: "GB",
      quality: 24,
      resolution: "original",
      max_fps: "original",
      audio_mode: "smart",
      output_dir: "",
      output_ext: ".mp4",
      enable_hw_scale: true,
      enable_avx512: false,
      cpu_affinity: [],
      encoding_preset: "balanced",
      rate_control: "abr_1pass",
      concurrency_mode: "auto",
      theme: "light",
      close_action: "ask",
    },
    manualCmdEnabled: false,
    affinityManualOpen: false,
    lastAutoCommand: "",
    previewTimer: null,
    taskSyncTimer: null,
    pendingTaskSync: null,
    pendingDeleteTaskId: null,
  };

  const $ = (id) => document.getElementById(id);

  function getApi() {
    return window.pywebview && window.pywebview.api;
  }

  // ==================== 工具函数 ====================
  function showToast(message, type = "info") {
    const container = $("toast-container");
    if (!container) return;
    const el = document.createElement("div");
    const cls =
      type === "error"
        ? "toast-error"
        : type === "success"
        ? "toast-success"
        : type === "warn"
        ? "toast-warn"
        : "";
    el.className = `toast ${cls}`.trim();
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => el.remove(), type === "warn" || type === "error" ? 4600 : 3000);
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatCpuList(cpus) {
    const list = Array.from(cpus || []).map(Number).sort((a, b) => a - b);
    if (list.length <= 8) return list.join(",");
    return `${list.slice(0, 6).join(",")}…共${list.length}核`;
  }

  function formatDuration(sec) {
    if (!sec || sec <= 0) return "00:00";
    const s = Math.round(sec);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  }

  function formatSize(mb) {
    if (mb == null || isNaN(mb)) return "--";
    if (mb >= 1024) return `${(mb / 1024).toFixed(2)} GB`;
    return `${mb.toFixed(2)} MB`;
  }

  function formatBitrate(kbps) {
    if (kbps == null || isNaN(kbps) || kbps <= 0) return "--";
    if (kbps >= 1000) return `${(kbps / 1000).toFixed(2)} Mbps`;
    return `${Math.round(kbps)} kbps`;
  }

  function formatFps(fps) {
    if (!fps || isNaN(fps) || fps <= 0) return "--";
    return Number.isInteger(fps) ? `${fps} fps` : `${Number(fps.toFixed(2))} fps`;
  }

  function formatAudioStrategyLabel(strategy) {
    if (!strategy) return "--";
    if (strategy === "no_audio") return "无音轨 (-an)";
    if (strategy.startsWith("smart_copy")) {
      const m = strategy.match(/\(.*,\s*(\d+k)\)/i);
      return m ? `无损复制 ${m[1]}` : "智能无损复制";
    }
    if (strategy.startsWith("smart_transcode")) return "AAC 192k";
    if (strategy.startsWith("copy")) {
      const m = strategy.match(/\(.*,\s*(\d+k)\)/i);
      return m ? `原样复制 ${m[1]}` : "原样复制";
    }
    if (strategy.includes("aac 64k")) return "AAC 64k · 1ch";
    if (strategy.includes("aac 128k")) return "AAC 128k";
    if (strategy.includes("aac 192k")) return "AAC 192k";
    return strategy;
  }

  function updateSliderFill(slider) {
    if (!slider) return;
    const min = parseFloat(slider.min);
    const max = parseFloat(slider.max);
    const val = parseFloat(slider.value);
    const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
    slider.style.background = `linear-gradient(to right, var(--accent) 0%, var(--accent) ${pct}%, var(--slider-track) ${pct}%, var(--slider-track) 100%)`;
  }

  function getEncoderVendor(encoder) {
    if (!encoder) return "cpu";
    if (encoder.endsWith("_nvenc")) return "nvenc";
    if (encoder.endsWith("_amf")) return "amf";
    if (encoder.endsWith("_qsv")) return "qsv";
    return "cpu";
  }

  function vendorFriendlyName(vendor) {
    const map = {
      nvidia: "NVIDIA NVENC",
      nvenc: "NVIDIA NVENC",
      amd: "AMD AMF",
      amf: "AMD AMF",
      intel: "Intel QSV",
      qsv: "Intel QSV",
      cpu: "CPU 软编",
    };
    return map[vendor] || "CPU 软编";
  }

  function statusLabel(task) {
    if (task.status === "running") {
      return `压缩中 ${Math.round(task.percent || 0)}%`;
    }
    const map = {
      pending: "等待压缩",
      done: "已完成 ✓",
      cancelled: "已取消",
      error: "异常",
    };
    return map[task.status] || task.status;
  }

  function qualityDesc(q) {
    if (q <= 17) return `${q} · 近无损（易膨胀）`;
    if (q <= 21) return `${q} · 高画质`;
    if (q <= 26) return `${q} · 均衡推荐`;
    if (q <= 31) return `${q} · 偏高压缩`;
    return `${q} · 极限压缩`;
  }

  // B1 方案：精致统一 SVG 视频占位封面（按视频分辨率/编码细微区分渐变色调）
  function renderVideoThumbSvg(media) {
    const codec = String((media && media.video_codec) || "").toLowerCase();
    const shortSide = Math.min(
      (media && (media.display_width || media.width)) || 0,
      (media && (media.display_height || media.height)) || 0
    );
    let c1 = "#1e40af";
    let c2 = "#3b82f6";
    let c3 = "#93c5fd";
    if (shortSide >= 2160) {
      c1 = "#312e81";
      c2 = "#6366f1";
      c3 = "#a5b4fc";
    } else if (codec.includes("av1")) {
      c1 = "#4c1d95";
      c2 = "#7c3aed";
      c3 = "#c4b5fd";
    } else if (codec.includes("hevc") || codec.includes("265")) {
      c1 = "#1e3a8a";
      c2 = "#2563eb";
      c3 = "#7dd3fc";
    } else {
      c1 = "#0f172a";
      c2 = "#1d4ed8";
      c3 = "#60a5fa";
    }
    const resTag =
      shortSide >= 2160 ? "4K" : shortSide >= 1440 ? "2K" : shortSide >= 1080 ? "1080P" : shortSide >= 720 ? "720P" : "HD";
    const gid = `th_${Math.abs((media && media.file_size_bytes) || 1) % 99999}_${resTag}`;
    return `<svg viewBox="0 0 160 96" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
      <defs>
        <linearGradient id="${gid}" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stop-color="${c1}"/>
          <stop offset="58%" stop-color="${c2}"/>
          <stop offset="100%" stop-color="${c3}"/>
        </linearGradient>
      </defs>
      <rect width="160" height="96" fill="url(#${gid})"/>
      <circle cx="132" cy="22" r="28" fill="#ffffff" opacity="0.14"/>
      <polygon points="0,96 46,42 94,76 132,38 160,72 160,96" fill="#0f172a" opacity="0.34"/>
      <polygon points="24,96 76,34 128,96" fill="#ffffff" opacity="0.12"/>
      <circle cx="80" cy="45" r="15" fill="rgba(15,23,42,0.34)" stroke="rgba(255,255,255,0.5)" stroke-width="1.4"/>
      <polygon points="76,39 87,45 76,51" fill="#ffffff" opacity="0.92"/>
      <rect x="7" y="7" width="38" height="15" rx="4" fill="rgba(15,23,42,0.46)"/>
      <text x="26" y="17.5" text-anchor="middle" fill="#ffffff" font-size="8.5" font-weight="700" font-family="-apple-system,Segoe UI,sans-serif">${resTag}</text>
    </svg>`;
  }

  // ==================== 主题与无边框窗口状态 ====================
  function applyTheme(theme, { persist = false } = {}) {
    const safe = theme === "dark" ? "dark" : "light";
    state.theme = safe;
    state.options.theme = safe;
    document.documentElement.setAttribute("data-theme", safe);
    const seg = $("theme-seg");
    if (seg) {
      seg.querySelectorAll("[data-theme-val]").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.themeVal === safe);
      });
    }
    if (persist) {
      const api = getApi();
      if (api && api.save_theme) {
        api.save_theme(safe).catch(() => {});
      }
    }
  }

  function applyCloseAction(action, { persist = false } = {}) {
    const safe = action === "tray" || action === "exit" ? action : "ask";
    state.options.close_action = safe;
    const seg = $("close-action-seg");
    if (seg) {
      seg.querySelectorAll("[data-close-action]").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.closeAction === safe);
      });
    }
    if (persist) {
      const api = getApi();
      if (api && api.save_close_action) {
        return api.save_close_action(safe).catch(() => {});
      }
    }
    return Promise.resolve();
  }

  function applyWindowState(ws) {
    if (!ws) return;
    state.windowState = {
      frameless: ws.frameless !== false,
      maximized: Boolean(ws.maximized),
    };
    document.body.classList.toggle("is-native-frame", !state.windowState.frameless);
    document.body.classList.toggle("is-maximized", state.windowState.maximized);

    const maxBtn = $("btn-win-max");
    const maxIcon = $("win-max-icon");
    if (maxBtn && maxIcon) {
      if (state.windowState.maximized) {
        maxBtn.title = "还原";
        maxBtn.setAttribute("aria-label", "还原");
        maxIcon.innerHTML =
          '<path d="M3.5 3.5V2.2A1 1 0 0 1 4.5 1.2h5.3a1 1 0 0 1 1 1v5.3a1 1 0 0 1-1 1H8.5"/><rect x="1.2" y="3.5" width="7.3" height="7.3" rx="1"/>';
      } else {
        maxBtn.title = "最大化";
        maxBtn.setAttribute("aria-label", "最大化");
        maxIcon.innerHTML = '<rect x="1.5" y="1.5" width="9" height="9" rx="1.2"/>';
      }
    }
  }

  function bindFramelessWindowInteractions() {
    // 窗口控制按钮
    $("btn-win-min")?.addEventListener("click", () => getApi()?.window_minimize());
    $("btn-win-max")?.addEventListener("click", async () => {
      const res = await getApi()?.window_toggle_maximize();
      if (res && typeof res.maximized === "boolean") {
        applyWindowState({ ...state.windowState, maximized: res.maximized });
      }
    });
    $("btn-win-close")?.addEventListener("click", () => getApi()?.window_close());

    // 顶栏空白区域与品牌区域：3px 阈值触发原生拖拽，双击即时最大化/还原
    const dragZones = [$("titlebar-drag-spacer"), $("brand-drag-area")].filter(Boolean);
    dragZones.forEach((zone) => {
      zone.addEventListener("mousedown", (e) => {
        if (!state.windowState.frameless || e.button !== 0) return;
        if (e.target.closest("button, select, input, a, .popover")) return;

        if (e.detail >= 2) {
          e.preventDefault();
          getApi()?.window_toggle_maximize();
          return;
        }

        const startX = e.screenX;
        const startY = e.screenY;
        const onMove = (mv) => {
          if (Math.abs(mv.screenX - startX) >= 3 || Math.abs(mv.screenY - startY) >= 3) {
            cleanup();
            getApi()?.window_start_drag();
          }
        };
        const cleanup = () => {
          window.removeEventListener("mousemove", onMove);
          window.removeEventListener("mouseup", cleanup);
        };
        window.addEventListener("mousemove", onMove);
        window.addEventListener("mouseup", cleanup);
      });
    });

    // 8 方向边缘缩放热区
    let resizing = false;
    let stepInFlight = false;
    document.querySelectorAll(".resize-handle[data-edge]").forEach((handle) => {
      handle.addEventListener("pointerdown", async (e) => {
        if (!state.windowState.frameless || state.windowState.maximized || e.button !== 0) return;
        e.preventDefault();
        const edge = handle.dataset.edge;
        const api = getApi();
        if (!api || !api.window_begin_resize) return;
        try {
          handle.setPointerCapture(e.pointerId);
        } catch (_) {}
        const res = await api.window_begin_resize(edge);
        if (res && res.ok) {
          resizing = true;
          stepInFlight = false;
        }
      });

      handle.addEventListener("pointermove", () => {
        if (!resizing || stepInFlight) return;
        const api = getApi();
        if (!api || !api.window_step_resize) return;
        stepInFlight = true;
        api
          .window_step_resize()
          .catch(() => {})
          .finally(() => {
            stepInFlight = false;
          });
      });

      const stopResize = (e) => {
        if (!resizing) return;
        resizing = false;
        stepInFlight = false;
        try {
          handle.releasePointerCapture(e.pointerId);
        } catch (_) {}
        getApi()?.window_end_resize?.();
      };
      handle.addEventListener("pointerup", stopResize);
      handle.addEventListener("pointercancel", stopResize);
    });
  }

  // ==================== Popover 气泡管理 ====================
  function closeAllPopovers() {
    document.querySelectorAll(".popover.open").forEach((p) => p.classList.remove("open"));
    $("btn-settings-popover")?.classList.remove("active");
    $("btn-info-popover")?.classList.remove("active");
  }

  function togglePopover(popoverId, btnId) {
    const pop = $(popoverId);
    const btn = $(btnId);
    if (!pop || !btn) return;
    const willOpen = !pop.classList.contains("open");
    closeAllPopovers();
    if (willOpen) {
      const btnRect = btn.getBoundingClientRect();
      const popWidth = popoverId === "info-popover" ? 356 : 332;
      const clampedLeft = Math.max(12, Math.min(btnRect.left - 8, window.innerWidth - popWidth - 12));
      pop.style.left = `${clampedLeft}px`;
      pop.classList.add("open");
      btn.classList.add("active");
    }
  }

  // ==================== 参数作用域与任务选项辅助 ====================
  function pickTaskOptions(src) {
    const out = {};
    TASK_OPTION_KEYS.forEach((k) => {
      if (src && k in src) out[k] = src[k];
    });
    return out;
  }

  function getSelectedTask() {
    if (!state.selectedTaskId) return null;
    return state.tasks.find((t) => t.id === state.selectedTaskId) || null;
  }

  // 返回当前右侧面板展示并参与预览的有效参数（encoder 与 output_dir 始终全局共用）
  function getActiveOptions() {
    const task = getSelectedTask();
    if (state.editScope === "task" && task && task.custom_options) {
      return {
        ...state.options,
        ...task.custom_options,
        encoder: state.options.encoder,
        output_dir: state.options.output_dir,
      };
    }
    return { ...state.options };
  }

  function formatCustomSummary(opts) {
    if (!opts) return "";
    const parts = [];
    if (opts.mode === "quality") {
      parts.push(`画质 Q${opts.quality ?? 24}`);
    } else {
      parts.push(`目标 ${opts.target_value ?? 2.5} ${opts.target_unit || "GB"}`);
    }
    if (opts.resolution && opts.resolution !== "original") {
      parts.push(opts.resolution);
    }
    if (opts.max_fps && opts.max_fps !== "original") {
      parts.push(`${opts.max_fps}fps`);
    }
    const audioMap = {
      smart: "智能音频",
      copy: "无损音频",
      aac_192: "AAC 192k",
      aac_128: "AAC 128k",
      aac_64: "AAC 64k",
    };
    if (opts.audio_mode && opts.audio_mode !== "smart") {
      parts.push(audioMap[opts.audio_mode] || opts.audio_mode);
    }
    if (opts.output_ext === ".mkv") {
      parts.push("MKV");
    }
    if (opts.enable_avx512) {
      parts.push("AVX-512");
    }
    if (Array.isArray(opts.cpu_affinity) && opts.cpu_affinity.length > 0) {
      parts.push(`亲和性 CPU ${formatCpuList(opts.cpu_affinity)}`);
    }
    return `独立设置：${parts.join(" · ")}`;
  }

  async function flushPendingTaskSync() {
    if (state.taskSyncTimer) {
      clearTimeout(state.taskSyncTimer);
      state.taskSyncTimer = null;
    }
    const pending = state.pendingTaskSync;
    state.pendingTaskSync = null;
    if (!pending) return;
    const api = getApi();
    if (api) {
      try {
        await api.set_task_options(pending.taskId, pending.options);
      } catch (err) {
        console.error("set_task_options error:", err);
      }
    }
  }

  function scheduleTaskOptionSync(taskId, customOpts) {
    state.pendingTaskSync = { taskId, options: { ...customOpts } };
    clearTimeout(state.taskSyncTimer);
    state.taskSyncTimer = setTimeout(() => {
      flushPendingTaskSync();
    }, 120);
  }

  function updateActiveOption(patch, { rerenderQueue = false } = {}) {
    if (state.editScope === "task") {
      const task = getSelectedTask();
      if (!task) {
        state.editScope = "global";
      } else if (task.status === "running") {
        showToast("正在压制的任务无法修改独立参数", "error");
        syncFormFromOptions();
        return;
      } else {
        const hadCustom = Boolean(task.custom_options);
        if (!task.custom_options) {
          task.custom_options = pickTaskOptions(state.options);
        }
        Object.assign(task.custom_options, patch);
        scheduleTaskOptionSync(task.id, task.custom_options);
        if (!hadCustom || rerenderQueue) {
          renderQueue();
        } else {
          const summaryEl = document.querySelector(`[data-custom-summary-id="${task.id}"]`);
          if (summaryEl) {
            summaryEl.textContent = formatCustomSummary(task.custom_options);
          }
        }
        renderScopeBar();
        schedulePreview();
        return;
      }
    }
    Object.assign(state.options, patch);
    renderScopeBar();
    schedulePreview();
  }

  function renderScopeBar() {
    const bar = $("scope-bar");
    const panel = $("config-panel");
    const taskBtn = $("btn-scope-task");
    const resetBtn = $("btn-reset-task-opts");
    const applyAllBtn = $("btn-apply-to-all");
    const hintEl = $("scope-hint");
    if (!bar || !taskBtn || !hintEl) return;

    const selected = getSelectedTask();
    const customCount = state.tasks.filter((t) => Boolean(t.custom_options)).length;
    const isTaskRunning = Boolean(selected && selected.status === "running");

    if (!selected && state.editScope === "task") {
      state.editScope = "global";
    }

    taskBtn.disabled = !selected || isTaskRunning;
    taskBtn.title = !selected
      ? "请先添加视频任务"
      : isTaskRunning
      ? "正在压制的任务无法修改独立参数"
      : "仅对当前选中的视频生效";

    const isTaskMode = state.editScope === "task" && Boolean(selected);
    bar.classList.toggle("is-task", isTaskMode);
    if (panel) panel.classList.toggle("scope-task-active", isTaskMode);

    document.querySelectorAll(".scope-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.scope === (isTaskMode ? "task" : "global"));
    });

    if (isTaskMode) {
      resetBtn.classList.remove("hidden");
      applyAllBtn.classList.remove("hidden");
      applyAllBtn.textContent = "应用到全部";
      hintEl.textContent = `正在单独配置「${selected.media.filename}」（编码器与输出目录仍全队共用）`;
    } else {
      resetBtn.classList.add("hidden");
      applyAllBtn.classList.toggle("hidden", customCount === 0);
      applyAllBtn.textContent = `全部同步为全局 (${customCount})`;
      if (selected && selected.custom_options) {
        hintEl.textContent = `当前浏览全局默认；选中的「${selected.media.filename}」已单独设置，切至「仅当前视频」可编辑`;
      } else if (customCount > 0) {
        hintEl.textContent = `修改作用于未单独设置的视频（队列中另有 ${customCount} 个视频已单独设置）`;
      } else {
        hintEl.textContent = "修改的参数将作用于所有未单独设置的视频（编码器与输出目录全局共用）";
      }
    }
  }

  // ==================== 硬件编码器与信息气泡渲染 ====================
  function updateStartQueueButtonState() {
    const startBtn = $("btn-start-queue");
    if (!startBtn) return;
    const hasPending = state.tasks.some((t) => t.status === "pending");
    startBtn.disabled = !hasPending || state.hardwareProbing;
    startBtn.title = state.hardwareProbing
      ? "正在检测硬件能力，请等待自检完成后再开始压缩"
      : "";
  }

  function updateRedetectButtonState() {
    const btn = $("btn-redetect");
    if (!btn) return;
    const icon = btn.querySelector(".redetect-icon");
    const label = btn.querySelector(".redetect-label");
    btn.disabled = state.hardwareProbing || state.queueRunning || state.ffmpegUpdating;
    icon?.classList.toggle("spinning", state.hardwareProbing);
    if (label) {
      label.textContent = state.hardwareProbing ? "检测中..." : "重新检测";
    }
  }

  function renderDeviceInfo() {
    const hw = state.hardware;
    const el = $("info-device-val");
    if (!el) return;
    const host = state.hostname || (hw && hw.hostname) || "未知主机";
    if (state.hardwareProbing || (hw && hw.probing)) {
      el.textContent = "正在检测硬件能力……";
      el.title = `${host} · 正在后台检测可用硬件编码器`;
      return;
    }
    if (hw && hw.probe_error) {
      el.textContent = "硬件检测失败，请重新检测";
      el.title = `${host} · ${hw.probe_error}`;
      return;
    }
    const recEnc = (hw && hw.recommended_encoder) || state.options.encoder || "";
    const vendorName = vendorFriendlyName(getEncoderVendor(recEnc));
    el.textContent = `${host} · ${vendorName}`;
    if (hw && hw.from_cache) {
      const durStr = hw.probe_duration_sec != null ? `（上次自检 ${hw.probe_duration_sec.toFixed(2)}s）` : "";
      el.title = `已从缓存加载硬件信息 · 推荐 ${recEnc || "无"}${durStr}`;
    } else if (hw && hw.probe_duration_sec != null) {
      el.title = `硬件自检完成 · ${hw.probe_duration_sec.toFixed(2)}s · 推荐 ${recEnc || "无"}`;
    }
  }

  function renderOutputDirDisplay() {
    const el = $("output-dir-display");
    if (!el) return;
    const dir = (state.options.output_dir || "").trim();
    el.textContent = dir || "默认与源文件同目录";
    el.title = dir || "默认与源文件同目录";
  }

  function renderHardware() {
    const hw = state.hardware;
    const select = $("encoder-select");
    if (!hw || !select) return;

    const isProbing = Boolean(state.hardwareProbing || hw.probing);
    select.innerHTML = "";

    if (isProbing) {
      const opt = document.createElement("option");
      opt.value = state.options.encoder || "libx265";
      opt.textContent = "正在检测硬件能力……";
      select.appendChild(opt);
      select.disabled = true;
      document.querySelectorAll(".codec-pill").forEach((btn) => {
        btn.disabled = true;
        btn.classList.remove("active");
      });
      renderDeviceInfo();
      updateHwScaleControl();
      updateStartQueueButtonState();
      updateRedetectButtonState();
      return;
    }

    select.disabled = false;
    const details = hw.details || [];
    const hwGroup = document.createElement("optgroup");
    hwGroup.label = "可用硬件编码器";
    const cpuGroup = document.createElement("optgroup");
    cpuGroup.label = "CPU 软编兜底";
    const unavailableGroup = document.createElement("optgroup");
    unavailableGroup.label = "本机不可用";

    const vendorTag = { nvidia: "NVIDIA", amd: "AMD", intel: "Intel", cpu: "CPU" };

    details.forEach((item) => {
      const opt = document.createElement("option");
      opt.value = item.encoder;
      const label = `${item.encoder} [${vendorTag[item.vendor] || item.vendor} · ${item.codec.toUpperCase()}]`;
      if (item.available) {
        opt.textContent = item.encoder === hw.recommended_encoder ? `★ ${label}` : label;
        if (item.is_hardware) hwGroup.appendChild(opt);
        else cpuGroup.appendChild(opt);
      } else {
        opt.textContent = `${label} (不可用)`;
        opt.disabled = true;
        unavailableGroup.appendChild(opt);
      }
    });

    if (hwGroup.children.length > 0) select.appendChild(hwGroup);
    if (cpuGroup.children.length > 0) select.appendChild(cpuGroup);
    if (unavailableGroup.children.length > 0) select.appendChild(unavailableGroup);

    const availableList = hw.available_encoders || [];
    if (
      !state.options.encoder ||
      (availableList.length > 0 && !availableList.includes(state.options.encoder))
    ) {
      state.options.encoder = hw.recommended_encoder || availableList[0] || "libx265";
    }
    select.value = state.options.encoder;

    renderDeviceInfo();
    updateCodecPills();
    updateHwScaleControl();
    updateStartQueueButtonState();
    updateRedetectButtonState();
  }

  function updateCodecPills() {
    const hw = state.hardware;
    const details = (hw && hw.details) || [];
    const activeItem = details.find((d) => d.encoder === state.options.encoder);
    const activeCodec = activeItem ? activeItem.codec : "";

    document.querySelectorAll(".codec-pill").forEach((btn) => {
      const codec = btn.dataset.codec;
      const hasAvailable = details.some((d) => d.codec === codec && d.available);
      btn.disabled = !hasAvailable;
      btn.classList.toggle("active", codec === activeCodec);
    });
  }

  // ==================== FFmpeg 信息气泡与管理弹窗 ====================
  function renderFfmpegBadge() {
    const info = state.ffmpegInfo;
    const verEl = $("info-ffmpeg-ver");
    const srcEl = $("info-ffmpeg-src");
    if (verEl) {
      if (info && info.probing) {
        verEl.textContent = "检测中...";
      } else if (!info || !info.available) {
        verEl.textContent = "未就绪";
      } else {
        const ver = String(info.version || "--");
        verEl.textContent = ver.startsWith("v") ? ver : `v${ver}`;
      }
    }
    if (srcEl) {
      srcEl.textContent = info && info.available ? (info.is_bundled ? "便携 bin/" : "系统 PATH") : "未检测";
    }
  }

  function setFfmpegBanner(text, level = "") {
    const el = $("ff-status-banner");
    if (!el) return;
    if (!text) {
      el.className = "modal-status-banner hidden";
      el.textContent = "";
      return;
    }
    el.textContent = text;
    el.className = `modal-status-banner${level ? ` is-${level}` : ""}`;
  }

  function renderFfmpegModal() {
    const info = state.ffmpegInfo || {};
    $("ff-cur-version").textContent = info.version || "未知";
    const srcPill = $("ff-source-pill");
    if (srcPill) {
      srcPill.textContent = info.is_bundled ? "便携 bin/" : "系统 PATH";
      srcPill.className = `mini-pill ${info.is_bundled ? "mini-pill-hw" : "mini-pill-sw"}`;
    }
    const pathEl = $("ff-bin-path");
    if (pathEl) {
      pathEl.textContent = info.ffmpeg_path || "未检测到";
      pathEl.title = info.ffmpeg_path || "";
    }

    const latestEl = $("ff-latest-version");
    if (latestEl) {
      latestEl.textContent = state.ffmpegLatest || "未检查（纯手动触发）";
    }

    const updating = state.ffmpegUpdating;
    const lockedByQueue = state.queueRunning;

    $("btn-ff-check").disabled = updating;
    $("btn-ff-update").classList.toggle("hidden", updating || !state.ffmpegHasUpdate);
    $("btn-ff-update").disabled = updating || lockedByQueue;
    $("btn-ff-cancel").classList.toggle("hidden", !updating);
    $("btn-close-ffmpeg-modal").disabled = updating;

    const rollbackBtn = $("btn-ff-rollback");
    if (rollbackBtn) {
      const showRollback = Boolean(info.has_backup) && !updating;
      rollbackBtn.classList.toggle("hidden", !showRollback);
      rollbackBtn.disabled = lockedByQueue;
      rollbackBtn.textContent = info.backup_version ? `回滚至 ${info.backup_version}` : "回滚至上一版本";
    }

    $("ff-progress-box").classList.toggle("hidden", !updating);
    renderFfmpegHealthSection();
  }

  function formatIntegrityLabel(integrity) {
    if (!integrity) {
      return { text: "未校验（按需触发）", cls: "mini-pill-sw" };
    }
    const srcMap = {
      official_portable: "官方便携版",
      in_app_update: "应用内更新",
      verified_mixed: "受信任来源",
      custom: "自定义版本",
    };
    const overall = integrity.overall;
    if (overall === "verified") {
      const src = srcMap[integrity.source] || "可信来源";
      return { text: `✓ 已通过 · ${src}`, cls: "mini-pill-hw" };
    }
    if (overall === "custom") {
      return { text: "自定义版本（非随附）", cls: "mini-pill-sw" };
    }
    if (overall === "mismatch") {
      return { text: "校验不匹配", cls: "mini-pill-warn" };
    }
    if (overall === "missing") {
      return { text: "bin/ 目录未内置", cls: "mini-pill-sw" };
    }
    if (overall === "error") {
      return { text: "校验异常", cls: "mini-pill-warn" };
    }
    return { text: "缺少标准校验清单", cls: "mini-pill-sw" };
  }

  function formatMotwLabel(motw, isBundled) {
    if (!isBundled) {
      return { text: "仅限便携 bin/ 管理", cls: "mini-pill-sw" };
    }
    if (!motw) {
      return { text: "未检测", cls: "mini-pill-sw" };
    }
    const map = {
      absent: { text: "未检测到", cls: "mini-pill-hw" },
      present: { text: "存在下载标记 (MotW)", cls: "mini-pill-warn" },
      unsupported: { text: "文件系统不支持", cls: "mini-pill-sw" },
      denied: { text: "无读取权限", cls: "mini-pill-warn" },
      error: { text: "检测异常", cls: "mini-pill-warn" },
      unknown: { text: "未检测到文件", cls: "mini-pill-sw" },
    };
    return map[motw.overall] || { text: motw.overall || "未知", cls: "mini-pill-sw" };
  }

  function renderFfmpegHealthSection() {
    const latEl = $("ff-health-latency");
    const motwEl = $("ff-health-motw");
    const intEl = $("ff-health-integrity");
    const unblockRow = $("ff-unblock-row");
    const diagNotes = $("ff-diag-notes");
    if (!latEl || !motwEl || !intEl) return;

    const health = state.ffmpegHealth;
    const busy = state.ffmpegHealthBusy || state.ffmpegUpdating;
    const locked = busy || state.queueRunning || state.hardwareProbing;

    if ($("btn-ff-verify")) $("btn-ff-verify").disabled = busy;
    if ($("btn-ff-diagnose")) $("btn-ff-diagnose").disabled = busy || state.hardwareProbing;
    if ($("btn-ff-unblock")) $("btn-ff-unblock").disabled = locked;

    const info = state.ffmpegInfo || {};
    const isBundled = health ? Boolean(health.is_bundled) : Boolean(info.is_bundled);

    if (!health) {
      latEl.textContent = "--";
      motwEl.innerHTML = `<span class="mini-pill mini-pill-sw">读取中...</span>`;
      intEl.innerHTML = `<span class="mini-pill mini-pill-sw">未校验（按需触发）</span>`;
      unblockRow?.classList.add("hidden");
      diagNotes?.classList.add("hidden");
      return;
    }

    // 1. 启动耗时
    const warmMs = health.ffmpeg_warm_ms;
    const statusMap = {
      normal: { text: "正常", cls: "mini-pill-hw" },
      slow: { text: "较慢", cls: "mini-pill-warn" },
      abnormal: { text: "异常偏慢", cls: "mini-pill-warn" },
      error: { text: "检测失败", cls: "mini-pill-warn" },
    };
    const st = statusMap[health.perf_status] || { text: "待诊断", cls: "mini-pill-sw" };
    if (typeof warmMs === "number" && warmMs > 0) {
      let deltaHtml = "";
      if (typeof health.delta_ms === "number" && health.delta_ms !== 0) {
        const sign = health.delta_ms > 0 ? "+" : "";
        deltaHtml = `<span class="mini-pill ${health.delta_ms < 0 ? "mini-pill-hw" : "mini-pill-sw"}">${sign}${health.delta_ms.toFixed(0)} ms</span>`;
      }
      latEl.innerHTML = `<span>${Math.round(warmMs)} ms</span><span class="mini-pill ${st.cls}">${st.text}</span>${deltaHtml}`;
    } else {
      latEl.innerHTML = `<span class="mini-pill mini-pill-sw">点击「启动诊断」实测</span>`;
    }

    // 2. MotW 状态
    const motwMeta = formatMotwLabel(health.motw, isBundled);
    motwEl.innerHTML = `<span class="mini-pill ${motwMeta.cls}">${escapeHtml(motwMeta.text)}</span>`;

    // 3. 完整性校验状态
    const intMeta = formatIntegrityLabel(health.integrity);
    const hashMsTxt =
      health.integrity && health.integrity.total_hash_ms > 0
        ? ` <span class="ff-diag-hash">(${Math.round(health.integrity.total_hash_ms)} ms)</span>`
        : "";
    intEl.innerHTML = `<span class="mini-pill ${intMeta.cls}">${escapeHtml(intMeta.text)}</span>${hashMsTxt}`;

    // 4. 仅便携版且检测到 MotW 时，展示显式单次解除入口（D1=A）
    const showUnblock = Boolean(isBundled && health.motw && health.motw.any_present);
    unblockRow?.classList.toggle("hidden", !showUnblock);

    // 5. 详细诊断/校验结果（仅在实测诊断、异常耗时或已校验时展示，保持正常态简洁）
    const showNotes = Boolean(
      health.benchmarked ||
        health.integrity ||
        health.perf_status === "abnormal" ||
        health.perf_status === "slow"
    );
    if (diagNotes) {
      if (!showNotes) {
        diagNotes.classList.add("hidden");
        diagNotes.innerHTML = "";
      } else {
        const lines = [];
        if (health.benchmarked && typeof health.ffmpeg_first_ms === "number") {
          const fpTxt = typeof health.ffprobe_ms === "number" ? ` · ffprobe ${Math.round(health.ffprobe_ms)} ms` : "";
          lines.push(
            `<div class="ff-diag-item"><span>•</span><span>实测耗时：首次 ${Math.round(health.ffmpeg_first_ms)} ms / 热启动 ${Math.round(health.ffmpeg_warm_ms || health.ffmpeg_first_ms)} ms${fpTxt}</span></div>`
          );
        }
        (health.findings || []).forEach((f) => {
          lines.push(`<div class="ff-diag-item"><span>•</span><span>${escapeHtml(f)}</span></div>`);
        });
        (health.suggestions || []).forEach((s) => {
          lines.push(`<div class="ff-diag-item is-suggest"><span>→</span><span>${escapeHtml(s)}</span></div>`);
        });
        if (health.integrity && health.integrity.files) {
          ["ffmpeg.exe", "ffprobe.exe"].forEach((fname) => {
            const fitem = health.integrity.files[fname];
            if (fitem && fitem.sha256) {
              lines.push(
                `<div class="ff-diag-hash">${escapeHtml(fname)} SHA-256: ${escapeHtml(fitem.sha256.slice(0, 24))}… (${escapeHtml(fitem.status)})</div>`
              );
            }
          });
        }
        diagNotes.innerHTML = lines.join("");
        diagNotes.classList.toggle("hidden", lines.length === 0);
      }
    }
  }

  async function refreshFfmpegHealth({ verifyIntegrity = false } = {}) {
    const api = getApi();
    if (!api || !api.get_ffmpeg_health) return;
    try {
      const res = await api.get_ffmpeg_health(Boolean(verifyIntegrity));
      if (res && !res.error) {
        state.ffmpegHealth = res;
        renderFfmpegHealthSection();
      }
    } catch (_) {}
  }

  async function runFfmpegIntegrityVerify() {
    if (state.ffmpegHealthBusy || state.ffmpegUpdating) return;
    state.ffmpegHealthBusy = true;
    const btn = $("btn-ff-verify");
    if (btn) btn.textContent = "校验中...";
    renderFfmpegHealthSection();
    try {
      const res = await getApi().verify_ffmpeg_integrity();
      if (res && res.ok) {
        state.ffmpegHealth = {
          ...(state.ffmpegHealth || { is_bundled: Boolean(state.ffmpegInfo && state.ffmpegInfo.is_bundled) }),
          integrity: res.integrity,
          motw: res.motw,
        };
        const overall = res.integrity && res.integrity.overall;
        if (overall === "verified") {
          setFfmpegBanner(`SHA-256 完整性校验通过（耗时 ${Math.round(res.integrity.total_hash_ms || 0)} ms）。`, "ok");
        } else if (overall === "custom") {
          setFfmpegBanner("检测到 bin/ 中为自定义版本的 FFmpeg（非随附版本或应用内更新版本），仍可正常使用。", "");
        } else if (overall === "unknown") {
          setFfmpegBanner("当前环境缺少出厂校验清单（如源码运行或旧版便携包），已完成哈希计算。", "");
        } else {
          setFfmpegBanner("SHA-256 校验未通过或文件缺失，请查看下方详情或通过「检查更新」重新安装官方版本。", "warn");
        }
      } else {
        setFfmpegBanner((res && res.error) || "完整性校验失败", "err");
      }
    } catch (err) {
      setFfmpegBanner(`完整性校验异常: ${err}`, "err");
    } finally {
      state.ffmpegHealthBusy = false;
      if (btn) btn.textContent = "完整性校验";
      renderFfmpegHealthSection();
    }
  }

  async function runFfmpegStartupDiagnose() {
    if (state.ffmpegHealthBusy || state.ffmpegUpdating || state.hardwareProbing) return;
    state.ffmpegHealthBusy = true;
    const btn = $("btn-ff-diagnose");
    if (btn) btn.textContent = "诊断中...";
    renderFfmpegHealthSection();
    try {
      const res = await getApi().diagnose_ffmpeg_startup(false);
      if (res && res.error && res.ok === false && !res.benchmarked) {
        setFfmpegBanner(res.error, "warn");
      } else if (res) {
        state.ffmpegHealth = {
          ...res,
          integrity: res.integrity || (state.ffmpegHealth && state.ffmpegHealth.integrity) || null,
        };
        if (res.perf_status === "abnormal") {
          setFfmpegBanner("检测到 FFmpeg 启动耗时异常偏慢（>1500 ms），请查看下方排查建议。", "warn");
        } else if (res.perf_status === "slow") {
          setFfmpegBanner("检测到 FFmpeg 启动略慢（500–1500 ms），详情见下方诊断结果。", "");
        } else if (res.perf_status === "normal") {
          setFfmpegBanner(`启动诊断完成：FFmpeg 热启动 ${Math.round(res.ffmpeg_warm_ms || 0)} ms（正常）。`, "ok");
        } else {
          setFfmpegBanner("启动诊断未成功执行 FFmpeg，请检查 bin/ 或系统 PATH。", "err");
        }
      }
    } catch (err) {
      setFfmpegBanner(`启动诊断失败: ${err}`, "err");
    } finally {
      state.ffmpegHealthBusy = false;
      if (btn) btn.textContent = "启动诊断";
      renderFfmpegHealthSection();
    }
  }

  async function runFfmpegUnblockMotw() {
    if (state.ffmpegHealthBusy || state.ffmpegUpdating || state.queueRunning || state.hardwareProbing) return;
    state.ffmpegHealthBusy = true;
    const btn = $("btn-ff-unblock");
    if (btn) btn.textContent = "校验并解除中...";
    renderFfmpegHealthSection();
    try {
      const res = await getApi().unblock_ffmpeg_motw();
      if (res) {
        state.ffmpegHealth = {
          ...(state.ffmpegHealth || { is_bundled: true }),
          motw: res.motw_after || (state.ffmpegHealth && state.ffmpegHealth.motw),
          integrity: res.integrity || (state.ffmpegHealth && state.ffmpegHealth.integrity),
        };
        if (res.ok) {
          setFfmpegBanner(
            `已通过 SHA-256 校验并解除 ${res.removed_count || 0} 个文件的 Windows 下载标记。可点击「启动诊断」对比实际耗时变化。`,
            "ok"
          );
          showToast("已解除 FFmpeg/FFprobe 下载标记", "success");
        } else {
          const msg = (res.errors && res.errors.join("\n")) || res.error || "未能解除下载标记，已保留原有安全状态。";
          setFfmpegBanner(msg, "warn");
        }
      }
    } catch (err) {
      setFfmpegBanner(`解除标记失败: ${err}`, "err");
    } finally {
      state.ffmpegHealthBusy = false;
      if (btn) btn.textContent = "校验并解除标记";
      renderFfmpegHealthSection();
    }
  }

  async function runFfmpegUpdateCheck() {
    const btn = $("btn-ff-check");
    if (!btn || btn.disabled || state.ffmpegUpdating) return;
    btn.disabled = true;
    btn.textContent = "检查中...";
    setFfmpegBanner("正在连接 gyan.dev 查询最新正式版...", "");
    try {
      const res = await getApi().check_ffmpeg_update();
      state.ffmpegInfo = res;
      if (res.ok) {
        state.ffmpegLatest = res.latest_version || "";
        state.ffmpegHasUpdate = Boolean(res.has_update);
        if (res.has_update) {
          setFfmpegBanner(
            `发现新版本 FFmpeg ${res.latest_version}（当前 ${res.version}）。更新前将自动校验 SHA-256 并备份旧版。`,
            "ok"
          );
        } else {
          setFfmpegBanner(`当前 FFmpeg ${res.version} 已是最新正式版，无需更新。`, "ok");
        }
      } else {
        state.ffmpegHasUpdate = false;
        setFfmpegBanner(res.error || "检查更新失败", "err");
      }
    } catch (err) {
      setFfmpegBanner(`检查更新失败: ${err}`, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "检查更新";
      renderFfmpegBadge();
      renderFfmpegModal();
    }
  }

  function openFfmpegModal({ autoCheck = false } = {}) {
    closeAllPopovers();
    renderFfmpegModal();
    if (state.queueRunning && !state.ffmpegUpdating) {
      setFfmpegBanner("压制队列正在运行中，请待压制完成或中止后再执行更新或回滚。", "warn");
    }
    $("ffmpeg-modal").classList.remove("hidden");
    refreshFfmpegHealth({ verifyIntegrity: false });
    if (autoCheck && !state.ffmpegUpdating) {
      runFfmpegUpdateCheck();
    }
  }

  function closeFfmpegModal() {
    if (state.ffmpegUpdating) return;
    $("ffmpeg-modal").classList.add("hidden");
  }

  // ==================== 应用版本气泡与自动更新弹窗 ====================
  function renderAppVersionBadge() {
    const info = state.appInfo;
    const tag = (info && info.current_tag) || "v1.12";
    const ready = info && info.ready_update;

    const titleVer = $("app-title-version");
    if (titleVer) titleVer.textContent = tag;
    document.title = `Video Compressor ${tag} — 硬件加速视频精准压制`;

    const infoVer = $("info-app-ver");
    if (infoVer) infoVer.textContent = tag;

    const infoTag = $("info-app-tag");
    if (infoTag) {
      if (ready && ready.target_tag) {
        infoTag.textContent = `待重启 ${ready.target_tag}`;
        infoTag.className = "pop-tag ready";
      } else {
        infoTag.textContent = info && info.is_frozen ? "便携版" : "源码模式";
        infoTag.className = "pop-tag";
      }
    }

    const infoDot = $("info-update-dot");
    if (infoDot) {
      infoDot.classList.toggle("hidden", !Boolean(ready && ready.target_tag));
    }

    const checkBtn = $("btn-info-check-app");
    if (checkBtn) {
      checkBtn.textContent = ready && ready.target_tag ? "待重启更新" : "更新检测";
      checkBtn.classList.toggle("ok", Boolean(ready && ready.target_tag));
    }
  }

  function setAppUpdateBanner(text, level = "") {
    const el = $("app-status-banner");
    if (!el) return;
    if (!text) {
      el.className = "modal-status-banner hidden";
      el.textContent = "";
      return;
    }
    el.textContent = text;
    el.className = `modal-status-banner${level ? ` is-${level}` : ""}`;
  }

  function renderAppUpdateModal() {
    const info = state.appInfo || {};
    const check = state.appUpdateCheck;
    const ready = info.ready_update || null;
    const isFrozen = Boolean(info.is_frozen);
    const updating = state.appUpdating;
    const applying = state.appApplying;
    const lockedByQueue = state.queueRunning || state.ffmpegUpdating;

    const curVerEl = $("app-cur-version");
    if (curVerEl) curVerEl.textContent = info.current_tag || "v1.12";

    const modePill = $("app-mode-pill");
    if (modePill) {
      modePill.textContent = isFrozen ? "绿色便携版" : "源码模式";
      modePill.className = `mini-pill ${isFrozen ? "mini-pill-hw" : "mini-pill-sw"}`;
    }

    const latestEl = $("app-latest-version");
    if (latestEl) {
      if (ready && ready.target_tag) {
        latestEl.textContent = `${ready.target_tag}（已下载就绪）`;
      } else if (check && check.ok && check.latest_tag) {
        latestEl.textContent = check.has_update
          ? `${check.latest_tag}（有新版本）`
          : `${check.latest_tag}（已是最新）`;
      } else {
        latestEl.textContent = "未检查（纯手动触发）";
      }
    }

    const assetRow = $("app-asset-row");
    const assetInfo = $("app-asset-info");
    const pkgPill = $("app-pkg-pill");
    if (assetRow && assetInfo && pkgPill) {
      if (check && check.ok && check.has_update && check.asset_name) {
        assetRow.classList.remove("hidden");
        const sizeTxt = check.asset_size_mb ? ` · ${check.asset_size_mb.toFixed(1)} MB` : "";
        assetInfo.textContent = `${check.asset_name}${sizeTxt}`;
        assetInfo.title = check.asset_name;
        pkgPill.classList.remove("hidden");
        pkgPill.textContent = check.is_lightweight ? "轻量更新包" : "完整便携包";
        pkgPill.className = `mini-pill ${check.is_lightweight ? "mini-pill-hw" : "mini-pill-sw"}`;
      } else if (ready) {
        assetRow.classList.remove("hidden");
        assetInfo.textContent = `${ready.target_tag} 已校验并解压至本地暂存目录`;
        assetInfo.title = ready.payload_root || "";
        pkgPill.classList.remove("hidden");
        pkgPill.textContent = ready.is_lightweight ? "轻量更新包" : "完整便携包";
        pkgPill.className = `mini-pill ${ready.is_lightweight ? "mini-pill-hw" : "mini-pill-sw"}`;
      } else {
        assetRow.classList.add("hidden");
      }
    }

    const notesWrap = $("app-release-notes-wrap");
    const notesBox = $("app-release-notes");
    const notesText = (check && check.release_notes) || (ready && ready.release_notes) || "";
    if (notesWrap && notesBox) {
      const showNotes = Boolean(notesText && ((check && check.has_update) || ready));
      notesWrap.classList.toggle("hidden", !showNotes);
      if (showNotes) notesBox.textContent = notesText;
    }

    const hasNewCheck = Boolean(check && check.ok && check.has_update);
    const hasReadyForLatest = Boolean(
      ready && (!hasNewCheck || ready.target_version === check.latest_version)
    );

    const checkBtn = $("btn-app-check");
    const dlBtn = $("btn-app-download");
    const cancelBtn = $("btn-app-cancel");
    const laterBtn = $("btn-app-later");
    const restartBtn = $("btn-app-restart");
    const closeBtn = $("btn-close-app-update-modal");

    if (checkBtn) {
      checkBtn.classList.toggle("hidden", updating || applying);
      checkBtn.disabled = updating || applying;
    }
    if (dlBtn) {
      const showDl = !updating && !applying && hasNewCheck && !hasReadyForLatest && isFrozen && Boolean(check.asset_url);
      dlBtn.classList.toggle("hidden", !showDl);
      dlBtn.disabled = updating || applying;
    }
    if (cancelBtn) {
      const canCancel = updating && (state.appUpdateStage === "checking" || state.appUpdateStage === "downloading");
      cancelBtn.classList.toggle("hidden", !updating);
      cancelBtn.disabled = !canCancel;
    }
    if (laterBtn) {
      laterBtn.classList.toggle("hidden", !hasReadyForLatest || updating || applying);
    }
    if (restartBtn) {
      restartBtn.classList.toggle("hidden", !hasReadyForLatest || !isFrozen || updating);
      restartBtn.disabled = applying || lockedByQueue;
      restartBtn.textContent = applying ? "正在重启..." : "立即重启并更新";
    }
    if (closeBtn) {
      closeBtn.disabled = updating || applying;
    }

    const progressBox = $("app-progress-box");
    if (progressBox) {
      progressBox.classList.toggle("hidden", !updating && !hasReadyForLatest);
      if (hasReadyForLatest && !updating) {
        $("app-progress-fill").style.width = "100%";
        $("app-progress-msg").textContent = `${ready.target_tag} 已准备就绪，等待手动确认重启`;
        $("app-progress-pct").textContent = "100%";
      }
    }
  }

  async function runAppUpdateCheck() {
    const btn = $("btn-app-check");
    if (!btn || btn.disabled || state.appUpdating || state.appApplying) return;
    btn.disabled = true;
    btn.textContent = "检查中...";
    setAppUpdateBanner("正在连接 GitHub Releases 查询最新版本...", "");
    try {
      const res = await getApi().check_app_update(true);
      state.appUpdateCheck = res;
      state.appInfo = {
        ...(state.appInfo || {}),
        current_version: res.current_version || (state.appInfo && state.appInfo.current_version),
        current_tag: res.current_tag || (state.appInfo && state.appInfo.current_tag),
        is_frozen: res.is_frozen,
        releases_url: res.releases_url,
        ready_update: res.ready_update || null,
      };
      if (res.ok) {
        if (res.has_update) {
          if (!res.is_frozen) {
            setAppUpdateBanner(
              `发现新版本 ${res.latest_tag}（当前 ${res.current_tag}）。当前为源码运行模式，不支持原地覆盖，请点击「浏览器下载页」查看。`,
              "warn"
            );
          } else if (res.ready_update && res.ready_update.target_version === res.latest_version) {
            setAppUpdateBanner(
              `${res.latest_tag} 已下载并校验完成，点击「立即重启并更新」即可完成安装。`,
              "ok"
            );
          } else if (!res.asset_url) {
            setAppUpdateBanner(
              `发现新版本 ${res.latest_tag}，但该 Release 未附带可下载的 .zip 包，请点击「浏览器下载页」手动查看。`,
              "warn"
            );
          } else {
            const pkgDesc = res.is_lightweight
              ? "轻量更新包（保留本地 FFmpeg）"
              : "完整便携包（保留 config.json 与 FFmpeg）";
            setAppUpdateBanner(
              `发现新版本 ${res.latest_tag}（当前 ${res.current_tag}），将下载${pkgDesc}并校验 SHA-256，完成后需你手动确认重启。`,
              "ok"
            );
          }
        } else {
          setAppUpdateBanner(`当前 ${res.current_tag} 已是最新版本，无需更新。`, "ok");
        }
      } else {
        setAppUpdateBanner(res.error || "检查更新失败", "err");
      }
    } catch (err) {
      setAppUpdateBanner(`检查更新失败：${err}`, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "检查更新";
      renderAppVersionBadge();
      renderAppUpdateModal();
    }
  }

  function openAppUpdateModal({ autoCheck = false } = {}) {
    closeAllPopovers();
    renderAppUpdateModal();
    const info = state.appInfo || {};
    const ready = info.ready_update;
    if (state.appLastNoticeError) {
      setAppUpdateBanner(state.appLastNoticeError, "err");
      state.appLastNoticeError = "";
    } else if (!state.appUpdating && ready) {
      if (state.queueRunning) {
        setAppUpdateBanner(
          `${ready.target_tag} 已下载并校验完成。当前有视频正在压制，请等待完成或取消后再点击「立即重启并更新」。`,
          "warn"
        );
      } else {
        setAppUpdateBanner(
          `${ready.target_tag} 已下载并校验完成，点击「立即重启并更新」将关闭当前窗口、保留 config.json 与 FFmpeg 后自动启动新版本。`,
          "ok"
        );
      }
    }
    $("app-update-modal").classList.remove("hidden");
    if (autoCheck && !state.appUpdating && !state.appApplying && !ready) {
      runAppUpdateCheck();
    }
  }

  function closeAppUpdateModal() {
    if (state.appUpdating || state.appApplying) return;
    $("app-update-modal").classList.add("hidden");
  }

  function openDeleteConfirmModal(task) {
    if (!task || !task.output_path) return;
    state.pendingDeleteTaskId = task.id;
    const outName = task.output_path.split(/[\\/]/).pop() || task.output_path;
    $("confirm-delete-msg").textContent =
      `确定将膨胀输出文件「${outName}」（${formatSize(task.output_size_mb)}）移入 Windows 回收站吗？原视频文件不会受影响。`;
    const pathEl = $("confirm-delete-path");
    pathEl.textContent = task.output_path;
    pathEl.title = task.output_path;
    $("confirm-delete-modal").classList.remove("hidden");
  }

  function closeDeleteConfirmModal() {
    state.pendingDeleteTaskId = null;
    $("confirm-delete-modal").classList.add("hidden");
  }

  // ==================== 硬件加速 / 码控 / AVX-512 / 亲和性控件 ====================
  function renderQualityBadge(q) {
    const badge = $("quality-value-label");
    if (!badge) return;
    badge.textContent = qualityDesc(q);
    badge.classList.toggle("is-warn", q <= 17);
  }

  function renderEncodingPreset(key) {
    const safeKey = ENCODING_PRESET_LABELS[key] ? key : "balanced";
    const label = ENCODING_PRESET_LABELS[safeKey];
    const badge = $("encoding-preset-badge");
    if (badge) {
      badge.textContent = label;
      badge.classList.toggle("is-warn", safeKey === "ultrafast" || safeKey === "slower");
    }
    const hint = $("encoding-preset-hint");
    if (hint) {
      hint.textContent = ENCODING_PRESET_HINTS[safeKey];
    }
    const range = $("encoding-preset-range");
    if (range) {
      range.setAttribute("aria-valuetext", label);
      updateSliderFill(range);
    }
  }

  function updateRateControlControl() {
    const sel = $("rate-control-select");
    const row = $("rate-control-row");
    if (!sel || !row) return;

    const activeOpts = getActiveOptions();
    const vendor = getEncoderVendor(activeOpts.encoder);
    const isCpu = vendor === "cpu";
    const isTarget = (activeOpts.mode || "target_size") === "target_size";

    if (isCpu && isTarget) {
      sel.disabled = false;
      sel.innerHTML = RATE_CONTROL_OPTIONS.map(
        (o) => `<option value="${o.value}">${o.label}</option>`
      ).join("");
      const key = RATE_CONTROL_HINTS[activeOpts.rate_control] ? activeOpts.rate_control : "abr_1pass";
      sel.value = key;
      sel.title = RATE_CONTROL_HINTS[key];
    } else if (!isTarget) {
      sel.disabled = true;
      sel.innerHTML = `<option value="cqp">CQP / ICQ 恒定画质</option>`;
      sel.title = "画质优先模式下由画质值 (Q / CRF) 自动控制码率";
    } else {
      sel.disabled = true;
      sel.innerHTML = `<option value="hw">硬件自动码控 (${vendor.toUpperCase()})</option>`;
      sel.title = "码率控制模式仅在使用 CPU 软编时可手动切换";
    }
  }

  function updateAvx512Control() {
    const wrap = $("avx512-toggle-wrap");
    const cb = $("avx512-checkbox");
    const desc = $("avx512-desc");
    if (!wrap || !cb || !desc) return;

    const activeOpts = getActiveOptions();
    const isCpuEncoder = getEncoderVendor(activeOpts.encoder) === "cpu";
    if (!isCpuEncoder) {
      wrap.classList.add("hidden");
      return;
    }
    wrap.classList.remove("hidden");

    const supported = Boolean(state.hardware && state.hardware.cpu_avx512);
    cb.disabled = !supported;
    cb.checked = supported && Boolean(activeOpts.enable_avx512);
    wrap.classList.toggle("disabled", !supported);
    desc.textContent = supported
      ? "CPU 支持 AVX-512，命令将显式加入 -cpuflags +avx512 与编码器 asm=avx512"
      : "当前 CPU 不支持 AVX-512（或 FFmpeg 实测未通过），无法启用";
  }

  function updateAffinityControl() {
    const wrap = $("affinity-wrap");
    const toggleWrap = $("affinity-toggle-wrap");
    const enableCb = $("affinity-enable-checkbox");
    const details = $("affinity-details");
    const grid = $("affinity-grid");
    const desc = $("affinity-desc");
    const summary = $("affinity-summary");
    if (!wrap || !enableCb || !details || !grid || !desc || !summary) return;

    const activeOpts = getActiveOptions();
    if (getEncoderVendor(activeOpts.encoder) !== "cpu") {
      wrap.classList.add("hidden");
      state.affinityManualOpen = false;
      return;
    }
    wrap.classList.remove("hidden");

    const hw = state.hardware || {};
    const coreTypes = hw.cpu_core_types || {};
    const typeMap = coreTypes.cpu_types || {};
    const hybrid = Boolean(coreTypes.hybrid);
    const cpus = Array.isArray(hw.logical_cpus) ? hw.logical_cpus : [];
    const supported = hw.affinity_supported !== false && cpus.length > 0;
    const selected = new Set(Array.isArray(activeOpts.cpu_affinity) ? activeOpts.cpu_affinity : []);
    const validSelected = cpus.filter((c) => selected.has(c));

    const expanded = supported && (validSelected.length > 0 || state.affinityManualOpen);
    enableCb.checked = expanded;
    enableCb.disabled = !supported;
    details.classList.toggle("hidden", !expanded);
    wrap.classList.toggle("expanded", expanded);
    wrap.classList.toggle("disabled", !supported);
    if (toggleWrap) toggleWrap.classList.toggle("disabled", !supported);

    const selectedTypes = new Set(validSelected.map((c) => typeMap[String(c)]).filter(Boolean));
    if (validSelected.length === 0) {
      summary.textContent = expanded
        ? supported
          ? "已展开 · 请勾选逻辑 CPU；未勾选仍为自动调度"
          : hw.affinity_note || "当前平台不支持设置 CPU 亲和性"
        : "未限制 · 自动调度";
    } else if (validSelected.length === cpus.length) {
      summary.textContent = `已全选 ${cpus.length} 核 · 等同自动调度`;
    } else if (selectedTypes.size === 1 && (selectedTypes.has("P") || selectedTypes.has("E"))) {
      const label = selectedTypes.has("P") ? "P 核" : "E 核";
      summary.textContent = `已绑定 ${validSelected.length} 个${label}：${formatCpuList(validSelected)}`;
    } else {
      summary.textContent = `已绑定 ${validSelected.length}/${cpus.length}：${formatCpuList(validSelected)}`;
    }

    if (!expanded) return;

    grid.innerHTML = "";
    cpus.forEach((cpu) => {
      const isChecked = selected.has(cpu);
      const coreType = typeMap[String(cpu)] || "";
      const chip = document.createElement("label");
      chip.className = `affinity-cpu-chip${isChecked ? " active" : ""}${coreType ? ` chip-${coreType.toLowerCase()}` : ""}`;
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = String(cpu);
      cb.checked = isChecked;
      cb.disabled = !supported;
      chip.appendChild(cb);
      chip.appendChild(document.createTextNode(`CPU ${cpu}`));
      if (coreType === "P" || coreType === "E") {
        const tag = document.createElement("span");
        tag.className = `affinity-cpu-tag tag-${coreType.toLowerCase()}`;
        tag.textContent = coreType;
        chip.appendChild(tag);
      }
      grid.appendChild(chip);
    });

    desc.textContent = supported
      ? hybrid
        ? `${coreTypes.note || "已识别 P/E 核"}；可用一键按钮选中 P 核或 E 核`
        : hw.affinity_note
        ? `${hw.affinity_note}；勾选后仅允许 FFmpeg 在所选逻辑 CPU 上运行`
        : "勾选后仅允许 FFmpeg 在所选逻辑 CPU 上运行；未勾选为自动调度"
      : hw.affinity_note || "当前平台不支持设置 CPU 亲和性";

    const pBtn = $("btn-affinity-p");
    const eBtn = $("btn-affinity-e");
    const pCpus = Array.isArray(coreTypes.p_cpus) ? coreTypes.p_cpus : [];
    const eCpus = Array.isArray(coreTypes.e_cpus) ? coreTypes.e_cpus : [];
    if (pBtn) {
      pBtn.classList.toggle("hidden", !(hybrid && supported && pCpus.length > 0));
      pBtn.disabled = !supported;
      pBtn.textContent = `一键选 P 核 (${pCpus.length})`;
    }
    if (eBtn) {
      eBtn.classList.toggle("hidden", !(hybrid && supported && eCpus.length > 0));
      eBtn.disabled = !supported;
      eBtn.textContent = `一键选 E 核 (${eCpus.length})`;
    }
    if ($("btn-affinity-all")) $("btn-affinity-all").disabled = !supported;
    if ($("btn-affinity-clear")) $("btn-affinity-clear").disabled = !supported;
  }

  function updateHwScaleControl() {
    updateAvx512Control();
    updateAffinityControl();
    updateRateControlControl();
    const cb = $("hw-scale-checkbox");
    const wrap = $("hw-scale-toggle-wrap");
    const titleEl = $("hw-scale-title");
    const desc = $("hw-scale-desc");
    if (!cb || !wrap || !desc) return;

    const activeOpts = getActiveOptions();
    const vendor = getEncoderVendor(activeOpts.encoder);
    const hwScaleMap = (state.hardware && state.hardware.hw_scale) || {};

    if (vendor === "cpu") {
      cb.disabled = true;
      cb.checked = false;
      wrap.classList.add("disabled");
      if (titleEl) titleEl.textContent = "全硬件零拷贝加速（CPU 软编模式）";
      desc.textContent = "当前为 CPU 软编，将使用软件解码与 Lanczos 缩放";
      return;
    }

    if (titleEl) titleEl.textContent = `全硬件零拷贝加速 (${vendorFriendlyName(vendor)})`;
    const cap = hwScaleMap[vendor];
    if (cap && cap.available) {
      cb.disabled = false;
      cb.checked = activeOpts.enable_hw_scale !== false;
      wrap.classList.remove("disabled");
      desc.textContent = `支持 ${cap.hwaccel} 硬件解码直通与 ${cap.filter} 零拷贝缩放，异常片源自动回退软解`;
    } else {
      cb.disabled = true;
      cb.checked = false;
      wrap.classList.add("disabled");
      const reason = (cap && cap.error) || "当前显卡驱动或 FFmpeg 未支持该硬件管线";
      desc.textContent = `不可用：${reason}（将自动走软件解码/缩放）`;
    }
  }

  // ==================== 队列渲染 ====================
  function renderQueue() {
    const listEl = $("queue-list");
    const emptyEl = $("queue-empty");
    const dropHintEl = $("drop-hint");
    const countEl = $("queue-count");

    countEl.textContent = String(state.tasks.length);
    $("btn-start-queue").classList.toggle("hidden", state.queueRunning);
    $("btn-abort-all").classList.toggle("hidden", !state.queueRunning);

    const concSel = $("concurrency-select");
    if (concSel) {
      concSel.value = state.options.concurrency_mode || "auto";
      concSel.disabled = state.queueRunning;
    }

    updateStartQueueButtonState();
    updateRedetectButtonState();

    if (state.tasks.length === 0) {
      emptyEl.classList.remove("hidden");
      listEl.classList.add("hidden");
      if (dropHintEl) dropHintEl.classList.add("hidden");
      listEl.innerHTML = "";
      state.selectedTaskId = null;
      return;
    }

    emptyEl.classList.add("hidden");
    listEl.classList.remove("hidden");
    if (dropHintEl) dropHintEl.classList.remove("hidden");

    if (!state.selectedTaskId || !state.tasks.some((t) => t.id === state.selectedTaskId)) {
      state.selectedTaskId = state.tasks[0].id;
    }

    listEl.innerHTML = state.tasks
      .map((t) => {
        const m = t.media;
        const selectedClass = t.id === state.selectedTaskId ? "selected" : "";
        const audioTxt =
          m.audio_streams && m.audio_streams.length > 0
            ? `${m.audio_streams[0].codec.toUpperCase()} ${Math.round(m.audio_streams[0].bitrate_kbps || 0)}k`
            : "无音轨";

        const showProgress = t.status === "running" || t.status === "done";
        const pct = Math.max(0, Math.min(100, t.percent || 0));
        const isInflated = t.status === "done" && Boolean(t.size_inflated);
        const fillClass =
          t.status === "done"
            ? isInflated
              ? "warn"
              : "done"
            : t.status === "error"
            ? "error"
            : "";
        const etaStr = t.eta_sec != null ? formatDuration(t.eta_sec) : "--";
        const curSizeMb = t.current_size_mb || t.output_size_mb;
        const isRunningOverSize =
          t.status === "running" && m.file_size_mb > 0 && curSizeMb > m.file_size_mb;

        let resultBlock = "";
        if (t.status === "done") {
          let deltaTag = "";
          if (isInflated) {
            deltaTag =
              t.size_change_pct != null && t.size_change_pct > 0
                ? `（比原文件大 +${t.size_change_pct.toFixed(1)}%）`
                : "（未小于原文件）";
          } else if (t.size_change_pct != null && t.size_change_pct < 0) {
            deltaTag = `（节省 ${Math.abs(t.size_change_pct).toFixed(1)}%）`;
          }
          resultBlock = `
            <div class="task-result-row tabular">
              <span class="result-size ${isInflated ? "result-size-warn" : ""}">压制后 ${formatSize(t.output_size_mb)}${deltaTag}</span>
              <span class="result-sub">耗时 ${t.elapsed_sec.toFixed(1)}s · 均速 ${t.avg_speed.toFixed(2)}x</span>
            </div>`;
        } else if (t.status === "error" && t.error_message) {
          resultBlock = `
            <div class="task-result-row">
              <span class="result-err">${escapeHtml(t.error_message.split("\n").slice(-2).join(" | "))}</span>
            </div>`;
        }

        const actionButtons = [];
        if (t.status === "running") {
          actionButtons.push(`
            <button type="button" class="qi-action-btn danger" data-action="cancel" data-id="${t.id}" title="取消当前任务">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
            </button>`);
        }
        if (t.status === "done" && t.output_path && !t.output_deleted) {
          actionButtons.push(`
            <button type="button" class="qi-action-btn" data-action="reveal" data-path="${escapeHtml(t.output_path)}" title="打开输出位置">
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/></svg>
            </button>`);
        }
        if (isInflated && t.output_path && !t.output_deleted) {
          actionButtons.push(`
            <button type="button" class="qi-action-btn warn" data-action="delete_output" data-id="${t.id}" title="将膨胀输出文件移入回收站">
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>
            </button>`);
        }
        if (t.status === "error" || t.status === "cancelled" || t.status === "done") {
          actionButtons.push(`
            <button type="button" class="qi-action-btn" data-action="retry" data-id="${t.id}" title="重新加入排队">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>
            </button>`);
        }
        if (t.status !== "running") {
          actionButtons.push(`
            <button type="button" class="qi-action-btn danger" data-action="remove" data-id="${t.id}" title="移出队列">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M18 6 6 18M6 6l12 12"/></svg>
            </button>`);
        }

        const scalePill =
          t.scale_mode === "hardware"
            ? `<span class="mini-pill mini-pill-hw">硬件缩放</span>`
            : t.scale_mode === "hw_decode"
            ? `<span class="mini-pill mini-pill-hw">硬件直通</span>`
            : t.scale_mode === "software"
            ? `<span class="mini-pill ${t.fallback_notice ? "mini-pill-warn" : "mini-pill-sw"}">${t.fallback_notice ? "回退软缩" : "软件缩放"}</span>`
            : t.fallback_notice
            ? `<span class="mini-pill mini-pill-warn">回退软解</span>`
            : "";

        const inflateBadge = isInflated
          ? `<span class="mini-pill mini-pill-warn">${t.output_deleted ? "已清理" : "体积增大"}</span>`
          : "";

        const extraBadges = scalePill || inflateBadge ? `<div class="qi-badges-row">${scalePill}${inflateBadge}</div>` : "";

        const customSummary = t.custom_options
          ? `<div class="task-custom-summary" data-custom-summary-id="${t.id}">${escapeHtml(formatCustomSummary(t.custom_options))}</div>`
          : "";

        const fallbackBanner = t.fallback_notice
          ? `<div class="task-fallback-note">${escapeHtml(t.fallback_notice)}</div>`
          : "";

        const inflateBanner = isInflated
          ? t.output_deleted
            ? `<div class="task-deleted-note">已将膨胀输出文件移出，原视频未受影响</div>`
            : `<div class="task-inflate-note">输出文件大于原视频，建议保留原文件，或改用「目标体积」模式 / 调高 Q 值后重试。</div>`
          : "";

        const statusCls = t.status === "pending" ? "status-badge" : `status-badge ${t.status} tabular`;
        const durStr = formatDuration(m.duration_sec);

        return `
          <div class="queue-item task-card ${selectedClass}" data-task-id="${t.id}">
            <div class="qi-main">
              <div class="qi-thumb">
                ${renderVideoThumbSvg(m)}
                <span class="qi-duration tabular">
                  <svg width="8" height="8" viewBox="0 0 24 24" fill="currentColor"><polygon points="6 4 20 12 6 20 6 4"/></svg>
                  ${durStr}
                </span>
              </div>
              <div class="qi-body">
                <div class="qi-top">
                  <div class="qi-title-wrap">
                    <span class="qi-name" title="${escapeHtml(m.filename)}">${escapeHtml(m.filename)}</span>
                    ${t.custom_options ? '<span class="custom-dot">独立参数</span>' : ""}
                  </div>
                  <div class="qi-right-controls">
                    <span class="${statusCls}" data-status-badge-id="${t.id}">${statusLabel(t)}</span>
                    ${actionButtons.join("")}
                  </div>
                </div>
                <div class="qi-meta-row tabular">
                  <span class="meta-chip">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
                    ${formatSize(m.file_size_mb)}
                  </span>
                  <span class="meta-chip">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>
                    ${m.display_width || m.width}×${m.display_height || m.height}
                  </span>
                  <span class="meta-chip">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/></svg>
                    ${m.fps ? Math.round(m.fps) : "--"}fps
                  </span>
                </div>
                <div class="qi-meta-row tabular">
                  <span class="meta-chip">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/></svg>
                    ${escapeHtml((m.video_codec || "--").toUpperCase())}
                  </span>
                  <span class="meta-chip">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>
                    ${escapeHtml(audioTxt)}
                  </span>
                </div>
                ${extraBadges}
              </div>
            </div>
            ${customSummary}
            ${fallbackBanner}
            ${
              showProgress
                ? `
              <div class="qi-progress-wrap tabular" data-progress-id="${t.id}">
                <div class="qi-progress-info">
                  <span class="js-pct">${pct.toFixed(1)}% · 倍速 ${(t.speed || 0).toFixed(2)}x</span>
                  <span class="js-eta ${isRunningOverSize ? "is-over-size" : ""}">ETA ${etaStr} · 已生成 ${formatSize(curSizeMb)}${isRunningOverSize ? "（已超原体积）" : ""}</span>
                </div>
                <div class="qi-progress-track">
                  <div class="qi-progress-fill ${fillClass}" style="width:${pct.toFixed(1)}%"></div>
                </div>
              </div>`
                : ""
            }
            ${resultBlock}
            ${inflateBanner}
          </div>`;
      })
      .join("");
  }

  // 局部更新运行中任务的进度条与状态百分比，避免频繁重建 DOM
  function patchTaskProgress(p) {
    const task = state.tasks.find((t) => t.id === p.task_id);
    if (task) {
      task.percent = p.percent;
      task.speed = p.speed;
      task.eta_sec = p.eta_sec;
      task.current_size_mb = p.current_size_mb;
    }
    const badgeEl = document.querySelector(`[data-status-badge-id="${p.task_id}"]`);
    if (badgeEl) {
      badgeEl.textContent = `压缩中 ${Math.round(p.percent || 0)}%`;
    }
    const wrap = document.querySelector(`[data-progress-id="${p.task_id}"]`);
    if (!wrap) return;
    const fill = wrap.querySelector(".qi-progress-fill");
    const pctEl = wrap.querySelector(".js-pct");
    const etaEl = wrap.querySelector(".js-eta");
    if (fill) fill.style.width = `${Math.max(0, Math.min(100, p.percent || 0)).toFixed(1)}%`;
    if (pctEl) pctEl.textContent = `${(p.percent || 0).toFixed(1)}% · 倍速 ${(p.speed || 0).toFixed(2)}x`;
    if (etaEl) {
      const etaStr = p.eta_sec != null ? formatDuration(p.eta_sec) : "--";
      const overSize = Boolean(
        task &&
          task.media &&
          task.media.file_size_mb > 0 &&
          p.current_size_mb > task.media.file_size_mb
      );
      etaEl.classList.toggle("is-over-size", overSize);
      etaEl.textContent = `ETA ${etaStr} · 已生成 ${formatSize(p.current_size_mb)}${overSize ? "（已超原体积）" : ""}`;
    }
  }

  // ==================== 表单同步与实时预览 ====================
  function updatePresetChipHighlight(opts) {
    const val = parseFloat(opts.target_value) || 0;
    const targetMb = (opts.target_unit || "GB") === "GB" ? val * 1024 : val;
    document.querySelectorAll(".preset-chip").forEach((btn) => {
      const mb = parseFloat(btn.dataset.mb || "0");
      btn.classList.toggle("active", Math.abs(mb - targetMb) < 1);
    });
  }

  function syncFormFromOptions() {
    const o = getActiveOptions();
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === o.mode);
    });
    $("panel-target-size").classList.toggle("hidden", o.mode !== "target_size");
    $("panel-quality").classList.toggle("hidden", o.mode !== "quality");

    if (document.activeElement !== $("target-value-input")) {
      $("target-value-input").value = o.target_value;
    }
    document.querySelectorAll(".unit-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.unit === o.target_unit);
    });
    updatePresetChipHighlight(o);

    const qRange = $("quality-range");
    qRange.value = o.quality;
    renderQualityBadge(Number(o.quality));
    updateSliderFill(qRange);

    const presetKey = ENCODING_PRESET_LABELS[o.encoding_preset] ? o.encoding_preset : "balanced";
    const presetIdx = Math.max(0, ENCODING_PRESET_KEYS.indexOf(presetKey));
    $("encoding-preset-range").value = String(presetIdx);
    renderEncodingPreset(presetKey);

    $("resolution-select").value = o.resolution || "original";
    $("fps-select").value = o.max_fps ? String(o.max_fps) : "original";
    $("audio-select").value = o.audio_mode || "smart";
    $("container-select").value = o.output_ext === ".mkv" ? ".mkv" : ".mp4";

    renderOutputDirDisplay();
    const concSel = $("concurrency-select");
    if (concSel) concSel.value = state.options.concurrency_mode || "auto";

    state.affinityManualOpen = false;
    updateHwScaleControl();
    renderScopeBar();
  }

  function schedulePreview() {
    clearTimeout(state.previewTimer);
    state.previewTimer = setTimeout(refreshPreview, 90);
  }

  async function refreshPreview() {
    const api = getApi();
    if (!api) return;
    try {
      const plan = await api.preview_plan(state.selectedTaskId, getActiveOptions());
      renderPlanPreview(plan);
    } catch (err) {
      console.error("preview_plan error:", err);
    }
  }

  function setStatusBanner(level, text) {
    const banner = $("status-banner");
    const icon = $("status-banner-icon");
    const hint = $("calc-hint");
    if (!banner || !icon || !hint) return;
    banner.className = `alert-banner ${level} tabular`;
    hint.textContent = text;
    if (level === "ok") {
      icon.innerHTML =
        '<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/>';
    } else if (level === "warn" || level === "err") {
      icon.innerHTML =
        '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>';
    } else {
      icon.innerHTML =
        '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>';
    }
  }

  function renderPlanPreview(plan) {
    $("preview-target-tag").textContent = plan.is_sample
      ? "预览基准：1小时 10GB 样本"
      : `预览视频: ${plan.task_filename}`;

    const src = plan.source || {};
    const proj = plan.projected || {};
    const activeOpts = getActiveOptions();

    $("cmp-duration").textContent = formatDuration(src.duration_sec || plan.duration_sec);
    if (proj.output_ext) {
      $("container-select").value = proj.output_ext;
    }

    // 1. 体积
    const srcSizeMb = src.file_size_mb ?? plan.source_size_mb ?? 0;
    $("cmp-src-size").textContent = formatSize(srcSizeMb);
    const outSizeEl = $("cmp-out-size");
    const deltaEl = $("cmp-size-delta");
    if (plan.mode === "target_size") {
      if (proj.target_size_mb != null && proj.target_size_mb > 0) {
        outSizeEl.textContent = formatSize(proj.target_size_mb);
        outSizeEl.className = "";
        if (proj.size_change_pct != null) {
          const pct = Math.round(proj.size_change_pct);
          deltaEl.textContent = pct < 0 ? `${pct}%` : `+${pct}%`;
          deltaEl.className = `delta-badge ${pct < 0 ? "good" : "warn"}`;
        } else {
          deltaEl.className = "delta-badge hidden";
        }
      } else {
        outSizeEl.textContent = "无效体积";
        outSizeEl.className = "is-err";
        deltaEl.className = "delta-badge hidden";
      }
    } else {
      outSizeEl.textContent = `动态体积 (Q${proj.quality ?? activeOpts.quality})`;
      outSizeEl.className = "";
      deltaEl.textContent = "自适应";
      deltaEl.className = "delta-badge mint";
    }

    // 2. 编码与管线标签
    $("cmp-src-codec").textContent = src.video_codec || "--";
    $("cmp-out-codec").textContent = proj.video_codec || "--";
    $("cmp-out-codec").title = proj.encoder || plan.encoder || "";

    const pipePill = $("cmp-out-pipeline");
    if (plan.scale_mode === "hardware") {
      pipePill.textContent = "硬件缩放";
      pipePill.className = "mini-pill mini-pill-hw";
    } else if (plan.scale_mode === "hw_decode") {
      pipePill.textContent = "硬件直通";
      pipePill.className = "mini-pill mini-pill-hw";
    } else if (plan.scale_mode === "software") {
      pipePill.textContent = "软件缩放";
      pipePill.className = "mini-pill mini-pill-sw";
    } else if (plan.vendor === "cpu") {
      pipePill.textContent = "软件编码";
      pipePill.className = "mini-pill mini-pill-sw";
    } else {
      pipePill.textContent = "硬件编码";
      pipePill.className = "mini-pill mini-pill-hw";
    }

    const bfPill = $("cmp-out-bframe");
    if (bfPill) {
      bfPill.textContent = plan.av1_bframes_enabled ? "AV1 B帧" : "";
      bfPill.className = plan.av1_bframes_enabled ? "mini-pill mini-pill-bf" : "mini-pill hidden";
    }
    const avxPill = $("cmp-out-avx512");
    if (avxPill) {
      avxPill.textContent = plan.avx512_enabled ? "AVX-512" : "";
      avxPill.className = plan.avx512_enabled ? "mini-pill mini-pill-avx512" : "mini-pill hidden";
    }
    const affPill = $("cmp-out-affinity");
    if (affPill) {
      const cpus = proj.affinity_cpus || [];
      affPill.textContent = cpus.length > 0 ? `亲和性 ${formatCpuList(cpus)}` : "";
      affPill.className = cpus.length > 0 ? "mini-pill mini-pill-affinity" : "mini-pill hidden";
    }

    // 3. 分辨率
    const srcW = src.width || 0;
    const srcH = src.height || 0;
    const outW = proj.width || srcW;
    const outH = proj.height || srcH;
    $("cmp-src-res").textContent = srcW && srcH ? `${srcW} × ${srcH}` : "--";
    const resChanged = srcW && srcH && (outW !== srcW || outH !== srcH);
    const resLimited = activeOpts.resolution && activeOpts.resolution !== "original";
    const outResEl = $("cmp-out-res");
    outResEl.textContent =
      outW && outH
        ? resChanged
          ? `${outW} × ${outH}`
          : resLimited
          ? `${outW} × ${outH} (不升)`
          : `${outW} × ${outH}`
        : "--";
    outResEl.className = `cmp-out${resChanged ? " is-changed" : ""}`;

    // 4. 帧率
    const srcFps = src.fps || 0;
    const outFps = proj.fps || srcFps;
    $("cmp-src-fps").textContent = formatFps(srcFps);
    const fpsChanged = srcFps > 0 && outFps > 0 && Math.abs(outFps - srcFps) >= 0.5;
    const outFpsEl = $("cmp-out-fps");
    outFpsEl.textContent = outFps > 0 ? formatFps(outFps) : "--";
    outFpsEl.className = `cmp-out${fpsChanged ? " is-changed" : ""}`;

    // 5. 码率 + 动态状态提示条
    $("cmp-src-bitrate").textContent = formatBitrate(src.video_bitrate_kbps);
    const outBrEl = $("cmp-out-bitrate");
    const qualityHintEl = $("quality-hint");

    if (plan.mode === "target_size") {
      if (plan.target_video_kbps != null && plan.target_video_kbps > 0) {
        outBrEl.textContent = formatBitrate(plan.target_video_kbps);
        outBrEl.title = `${plan.target_video_kbps} kbps`;
        outBrEl.className = `cmp-out${plan.target_video_kbps < 500 ? " is-warn" : ""}`;

        const targetMb = proj.target_size_mb || 0;
        if (srcSizeMb > 0 && targetMb >= srcSizeMb) {
          setStatusBanner(
            "warn",
            `目标体积 (${targetMb.toFixed(2)} MB) 大于或等于原文件体积 (${srcSizeMb.toFixed(2)} MB)，无需压缩。`
          );
        } else if (plan.target_video_kbps < 500) {
          setStatusBanner("warn", "视频码率偏低（<500 kbps），建议增大目标体积或下调输出分辨率。");
        } else if (srcSizeMb > 0 && targetMb > 0 && targetMb < srcSizeMb) {
          const savedMb = srcSizeMb - targetMb;
          const savePct = Math.round(((srcSizeMb - targetMb) / srcSizeMb) * 100);
          const qualityNote =
            plan.target_video_kbps < 2500
              ? "偏紧凑码率，适合 720p/1080p 常规画面。"
              : `${proj.video_codec || "硬件"} 码率充裕，可保持良好观感。`;
          setStatusBanner("ok", `预计节省 ${formatSize(savedMb)} (压缩率 ${savePct}%)，${qualityNote}`);
        } else {
          setStatusBanner("info", "设定目标体积后将自动反算精准视频码率。");
        }
      } else {
        outBrEl.textContent = "无效码率";
        outBrEl.className = "cmp-out is-err";
        setStatusBanner("err", "目标体积过小，扣除音频后无可用视频码率，请调大目标体积。");
      }
    } else {
      const qVal = proj.quality ?? activeOpts.quality;
      outBrEl.textContent = `动态码率 (Q${qVal})`;
      outBrEl.className = "cmp-out";
      const isModernCodec = proj.video_codec === "HEVC" || proj.video_codec === "AV1";
      const qDesc = isModernCodec
        ? "画质优先模式下体积随画面复杂度浮动（当前编码器常用区间 Q22~28，过低易反增体积）。"
        : "画质优先模式下体积随画面复杂度浮动（当前编码器常用区间 Q18~24，过低易反增体积）。";
      if (qualityHintEl) qualityHintEl.textContent = qDesc;
      setStatusBanner("info", `画质优先模式 (Q${qVal}) 已启用，将根据画面复杂度智能分配码率。`);
    }

    // 6. 音频
    $("cmp-src-audio").textContent = src.audio_summary || "--";
    const outAudioEl = $("cmp-out-audio");
    outAudioEl.textContent = formatAudioStrategyLabel(plan.audio_strategy);
    const audioChanged = Boolean(plan.audio_strategy && plan.audio_strategy.includes("transcode"));
    outAudioEl.className = `cmp-out${audioChanged ? " is-changed" : ""}`;

    // 后端告警与错误列表（完整保留所有校验反馈）
    const alertsEl = $("plan-alerts");
    const items = [];
    (plan.errors || []).forEach((e) => {
      items.push(`<div class="alert-item alert-error">${escapeHtml(e)}</div>`);
    });
    (plan.warnings || []).forEach((w) => {
      // 若顶部状态条已展示「大于或等于原文件体积」，避免重复刷两条相同文案
      if (
        plan.mode === "target_size" &&
        w.includes("大于或等于原文件体积") &&
        $("calc-hint")?.textContent?.includes("大于或等于原文件体积")
      ) {
        return;
      }
      items.push(`<div class="alert-item alert-warning">${escapeHtml(w)}</div>`);
    });
    if (items.length > 0) {
      alertsEl.innerHTML = items.join("");
      alertsEl.classList.remove("hidden");
    } else {
      alertsEl.innerHTML = "";
      alertsEl.classList.add("hidden");
    }

    // 底部 FFmpeg 命令行与管线状态胶囊
    state.lastAutoCommand = plan.command_preview || "";
    if (!state.manualCmdEnabled) {
      $("cmd-textarea").value = state.lastAutoCommand;
    }

    const scaleBadge = $("cmd-scale-badge");
    if (scaleBadge) {
      if (plan.scale_mode === "hardware") {
        const resTxt = plan.target_resolution ? ` → ${plan.target_resolution[0]}×${plan.target_resolution[1]}` : "";
        scaleBadge.textContent = `硬件缩放 (${plan.scale_filter.split("=")[0]})${resTxt}`;
        scaleBadge.className = "hw-pill-status";
      } else if (plan.scale_mode === "hw_decode") {
        scaleBadge.textContent = `全硬件转码直通 (${plan.scale_filter || plan.vendor || "hw"})`;
        scaleBadge.className = "hw-pill-status";
      } else if (plan.scale_mode === "software") {
        const resTxt = plan.target_resolution ? ` → ${plan.target_resolution[0]}×${plan.target_resolution[1]}` : "";
        scaleBadge.textContent = `软件缩放 (lanczos)${resTxt}`;
        scaleBadge.className = "hw-pill-status cpu";
      } else if (plan.vendor === "cpu") {
        scaleBadge.textContent = `软件编码模式 (${plan.encoder || "CPU"})`;
        scaleBadge.className = "hw-pill-status cpu";
      } else {
        scaleBadge.textContent = `硬件编码 (${plan.vendor || "gpu"})`;
        scaleBadge.className = "hw-pill-status";
      }
    }

    const bfBadge = $("cmd-bframe-badge");
    if (bfBadge) {
      const isAv1Target = plan.encoder === "av1_amf" || plan.encoder === "av1_nvenc";
      if (plan.av1_bframes_enabled) {
        bfBadge.textContent = "AV1 B帧 已启用";
        bfBadge.className = "hw-pill-status pill-bf";
      } else if (isAv1Target) {
        bfBadge.textContent = "AV1 B帧 未启用";
        bfBadge.className = "hw-pill-status cpu";
      } else {
        bfBadge.className = "hw-pill-status hidden";
      }
    }

    const avxBadge = $("cmd-avx512-badge");
    if (avxBadge) {
      const isCpuTarget = plan.vendor === "cpu";
      if (plan.avx512_enabled) {
        avxBadge.textContent = "AVX-512 已启用";
        avxBadge.className = "hw-pill-status pill-avx";
      } else if (isCpuTarget && plan.cpu_avx512) {
        avxBadge.textContent = "AVX-512 未启用";
        avxBadge.className = "hw-pill-status cpu";
      } else {
        avxBadge.className = "hw-pill-status hidden";
      }
    }

    const affinityBadge = $("cmd-affinity-badge");
    if (affinityBadge) {
      const affinityCpus = proj.affinity_cpus || [];
      if (affinityCpus.length > 0) {
        affinityBadge.textContent = `CPU 亲和性：${formatCpuList(affinityCpus)}`;
        affinityBadge.className = "hw-pill-status pill-aff";
      } else if (plan.vendor === "cpu") {
        affinityBadge.textContent = "CPU 亲和性：自动";
        affinityBadge.className = "hw-pill-status cpu";
      } else {
        affinityBadge.className = "hw-pill-status hidden";
      }
    }
  }

  // ==================== 后端主动推送事件 ====================
  function applyHardwareReadyPayload(payload) {
    if (!payload || !payload.hardware) return;
    const hw = payload.hardware;
    const wasProbing = state.hardwareProbing;
    state.hardware = hw;
    state.hardwareProbing = Boolean(hw.probing);

    // 仅在用户未主动切换编码器且当前编码器不可用时，采用推荐编码器，绝不覆盖用户修改的其他参数
    const avail = hw.available_encoders || [];
    if (
      !state.userTouchedEncoder &&
      (!state.options.encoder || (avail.length > 0 && !avail.includes(state.options.encoder)))
    ) {
      state.options.encoder = hw.recommended_encoder || avail[0] || "libx265";
    }

    renderHardware();
    schedulePreview();

    if (wasProbing && !state.hardwareProbing) {
      if (payload.ok === false || hw.probe_error) {
        showToast(`硬件检测失败，请重新检测：${payload.error || hw.probe_error || ""}`, "error");
      } else if (hw.probe_duration_sec != null) {
        showToast(
          `硬件自检完成 · ${hw.probe_duration_sec.toFixed(2)}s（推荐 ${hw.recommended_encoder}）`,
          "success"
        );
      }
    }
  }

  function applyFfmpegInfoReadyPayload(payload) {
    if (!payload || !payload.ffmpeg_info) return;
    state.ffmpegInfo = payload.ffmpeg_info;
    renderFfmpegBadge();
    renderFfmpegModal();
  }

  function showCloseDialog({ running, tray, close_action: closeAction, error }) {
    if (closeAction) {
      applyCloseAction(closeAction, { persist: false });
    }
    const dialog = $("close-dialog");
    const rememberBox = $("close-remember");
    const rememberWrap = $("close-remember-wrap");
    $("close-title").textContent = running ? "正在压制，确定要退出吗？" : "关闭窗口";
    const background = tray ? "最小化到托盘后，压制会在后台继续。" : "";
    $("close-message").textContent = running
      ? background + "退出会停止整个队列，当前进度无法续压。输出目录中可能留下无法播放的文件，下次需要从头压制。"
      : tray ? "最小化到托盘后，单击托盘图标即可恢复窗口。" : "确定要退出软件吗？";
    if (rememberBox) rememberBox.checked = false;
    if (rememberWrap) rememberWrap.classList.toggle("hidden", !tray);
    if (error) {
      $("close-error").textContent = error;
      $("close-error").classList.remove("hidden");
    } else {
      $("close-error").classList.add("hidden");
    }
    $("close-tray").classList.toggle("hidden", !tray);
    $("close-exit").textContent = running ? "停止压制并退出" : "退出软件";
    $("close-exit").className = running ? "cta-blue-btn stopping" : "glass-btn";
    $("close-exit").onclick = async () => {
      if (rememberBox && rememberBox.checked) {
        await applyCloseAction("exit", { persist: true });
      }
      const result = await getApi().window_exit(running);
      if (!result.ok) {
        $("close-error").textContent = result.error || "退出失败，请重试。";
        $("close-error").classList.remove("hidden");
      }
    };
    $("close-cancel").onclick = () => dialog.close();
    $("close-tray").onclick = async () => {
      const result = await getApi().window_to_tray();
      if (result.ok) {
        if (rememberBox && rememberBox.checked) {
          await applyCloseAction("tray", { persist: true });
        }
        dialog.close();
      } else {
        $("close-error").textContent = "无法创建托盘图标，窗口已保留。";
        $("close-error").classList.remove("hidden");
        $("close-cancel").focus();
      }
    };
    if (!dialog.open) dialog.showModal();
    $(tray ? "close-tray" : "close-cancel").focus();
  }

  function dispatchBackendEvent(event, payload) {
    if (event === "close_requested") {
      showCloseDialog(payload);
    } else if (event === "window_state_changed") {
      applyWindowState(payload);
    } else if (event === "hardware_ready") {
      applyHardwareReadyPayload(payload);
    } else if (event === "ffmpeg_info_ready") {
      applyFfmpegInfoReadyPayload(payload);
    } else if (event === "ffmpeg_health_updated") {
      if (payload) {
        state.ffmpegHealth = {
          ...(state.ffmpegHealth || { is_bundled: Boolean(state.ffmpegInfo && state.ffmpegInfo.is_bundled) }),
          motw: payload.motw || (state.ffmpegHealth && state.ffmpegHealth.motw),
          integrity: payload.integrity || (state.ffmpegHealth && state.ffmpegHealth.integrity),
        };
        renderFfmpegHealthSection();
      }
    } else if (event === "queue_updated") {
      state.tasks = payload.tasks || [];
      state.queueRunning = Boolean(payload.queue_running);
      if (payload.added_ids && payload.added_ids.length > 0 && !state.selectedTaskId) {
        state.selectedTaskId = payload.added_ids[0];
      }
      if (payload.errors && payload.errors.length > 0) {
        showToast(payload.errors[0], "error");
      }
      renderQueue();
      const sel = getSelectedTask();
      if (!sel || (state.editScope === "task" && !sel.custom_options)) {
        state.editScope = "global";
      }
      syncFormFromOptions();
      schedulePreview();
    } else if (event === "task_progress") {
      patchTaskProgress(payload);
    } else if (event === "task_notice") {
      if (payload && payload.message) showToast(payload.message, payload.level || "info");
    } else if (event === "queue_finished") {
      state.tasks = payload.tasks || [];
      state.queueRunning = false;
      renderQueue();
      renderFfmpegModal();
      renderAppUpdateModal();
      showToast(
        payload.aborted ? "已中止所有压制任务" : "队列压制已全部完成",
        payload.aborted ? "info" : "success"
      );
    } else if (event === "app_update_progress") {
      state.appUpdating = true;
      state.appUpdateStage = payload.stage || "downloading";
      $("app-progress-box").classList.remove("hidden");
      const pct = Math.max(0, Math.min(100, payload.percent || 0));
      $("app-progress-fill").style.width = `${pct.toFixed(1)}%`;
      $("app-progress-msg").textContent = payload.message || "正在准备更新...";
      $("app-progress-pct").textContent = `${pct.toFixed(0)}%`;
      renderAppUpdateModal();
    } else if (event === "app_update_finished") {
      state.appUpdating = false;
      state.appUpdateStage = payload.ok ? "ready" : "idle";
      if (payload.app_info) state.appInfo = payload.app_info;
      if (payload.ok && payload.ready_update) {
        const tag = payload.ready_update.target_tag || "新版本";
        setAppUpdateBanner(
          `${tag} 已下载并校验完成，点击「立即重启并更新」即可替换并启动新版（也可先点「稍后更新」继续使用）。`,
          "ok"
        );
        showToast(`${tag} 已准备就绪，请手动确认重启更新`, "success");
      } else if (payload.cancelled) {
        setAppUpdateBanner("已取消下载更新。", "warn");
      } else {
        setAppUpdateBanner(payload.error || "应用更新准备失败", "err");
        showToast(payload.error || "应用更新准备失败", "error");
      }
      renderAppVersionBadge();
      renderAppUpdateModal();
    } else if (event === "ffmpeg_update_progress") {
      state.ffmpegUpdating = true;
      $("ff-progress-box").classList.remove("hidden");
      const pct = Math.max(0, Math.min(100, payload.percent || 0));
      $("ff-progress-fill").style.width = `${pct.toFixed(1)}%`;
      $("ff-progress-msg").textContent = payload.message || "更新中...";
      $("ff-progress-pct").textContent = `${pct.toFixed(0)}%`;
    } else if (event === "ffmpeg_update_finished") {
      state.ffmpegUpdating = false;
      if (payload.ffmpeg_info) state.ffmpegInfo = payload.ffmpeg_info;
      if (payload.hardware) {
        state.hardware = payload.hardware;
        renderHardware();
        schedulePreview();
      }
      if (payload.ok) {
        state.ffmpegHasUpdate = false;
        state.ffmpegLatest = state.ffmpegInfo ? state.ffmpegInfo.version : state.ffmpegLatest;
        setFfmpegBanner(
          `已成功更新至 FFmpeg ${payload.new_version || ""} 并完成硬件能力重测。` +
            (payload.warning ? `\n${payload.warning}` : ""),
          "ok"
        );
        showToast(`FFmpeg 已更新至 ${payload.new_version || "最新版"}`, "success");
      } else if (payload.cancelled) {
        setFfmpegBanner("已取消 FFmpeg 下载。", "warn");
      } else {
        setFfmpegBanner(payload.error || "FFmpeg 更新失败", "err");
        showToast(payload.error || "FFmpeg 更新失败", "error");
      }
      renderFfmpegBadge();
      renderFfmpegModal();
      if (payload.ok) {
        refreshFfmpegHealth({ verifyIntegrity: false });
      }
    }
  }

  window.__onBackendEvent = function (event, payload) {
    if (!state.bootstrapped && (event === "hardware_ready" || event === "ffmpeg_info_ready")) {
      state.pendingBackendEvents.push({ event, payload });
      return;
    }
    dispatchBackendEvent(event, payload);
  };

  window.__setDropOverlay = function (active) {
    $("drop-overlay")?.classList.toggle("hidden", !active);
  };

  // ==================== 事件绑定 ====================
  function bindEvents() {
    bindFramelessWindowInteractions();

    // 顶栏 Popover 开关与外部点击关闭
    $("btn-settings-popover").addEventListener("click", (e) => {
      e.stopPropagation();
      togglePopover("settings-popover", "btn-settings-popover");
    });
    $("btn-info-popover").addEventListener("click", (e) => {
      e.stopPropagation();
      togglePopover("info-popover", "btn-info-popover");
    });
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".popover") && !e.target.closest("#btn-settings-popover") && !e.target.closest("#btn-info-popover")) {
        closeAllPopovers();
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if ($("close-dialog").open) return;
        closeAllPopovers();
        closeDeleteConfirmModal();
        closeFfmpegModal();
        closeAppUpdateModal();
      }
    });

    // 主题切换（持久化到 config.json）
    $("theme-seg").querySelectorAll("[data-theme-val]").forEach((btn) => {
      btn.addEventListener("click", () => {
        applyTheme(btn.dataset.themeVal, { persist: true });
      });
    });

    // 关闭按钮行为切换（持久化到 config.json）
    $("close-action-seg").querySelectorAll("[data-close-action]").forEach((btn) => {
      btn.addEventListener("click", () => {
        applyCloseAction(btn.dataset.closeAction, { persist: true });
        showToast("已更新关闭按钮行为", "success");
      });
    });

    // 全局输出目录（固定全局配置并立即持久化）
    $("btn-pick-dir").addEventListener("click", async () => {
      const res = await getApi()?.pick_output_dir();
      if (res && res.path) {
        state.options.output_dir = res.path;
        renderOutputDirDisplay();
        getApi()?.save_preferences({ output_dir: res.path }).catch(() => {});
        schedulePreview();
        showToast("已更新全局输出目录", "success");
      }
    });
    $("btn-reset-dir").addEventListener("click", () => {
      state.options.output_dir = "";
      renderOutputDirDisplay();
      getApi()?.save_preferences({ output_dir: "" }).catch(() => {});
      schedulePreview();
      showToast("已重置为与源文件同目录");
    });

    // 信息气泡三项交互
    $("btn-redetect").addEventListener("click", async () => {
      if (state.hardwareProbing) return;
      state.hardwareProbing = true;
      renderHardware();
      try {
        const hw = await getApi().redetect_hardware();
        if (hw && hw.busy) {
          showToast(hw.error || "硬件自检正在进行中，请稍候", "info");
          return;
        }
        if (hw && hw.cancelled) {
          return;
        }
        if (hw && hw.available_encoders) {
          const needNotify = state.hardwareProbing;
          state.hardware = hw;
          state.hardwareProbing = false;
          state.options.encoder = hw.recommended_encoder;
          renderHardware();
          schedulePreview();
          if (needNotify) {
            showToast(
              `硬件自检完成 · ${hw.probe_duration_sec.toFixed(2)}s，推荐 ${hw.recommended_encoder}`,
              "success"
            );
          }
        }
      } catch (err) {
        state.hardwareProbing = false;
        renderHardware();
        showToast(`硬件自检失败: ${err}`, "error");
      } finally {
        if (state.hardwareProbing && state.hardware && !state.hardware.probing) {
          state.hardwareProbing = false;
          renderHardware();
        }
      }
    });
    $("btn-info-check-ffmpeg").addEventListener("click", () => openFfmpegModal({ autoCheck: true }));
    $("btn-info-check-app").addEventListener("click", () => openAppUpdateModal({ autoCheck: true }));

    // GitHub 按钮
    $("github-link").addEventListener("click", async (event) => {
      event.preventDefault();
      const url = "https://github.com/UFiie/ffmpeg-video-compressor";
      try {
        await getApi().open_external_url(url);
      } catch (_) {
        window.open(url, "_blank", "noopener");
      }
    });

    // 编码器下拉 & 格式胶囊切换
    $("encoder-select").addEventListener("change", (e) => {
      state.userTouchedEncoder = true;
      state.options.encoder = e.target.value;
      updateCodecPills();
      updateHwScaleControl();
      schedulePreview();
    });
    document.querySelectorAll(".codec-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const codec = btn.dataset.codec;
        const details = (state.hardware && state.hardware.details) || [];
        const match = details.find((d) => d.codec === codec && d.available);
        if (match) {
          state.userTouchedEncoder = true;
          state.options.encoder = match.encoder;
          $("encoder-select").value = match.encoder;
          updateCodecPills();
          updateHwScaleControl();
          schedulePreview();
        }
      });
    });

    // 队列工具栏操作
    const pickFilesHandler = async () => {
      try {
        await getApi().pick_files();
      } catch (err) {
        showToast(`打开文件失败: ${err}`, "error");
      }
    };
    $("btn-add-files").addEventListener("click", pickFilesHandler);
    $("empty-drop-trigger").addEventListener("click", pickFilesHandler);
    $("drop-hint").addEventListener("click", pickFilesHandler);

    $("btn-clear-finished").addEventListener("click", async () => {
      await getApi().clear_finished();
    });

    $("concurrency-select").addEventListener("change", async (e) => {
      const val = e.target.value || "auto";
      state.options.concurrency_mode = val;
      try {
        await getApi().save_concurrency_mode(val);
      } catch (err) {
        console.error("save_concurrency_mode error:", err);
      }
    });

    $("btn-start-queue").addEventListener("click", async () => {
      await flushPendingTaskSync();
      const customCmd = state.manualCmdEnabled ? $("cmd-textarea").value.trim() : null;
      const res = await getApi().start_queue(state.options, customCmd, state.selectedTaskId);
      if (res && !res.ok && res.error) {
        showToast(res.error, "error");
      }
    });

    $("btn-abort-all").addEventListener("click", async () => {
      await getApi().abort_all();
    });

    // 队列卡片点击 & 内部按钮事件代理
    $("queue-list").addEventListener("click", async (e) => {
      const actionBtn = e.target.closest("[data-action]");
      if (actionBtn) {
        e.stopPropagation();
        const action = actionBtn.dataset.action;
        const id = actionBtn.dataset.id;
        if (action === "cancel") await getApi().cancel_task(id);
        else if (action === "retry") await getApi().retry_task(id);
        else if (action === "remove") await getApi().remove_task(id);
        else if (action === "reveal") {
          const res = await getApi().reveal_file(actionBtn.dataset.path);
          if (res && !res.ok) showToast(res.error || "无法打开目录", "error");
        } else if (action === "delete_output") {
          const targetTask = state.tasks.find((t) => t.id === id);
          if (targetTask) openDeleteConfirmModal(targetTask);
        }
        return;
      }

      const card = e.target.closest(".task-card");
      if (card) {
        await flushPendingTaskSync();
        state.selectedTaskId = card.dataset.taskId;
        const selected = getSelectedTask();
        state.editScope = selected && selected.custom_options ? "task" : "global";
        renderQueue();
        syncFormFromOptions();
        schedulePreview();
      }
    });

    // 作用范围切换
    document.querySelectorAll(".scope-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const nextScope = btn.dataset.scope;
        if (nextScope === state.editScope) return;
        await flushPendingTaskSync();

        if (nextScope === "task") {
          const task = getSelectedTask();
          if (!task) return;
          if (task.status === "running") {
            showToast("正在压制的任务无法修改独立参数", "error");
            return;
          }
          if (!task.custom_options) {
            task.custom_options = pickTaskOptions(state.options);
            const res = await getApi().set_task_options(task.id, task.custom_options);
            if (res && !res.ok) {
              task.custom_options = null;
              showToast(res.error || "无法开启独立设置", "error");
              return;
            }
          }
          state.editScope = "task";
          renderQueue();
          syncFormFromOptions();
          schedulePreview();
        } else {
          state.editScope = "global";
          syncFormFromOptions();
          schedulePreview();
        }
      });
    });

    $("btn-reset-task-opts").addEventListener("click", async () => {
      const task = getSelectedTask();
      if (!task) return;
      await flushPendingTaskSync();
      await getApi().clear_task_options(task.id);
      task.custom_options = null;
      state.editScope = "global";
      renderQueue();
      syncFormFromOptions();
      schedulePreview();
      showToast(`已恢复「${task.media.filename}」使用全局默认设置`);
    });

    $("btn-apply-to-all").addEventListener("click", async () => {
      await flushPendingTaskSync();
      const active = getActiveOptions();
      Object.assign(state.options, active);
      await getApi().apply_options_to_all(state.options);
      state.tasks.forEach((t) => {
        if (t.status !== "running") t.custom_options = null;
      });
      state.editScope = "global";
      renderQueue();
      syncFormFromOptions();
      schedulePreview();
      showToast("已将当前参数应用到全部待压制视频", "success");
    });

    // 模式切换 & 目标体积 & 滑块 & 下拉
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        updateActiveOption({ mode: btn.dataset.mode }, { rerenderQueue: true });
        syncFormFromOptions();
      });
    });

    $("target-value-input").addEventListener("input", (e) => {
      const val = parseFloat(e.target.value);
      const safeVal = isNaN(val) ? 0 : val;
      updateActiveOption({ target_value: safeVal });
      updatePresetChipHighlight({ ...getActiveOptions(), target_value: safeVal });
    });

    document.querySelectorAll(".unit-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextUnit = btn.dataset.unit;
        const curOpts = getActiveOptions();
        if (nextUnit === curOpts.target_unit) return;
        const cur = Number(curOpts.target_value) || 0;
        let nextVal = cur;
        if (nextUnit === "MB" && curOpts.target_unit === "GB") {
          nextVal = Math.round(cur * 1024);
        } else if (nextUnit === "GB" && curOpts.target_unit === "MB") {
          nextVal = Number((cur / 1024).toFixed(2));
        }
        updateActiveOption({ target_value: nextVal, target_unit: nextUnit }, { rerenderQueue: true });
        syncFormFromOptions();
      });
    });

    document.querySelectorAll(".preset-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        updateActiveOption(
          { target_value: Number(btn.dataset.val), target_unit: btn.dataset.unit },
          { rerenderQueue: true }
        );
        syncFormFromOptions();
      });
    });

    $("quality-range").addEventListener("input", (e) => {
      const q = Number(e.target.value);
      renderQualityBadge(q);
      updateSliderFill(e.target);
      updateActiveOption({ quality: q });
    });

    $("encoding-preset-range").addEventListener("input", (e) => {
      const idx = Number(e.target.value);
      const key = ENCODING_PRESET_KEYS[idx] || "balanced";
      renderEncodingPreset(key);
      updateActiveOption({ encoding_preset: key }, { rerenderQueue: true });
    });

    $("rate-control-select").addEventListener("change", (e) => {
      const key = RATE_CONTROL_HINTS[e.target.value] ? e.target.value : "abr_1pass";
      e.target.title = RATE_CONTROL_HINTS[key];
      updateActiveOption({ rate_control: key }, { rerenderQueue: true });
    });

    $("container-select").addEventListener("change", (e) => {
      updateActiveOption({ output_ext: e.target.value }, { rerenderQueue: true });
    });
    $("resolution-select").addEventListener("change", (e) => {
      updateActiveOption({ resolution: e.target.value }, { rerenderQueue: true });
    });
    $("fps-select").addEventListener("change", (e) => {
      updateActiveOption({ max_fps: e.target.value }, { rerenderQueue: true });
    });
    $("audio-select").addEventListener("change", (e) => {
      updateActiveOption({ audio_mode: e.target.value }, { rerenderQueue: true });
    });

    $("hw-scale-checkbox").addEventListener("change", (e) => {
      updateActiveOption({ enable_hw_scale: Boolean(e.target.checked) });
    });
    $("avx512-checkbox").addEventListener("change", (e) => {
      updateActiveOption({ enable_avx512: Boolean(e.target.checked) }, { rerenderQueue: true });
    });

    // CPU 亲和性（仅 CPU 软编可见）
    $("affinity-enable-checkbox").addEventListener("change", (e) => {
      const on = Boolean(e.target.checked);
      state.affinityManualOpen = on;
      if (!on) {
        updateActiveOption({ cpu_affinity: [] }, { rerenderQueue: true });
      }
      updateAffinityControl();
    });
    $("affinity-grid").addEventListener("change", (e) => {
      if (!e.target.matches('input[type="checkbox"]')) return;
      const checked = Array.from(
        $("affinity-grid").querySelectorAll('input[type="checkbox"]:checked')
      ).map((cb) => Number(cb.value));
      updateActiveOption({ cpu_affinity: checked }, { rerenderQueue: true });
      updateAffinityControl();
    });
    $("btn-affinity-p").addEventListener("click", () => {
      const cpus = (state.hardware && state.hardware.cpu_core_types && state.hardware.cpu_core_types.p_cpus) || [];
      state.affinityManualOpen = true;
      updateActiveOption({ cpu_affinity: [...cpus] }, { rerenderQueue: true });
      updateAffinityControl();
    });
    $("btn-affinity-e").addEventListener("click", () => {
      const cpus = (state.hardware && state.hardware.cpu_core_types && state.hardware.cpu_core_types.e_cpus) || [];
      state.affinityManualOpen = true;
      updateActiveOption({ cpu_affinity: [...cpus] }, { rerenderQueue: true });
      updateAffinityControl();
    });
    $("btn-affinity-all").addEventListener("click", () => {
      const cpus = (state.hardware && state.hardware.logical_cpus) || [];
      state.affinityManualOpen = true;
      updateActiveOption({ cpu_affinity: [...cpus] }, { rerenderQueue: true });
      updateAffinityControl();
    });
    $("btn-affinity-clear").addEventListener("click", () => {
      state.affinityManualOpen = false;
      updateActiveOption({ cpu_affinity: [] }, { rerenderQueue: true });
      updateAffinityControl();
    });

    // 底部 FFmpeg 命令行抽屉
    $("cmd-bar-toggle").addEventListener("click", () => {
      $("cmd-drawer").classList.toggle("expanded");
    });

    $("toggle-manual-cmd").addEventListener("change", (e) => {
      state.manualCmdEnabled = e.target.checked;
      const ta = $("cmd-textarea");
      ta.readOnly = !state.manualCmdEnabled;
      $("manual-cmd-badge").classList.toggle("hidden", !state.manualCmdEnabled);
      $("btn-reset-cmd").classList.toggle("hidden", !state.manualCmdEnabled);
      if (state.manualCmdEnabled) {
        $("cmd-drawer").classList.add("expanded");
        ta.focus();
      } else {
        ta.value = state.lastAutoCommand;
      }
    });

    $("btn-reset-cmd").addEventListener("click", () => {
      $("cmd-textarea").value = state.lastAutoCommand;
      showToast("已恢复自动生成的 FFmpeg 命令");
    });

    $("btn-copy-cmd").addEventListener("click", async () => {
      const text = $("cmd-textarea").value;
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        showToast("已复制 FFmpeg 命令到剪贴板", "success");
      } catch {
        $("cmd-textarea").select();
        document.execCommand("copy");
        showToast("已复制 FFmpeg 命令到剪贴板", "success");
      }
    });

    // FFmpeg 管理弹窗事件
    $("btn-close-ffmpeg-modal").addEventListener("click", closeFfmpegModal);
    $("ffmpeg-modal").addEventListener("click", (e) => {
      if (e.target === $("ffmpeg-modal")) closeFfmpegModal();
    });
    $("btn-ff-verify")?.addEventListener("click", runFfmpegIntegrityVerify);
    $("btn-ff-diagnose")?.addEventListener("click", runFfmpegStartupDiagnose);
    $("btn-ff-unblock")?.addEventListener("click", runFfmpegUnblockMotw);
    $("btn-ff-open-page").addEventListener("click", async () => {
      const url = (state.ffmpegInfo && state.ffmpegInfo.download_page_url) || "https://www.gyan.dev/ffmpeg/builds/";
      await getApi().open_external_url(url);
    });
    $("btn-ff-check").addEventListener("click", runFfmpegUpdateCheck);
    $("btn-ff-update").addEventListener("click", async () => {
      if (state.queueRunning) {
        setFfmpegBanner("压制队列运行中，无法更新 FFmpeg。", "warn");
        return;
      }
      state.ffmpegUpdating = true;
      setFfmpegBanner("正在下载并校验官方安装包，请勿关闭窗口...", "");
      $("ff-progress-fill").style.width = "2%";
      $("ff-progress-msg").textContent = "准备下载...";
      $("ff-progress-pct").textContent = "2%";
      renderFfmpegModal();

      const res = await getApi().start_ffmpeg_update();
      if (res && !res.ok) {
        state.ffmpegUpdating = false;
        setFfmpegBanner(res.error || "无法启动更新", "err");
        renderFfmpegModal();
      }
    });
    $("btn-ff-cancel").addEventListener("click", async () => {
      $("btn-ff-cancel").disabled = true;
      await getApi().cancel_ffmpeg_update();
      $("btn-ff-cancel").disabled = false;
    });
    $("btn-ff-rollback").addEventListener("click", async () => {
      const btn = $("btn-ff-rollback");
      btn.disabled = true;
      setFfmpegBanner("正在从 bin/backup/ 还原上一版本并重测硬件...", "");
      try {
        const res = await getApi().rollback_ffmpeg();
        if (res.ffmpeg_info) state.ffmpegInfo = res.ffmpeg_info;
        if (res.hardware) {
          state.hardware = res.hardware;
          renderHardware();
          schedulePreview();
        }
        if (res.ok) {
          state.ffmpegHasUpdate = false;
          setFfmpegBanner(`已回滚至 FFmpeg ${res.restored_version || ""} 并完成硬件重测。`, "ok");
          showToast(`已回滚至 FFmpeg ${res.restored_version || ""}`, "success");
          refreshFfmpegHealth({ verifyIntegrity: false });
        } else {
          setFfmpegBanner(res.error || "回滚失败", "err");
          showToast(res.error || "回滚失败", "error");
        }
      } catch (err) {
        setFfmpegBanner(`回滚失败: ${err}`, "err");
      } finally {
        btn.disabled = false;
        renderFfmpegBadge();
        renderFfmpegModal();
      }
    });

    // 应用版本与自动更新弹窗事件
    $("btn-close-app-update-modal").addEventListener("click", closeAppUpdateModal);
    $("btn-app-later").addEventListener("click", closeAppUpdateModal);
    $("app-update-modal").addEventListener("click", (e) => {
      if (e.target === $("app-update-modal")) closeAppUpdateModal();
    });
    $("btn-app-open-page").addEventListener("click", async () => {
      const url =
        (state.appUpdateCheck && state.appUpdateCheck.release_url) ||
        (state.appInfo && state.appInfo.releases_url) ||
        "https://github.com/UFiie/ffmpeg-video-compressor/releases";
      await getApi().open_external_url(url);
    });
    $("btn-app-check").addEventListener("click", runAppUpdateCheck);
    $("btn-app-download").addEventListener("click", async () => {
      state.appUpdating = true;
      state.appUpdateStage = "checking";
      setAppUpdateBanner("正在下载并校验新版本更新包（下载完成后不会自动重启）...", "");
      $("app-progress-fill").style.width = "2%";
      $("app-progress-msg").textContent = "准备下载...";
      $("app-progress-pct").textContent = "2%";
      renderAppUpdateModal();

      const res = await getApi().start_app_update(state.appUpdateCheck);
      if (res && !res.ok) {
        state.appUpdating = false;
        state.appUpdateStage = "idle";
        setAppUpdateBanner(res.error || "无法启动下载", "err");
        renderAppUpdateModal();
      }
    });
    $("btn-app-cancel").addEventListener("click", async () => {
      $("btn-app-cancel").disabled = true;
      await getApi().cancel_app_update();
    });
    $("btn-app-restart").addEventListener("click", async () => {
      if (state.queueRunning) {
        setAppUpdateBanner("当前有视频正在压制，请等待完成或手动取消后再重启更新。", "warn");
        return;
      }
      if (state.ffmpegUpdating) {
        setAppUpdateBanner("FFmpeg 正在更新中，请等待完成后再重启更新。", "warn");
        return;
      }
      state.appApplying = true;
      setAppUpdateBanner("正在启动更新进度窗口并安全退出当前程序...", "");
      renderAppUpdateModal();
      try {
        const res = await getApi().apply_app_update();
        if (!res || !res.ok) {
          state.appApplying = false;
          setAppUpdateBanner((res && res.error) || "启动更新失败", "err");
          renderAppUpdateModal();
        }
      } catch (err) {
        state.appApplying = false;
        setAppUpdateBanner(`启动更新失败：${err}`, "err");
        renderAppUpdateModal();
      }
    });

    // 删除膨胀输出文件确认弹窗事件
    $("btn-close-delete-modal").addEventListener("click", closeDeleteConfirmModal);
    $("btn-cancel-delete-modal").addEventListener("click", closeDeleteConfirmModal);
    $("confirm-delete-modal").addEventListener("click", (e) => {
      if (e.target === $("confirm-delete-modal")) closeDeleteConfirmModal();
    });
    $("btn-confirm-delete-output").addEventListener("click", async () => {
      const taskId = state.pendingDeleteTaskId;
      if (!taskId) return;
      const btn = $("btn-confirm-delete-output");
      btn.disabled = true;
      try {
        const res = await getApi().delete_output_file(taskId);
        closeDeleteConfirmModal();
        if (res && res.ok) {
          if (res.already_missing) {
            showToast("输出文件已不存在，已更新状态", "info");
          } else if (res.recycled) {
            showToast("已将膨胀输出文件移入回收站", "success");
          } else {
            showToast("已删除膨胀输出文件", "success");
          }
        } else {
          showToast((res && res.error) || "删除输出文件失败", "error");
        }
      } catch (err) {
        closeDeleteConfirmModal();
        showToast(`删除输出文件失败: ${err}`, "error");
      } finally {
        btn.disabled = false;
      }
    });
  }

  // ==================== 启动初始化 ====================
  async function bootstrap() {
    bindEvents();
    const api = getApi();
    if (!api) return;

    try {
      const init = await api.init_state();
      state.hostname = init.hostname || "";
      state.hardware = init.hardware || null;
      state.hardwareProbing = Boolean(init.hardware && init.hardware.probing);
      state.ffmpegInfo = init.ffmpeg_info || null;
      state.appInfo = init.app_info || null;
      state.tasks = init.tasks || [];
      state.queueRunning = Boolean(init.queue_running);
      if (init.preferences) {
        Object.assign(state.options, init.preferences);
      }
      applyTheme(state.options.theme || "light", { persist: false });
      applyCloseAction(state.options.close_action || "ask", { persist: false });
      applyWindowState(init.window_state || { frameless: true, maximized: false });

      renderHardware();
      renderFfmpegBadge();
      renderAppVersionBadge();
      syncFormFromOptions();
      renderQueue();
      await refreshPreview();

      state.bootstrapped = true;
      if (state.pendingBackendEvents.length > 0) {
        const queued = state.pendingBackendEvents.splice(0, state.pendingBackendEvents.length);
        queued.forEach((item) => dispatchBackendEvent(item.event, item.payload));
      } else if (state.hardwareProbing || (state.ffmpegInfo && state.ffmpegInfo.probing)) {
        // 兜底同步一次最新快照，防止极端竞态下后台事件在注册前完成
        try {
          const snap = await api.get_hardware_state();
          if (snap && snap.ffmpeg_info && !snap.ffmpeg_info.probing && state.ffmpegInfo && state.ffmpegInfo.probing) {
            applyFfmpegInfoReadyPayload({ ok: Boolean(snap.ffmpeg_info.available), ffmpeg_info: snap.ffmpeg_info });
          }
          if (snap && snap.hardware && !snap.hardware.probing && state.hardwareProbing) {
            applyHardwareReadyPayload({ ok: !snap.hardware.probe_error, hardware: snap.hardware });
          }
        } catch (_) {}
      }

      api.report_ui_interactive?.().catch(() => {});

      if (init.update_notice) {
        if (init.update_notice.type === "success") {
          const toTag = init.update_notice.to_version || (state.appInfo && state.appInfo.current_tag) || "";
          showToast(`应用已成功更新至 ${toTag}`, "success");
        } else if (init.update_notice.type === "error") {
          state.appLastNoticeError = init.update_notice.message || "上次应用更新失败，已回滚至原版本。";
          showToast("上次应用更新失败，已回滚至原版本（点击顶栏 ⓘ → 版本号查看详情）", "error");
        }
      }
    } catch (err) {
      showToast(`初始化失败: ${err}`, "error");
    }
  }

  window.addEventListener("pywebviewready", bootstrap);
})();
