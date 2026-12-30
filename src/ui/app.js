// SPDX-License-Identifier: LicenseRef-MITNC-1.1
// Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

(() => {
  "use strict";

  const TASK_OPTION_KEYS = [
    "mode",
    "target_value",
    "target_unit",
    "quality",
    "resolution",
    "max_fps",
    "audio_mode",
    "output_dir",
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

  const RATE_CONTROL_LABELS = {
    abr_1pass: "动态平均",
    abr_2pass: "两遍动态",
    cbr: "恒定码率",
  };
  const RATE_CONTROL_HINTS = {
    abr_1pass: "按平均码率分配，简单画面省下的比特让给复杂画面",
    abr_2pass: "先分析全片再编码，体积更准、静止+翻页类画面画质更好，耗时约增加 30–50%",
    cbr: "恒定码率输出，静止画面也会填满码率；仅适合严格恒定带宽场景，同体积画质通常低于动态平均",
  };

  const state = {
    hostname: "",
    hardware: null,
    ffmpegInfo: null,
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
    },
    manualCmdEnabled: false,
    affinityManualOpen: false, // 仅手工启用亲和性时展开详情
    lastAutoCommand: "",
    previewTimer: null,
    taskSyncTimer: null,
    pendingTaskSync: null,
    pendingDeleteTaskId: null,
  };

  const $ = (id) => document.getElementById(id);

  // ==================== 工具函数 ====================
  function showToast(message, type = "info") {
    const container = $("toast-container");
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
    setTimeout(() => el.remove(), type === "warn" || type === "error" ? 4800 : 3200);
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
      return m ? `智能无损复制 ${m[1]}` : "智能无损复制";
    }
    if (strategy.startsWith("smart_transcode")) return "智能转码 AAC 192k";
    if (strategy.startsWith("copy")) {
      const m = strategy.match(/\(.*,\s*(\d+k)\)/i);
      return m ? `原样复制 ${m[1]}` : "原样复制";
    }
    if (strategy.includes("aac 64k")) return "转码 AAC 64k（单声道）";
    if (strategy.includes("aac 128k")) return "转码 AAC 128k";
    if (strategy.includes("aac 192k")) return "转码 AAC 192k";
    return strategy;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function statusLabel(status) {
    const map = {
      pending: "等待压制",
      running: "压制中",
      done: "已完成",
      cancelled: "已取消",
      error: "失败",
    };
    return map[status] || status;
  }

  function qualityDesc(q) {
    if (q <= 17) return `${q} · 近无损（易膨胀）`;
    if (q <= 21) return `${q} · 高画质`;
    if (q <= 26) return `${q} · 均衡推荐`;
    if (q <= 31) return `${q} · 偏高压缩`;
    return `${q} · 极限压缩`;
  }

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
    }
  }

  function getApi() {
    return window.pywebview && window.pywebview.api;
  }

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

  // 返回当前右侧面板展示并参与预览的有效参数（编码器始终取全局 state.options.encoder）
  function getActiveOptions() {
    const task = getSelectedTask();
    if (state.editScope === "task" && task && task.custom_options) {
      return {
        ...state.options,
        ...task.custom_options,
        encoder: state.options.encoder,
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
    if (opts.output_dir) {
      parts.push("自定义目录");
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

  // 修改右侧参数（编码器以外的参数根据当前 editScope 写入全局或当前任务）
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
      hintEl.textContent = `正在单独配置「${selected.media.filename}」（编码器仍与全队共用）`;
    } else {
      resetBtn.classList.add("hidden");
      applyAllBtn.classList.toggle("hidden", customCount === 0);
      applyAllBtn.textContent = `全部同步为全局 (${customCount})`;
      if (selected && selected.custom_options) {
        hintEl.textContent = `当前浏览全局默认；选中的「${selected.media.filename}」已单独设置，切至「仅当前视频」可编辑`;
      } else if (customCount > 0) {
        hintEl.textContent = `修改作用于未单独设置的视频（队列中另有 ${customCount} 个视频已单独设置）`;
      } else {
        hintEl.textContent = "修改将作为全局默认，作用于所有未单独设置的视频（编码器始终全队共用）";
      }
    }
  }

  // ==================== 硬件编码器渲染 ====================
  function renderHardware() {
    const hw = state.hardware;
    if (!hw) return;

    $("hostname-badge").textContent = state.hostname || hw.hostname || "未知主机";
    const duration = hw.probe_duration_sec != null ? `${hw.probe_duration_sec.toFixed(2)}s` : "--";
    $("probe-time-badge").textContent = hw.from_cache ? `缓存命中 (${duration})` : `刚检测 (${duration})`;

    const select = $("encoder-select");
    select.innerHTML = "";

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
      const label = `${item.encoder}  [${vendorTag[item.vendor] || item.vendor} · ${item.codec.toUpperCase()}]`;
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

    if (!state.options.encoder || !(hw.available_encoders || []).includes(state.options.encoder)) {
      state.options.encoder = hw.recommended_encoder || (hw.available_encoders || [])[0] || "libx265";
    }
    select.value = state.options.encoder;

    updateCodecPills();
    updateHwScaleControl();
  }

  // ==================== FFmpeg 版本与更新弹窗 ====================
  function renderFfmpegBadge() {
    const btn = $("btn-ffmpeg-modal");
    if (!btn) return;
    const info = state.ffmpegInfo;
    if (!info || !info.available) {
      btn.textContent = "FFmpeg 未就绪";
      return;
    }
    btn.textContent = `FFmpeg ${info.version}`;
  }

  function setFfmpegBanner(text, level = "") {
    const el = $("ff-status-banner");
    if (!el) return;
    if (!text) {
      el.className = "ff-status-banner hidden";
      el.textContent = "";
      return;
    }
    el.textContent = text;
    el.className = `ff-status-banner${level ? ` is-${level}` : ""}`;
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
      rollbackBtn.textContent = info.backup_version
        ? `回滚至 ${info.backup_version}`
        : "回滚至上一版本";
    }

    $("ff-progress-box").classList.toggle("hidden", !updating);
  }

  function openFfmpegModal() {
    renderFfmpegModal();
    if (state.queueRunning && !state.ffmpegUpdating) {
      setFfmpegBanner("压制队列正在运行中，请待压制完成或中止后再执行更新或回滚。", "warn");
    }
    $("ffmpeg-modal").classList.remove("hidden");
  }

  function closeFfmpegModal() {
    if (state.ffmpegUpdating) return;
    $("ffmpeg-modal").classList.add("hidden");
  }

  // ==================== 应用版本与自动更新弹窗 ====================
  function renderAppVersionBadge() {
    const btn = $("btn-app-update-modal");
    if (!btn) return;
    const info = state.appInfo;
    const tag = (info && info.current_tag) || "v1.9";
    const ready = info && info.ready_update;
    if (ready && ready.target_tag) {
      btn.textContent = `${tag} · 待重启更新`;
      btn.title = `${ready.target_tag} 已下载就绪，点击手动确认重启并更新`;
      btn.classList.add("is-update-ready");
    } else {
      btn.textContent = tag;
      btn.title = "检查应用版本更新";
      btn.classList.remove("is-update-ready");
    }
  }

  function setAppUpdateBanner(text, level = "") {
    const el = $("app-status-banner");
    if (!el) return;
    if (!text) {
      el.className = "ff-status-banner hidden";
      el.textContent = "";
      return;
    }
    el.textContent = text;
    el.className = `ff-status-banner${level ? ` is-${level}` : ""}`;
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
    if (curVerEl) curVerEl.textContent = info.current_tag || "v1.9";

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

  function openAppUpdateModal() {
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

  function getEncoderVendor(encoder) {
    if (!encoder) return "cpu";
    if (encoder.endsWith("_nvenc")) return "nvenc";
    if (encoder.endsWith("_amf")) return "amf";
    if (encoder.endsWith("_qsv")) return "qsv";
    return "cpu";
  }

  function updateAvx512Control() {
    const wrap = $("avx512-toggle-wrap");
    const cb = $("avx512-checkbox");
    const desc = $("avx512-desc");
    if (!wrap || !cb || !desc) return;

    const activeOpts = getActiveOptions();
    const isCpuEncoder = getEncoderVendor(activeOpts.encoder) === "cpu";
    // 仅在选择 CPU 软件编码时显示该开关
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

  function updateRateControlControl() {
    const wrap = $("rate-control-wrap");
    if (!wrap) return;
    const activeOpts = getActiveOptions();
    const isCpu = getEncoderVendor(activeOpts.encoder) === "cpu";
    const isTarget = (activeOpts.mode || "target_size") === "target_size";
    wrap.classList.toggle("hidden", !(isCpu && isTarget));
    const key = RATE_CONTROL_LABELS[activeOpts.rate_control] ? activeOpts.rate_control : "abr_1pass";
    $("rate-control-select").value = key;
    $("rate-control-badge").textContent = RATE_CONTROL_LABELS[key];
    $("rate-control-hint").textContent = RATE_CONTROL_HINTS[key];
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
    // 仅在选择 CPU 软件编码时显示亲和性配置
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
    const selected = new Set(
      Array.isArray(activeOpts.cpu_affinity) ? activeOpts.cpu_affinity : []
    );
    const validSelected = cpus.filter((c) => selected.has(c));

    // 仅在手工启用开关或已有手工选定的 CPU 时展开详情，默认折叠
    const expanded = supported && (validSelected.length > 0 || state.affinityManualOpen);
    enableCb.checked = expanded;
    enableCb.disabled = !supported;
    details.classList.toggle("hidden", !expanded);
    wrap.classList.toggle("expanded", expanded);
    wrap.classList.toggle("disabled", !supported);
    if (toggleWrap) toggleWrap.classList.toggle("disabled", !supported);

    const selectedTypes = new Set(
      validSelected.map((c) => typeMap[String(c)]).filter(Boolean)
    );
    if (validSelected.length === 0) {
      summary.textContent = expanded
        ? supported
          ? "已展开 · 请勾选逻辑 CPU；未勾选仍为自动调度"
          : hw.affinity_note || "当前平台不支持设置 CPU 亲和性"
        : "未限制 · 自动调度";
    } else if (validSelected.length === cpus.length) {
      summary.textContent = `已全选 ${cpus.length} 核 · 等同自动调度`;
    } else if (
      selectedTypes.size === 1 &&
      (selectedTypes.has("P") || selectedTypes.has("E"))
    ) {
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
    const allBtn = $("btn-affinity-all");
    const clearBtn = $("btn-affinity-clear");
    if (allBtn) allBtn.disabled = !supported;
    if (clearBtn) clearBtn.disabled = !supported;
  }

  function updateHwScaleControl() {
    updateAvx512Control();
    updateAffinityControl();
    updateRateControlControl();
    const cb = $("hw-scale-checkbox");
    const wrap = $("hw-scale-toggle-wrap");
    const desc = $("hw-scale-desc");
    if (!cb || !wrap || !desc) return;

    const activeOpts = getActiveOptions();
    const vendor = getEncoderVendor(activeOpts.encoder);
    const hwScaleMap = (state.hardware && state.hardware.hw_scale) || {};

    if (vendor === "cpu") {
      cb.disabled = true;
      cb.checked = false;
      wrap.classList.add("disabled");
      desc.textContent = "当前为 CPU 软编，将使用软件解码与 Lanczos 缩放";
      return;
    }

    const cap = hwScaleMap[vendor];
    if (cap && cap.available) {
      cb.disabled = false;
      cb.checked = activeOpts.enable_hw_scale !== false;
      wrap.classList.remove("disabled");
      desc.textContent = `本机支持 ${cap.hwaccel} 硬件解码直通与 ${cap.filter} 零拷贝缩放，异常片源自动回退软解`;
    } else {
      cb.disabled = true;
      cb.checked = false;
      wrap.classList.add("disabled");
      const reason = (cap && cap.error) || "当前显卡驱动或 FFmpeg 未支持该硬件管线";
      desc.textContent = `不可用：${reason}（将自动走软件解码/缩放）`;
    }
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

  // ==================== 队列渲染 ====================
  function renderQueue() {
    const listEl = $("queue-list");
    const emptyEl = $("queue-empty");
    const countEl = $("queue-count");

    countEl.textContent = String(state.tasks.length);
    $("btn-start-queue").classList.toggle("hidden", state.queueRunning);
    $("btn-abort-all").classList.toggle("hidden", !state.queueRunning);

    const concSel = $("concurrency-select");
    if (concSel) {
      concSel.value = state.options.concurrency_mode || "auto";
      concSel.disabled = state.queueRunning;
    }

    const hasPending = state.tasks.some((t) => t.status === "pending");
    $("btn-start-queue").disabled = !hasPending;

    if (state.tasks.length === 0) {
      emptyEl.classList.remove("hidden");
      listEl.classList.add("hidden");
      listEl.innerHTML = "";
      state.selectedTaskId = null;
      return;
    }

    emptyEl.classList.add("hidden");
    listEl.classList.remove("hidden");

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
          } else if (t.error_pct != null) {
            deltaTag = ` (${t.error_pct > 0 ? "+" : ""}${t.error_pct.toFixed(2)}%)`;
          } else if (t.size_change_pct != null && t.size_change_pct < 0) {
            deltaTag = `（节省 ${Math.abs(t.size_change_pct).toFixed(1)}%）`;
          }
          resultBlock = `
            <div class="task-result-row">
              <span class="result-size ${isInflated ? "result-size-warn" : ""}">压制后 ${formatSize(t.output_size_mb)}${deltaTag}</span>
              <span class="meta-chip-subtle">耗时 ${t.elapsed_sec.toFixed(1)}s · 均速 ${t.avg_speed.toFixed(2)}x</span>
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
            <button type="button" class="icon-btn" data-action="cancel" data-id="${t.id}" title="取消当前任务">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
            </button>`);
        }
        if (t.status === "done" && t.output_path && !t.output_deleted) {
          actionButtons.push(`
            <button type="button" class="icon-btn" data-action="reveal" data-path="${escapeHtml(t.output_path)}" title="打开输出位置">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/></svg>
            </button>`);
        }
        if (isInflated && t.output_path && !t.output_deleted) {
          actionButtons.push(`
            <button type="button" class="icon-btn icon-btn-warn" data-action="delete_output" data-id="${t.id}" title="将膨胀输出文件移入回收站">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>
            </button>`);
        }
        if (t.status === "error" || t.status === "cancelled" || t.status === "done") {
          actionButtons.push(`
            <button type="button" class="icon-btn" data-action="retry" data-id="${t.id}" title="重新加入排队">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>
            </button>`);
        }
        if (t.status !== "running") {
          actionButtons.push(`
            <button type="button" class="icon-btn" data-action="remove" data-id="${t.id}" title="移出队列">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 6 6 18M6 6l12 12"/></svg>
            </button>`);
        }

        const scalePill =
          t.scale_mode === "hardware"
            ? `<span class="scale-badge scale-badge-hw">硬件缩放</span>`
            : t.scale_mode === "hw_decode"
            ? `<span class="scale-badge scale-badge-hw">硬件直通</span>`
            : t.scale_mode === "software"
            ? `<span class="scale-badge ${t.fallback_notice ? "scale-badge-fallback" : "scale-badge-sw"}">${t.fallback_notice ? "回退软缩" : "软件缩放"}</span>`
            : t.fallback_notice
            ? `<span class="scale-badge scale-badge-fallback">回退软解</span>`
            : "";

        const customBadge = t.custom_options
          ? `<span class="scale-badge scale-badge-custom">已单独设置</span>`
          : "";

        const inflateBadge = isInflated
          ? `<span class="scale-badge scale-badge-warn">${t.output_deleted ? "已清理" : "体积增大"}</span>`
          : "";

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

        return `
          <div class="task-card ${selectedClass}" data-task-id="${t.id}">
            <div class="task-top">
              <div class="task-name">${escapeHtml(m.filename)}</div>
              <div class="task-actions-inline">
                ${customBadge}
                ${scalePill}
                ${inflateBadge}
                <span class="status-pill status-${t.status}">${statusLabel(t.status)}</span>
                ${actionButtons.join("")}
              </div>
            </div>
            <div class="task-meta">
              <span>原体积 ${formatSize(m.file_size_mb)}</span>
              <span>时长 ${formatDuration(m.duration_sec)}</span>
              <span>${m.display_width || m.width}×${m.display_height || m.height} · ${m.fps ? m.fps.toFixed(0) : "--"}fps · ${(m.video_codec || "").toUpperCase()}</span>
              <span>音频 ${audioTxt}</span>
            </div>
            ${customSummary}
            ${fallbackBanner}
            ${
              showProgress
                ? `
              <div class="task-progress-wrap" data-progress-id="${t.id}">
                <div class="progress-track">
                  <div class="progress-fill ${fillClass}" style="width:${pct.toFixed(1)}%"></div>
                </div>
                <div class="progress-stats">
                  <span class="js-pct">${pct.toFixed(1)}% · 倍速 ${(t.speed || 0).toFixed(2)}x</span>
                  <span class="js-eta ${isRunningOverSize ? "is-over-size" : ""}">ETA ${etaStr} · 已生成 ${formatSize(curSizeMb)}${isRunningOverSize ? "（已超原体积）" : ""}</span>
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

  // 局部更新单个运行中任务的进度条（避免 300ms 频繁重建 DOM）
  function patchTaskProgress(p) {
    const task = state.tasks.find((t) => t.id === p.task_id);
    if (task) {
      task.percent = p.percent;
      task.speed = p.speed;
      task.eta_sec = p.eta_sec;
      task.current_size_mb = p.current_size_mb;
    }
    const wrap = document.querySelector(`[data-progress-id="${p.task_id}"]`);
    if (!wrap) return;
    const fill = wrap.querySelector(".progress-fill");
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

  // ==================== 表单同步与实时码率预览 ====================
  function syncFormFromOptions() {
    const o = getActiveOptions();
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === o.mode);
    });
    $("panel-target-size").classList.toggle("hidden", o.mode !== "target_size");
    $("panel-quality").classList.toggle("hidden", o.mode !== "quality");

    $("target-value-input").value = o.target_value;
    document.querySelectorAll(".unit-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.unit === o.target_unit);
    });

    $("quality-range").value = o.quality;
    renderQualityBadge(Number(o.quality));

    const presetKey = ENCODING_PRESET_LABELS[o.encoding_preset] ? o.encoding_preset : "balanced";
    const presetIdx = Math.max(0, ENCODING_PRESET_KEYS.indexOf(presetKey));
    $("encoding-preset-range").value = String(presetIdx);
    renderEncodingPreset(presetKey);

    const rateKey = RATE_CONTROL_LABELS[o.rate_control] ? o.rate_control : "abr_1pass";
    $("rate-control-select").value = rateKey;
    $("rate-control-badge").textContent = RATE_CONTROL_LABELS[rateKey];
    $("rate-control-hint").textContent = RATE_CONTROL_HINTS[rateKey];

    $("resolution-select").value = o.resolution || "original";
    $("fps-select").value = o.max_fps ? String(o.max_fps) : "original";
    $("audio-select").value = o.audio_mode || "smart";
    $("container-select").value = o.output_ext === ".mkv" ? ".mkv" : ".mp4";
    $("output-dir-input").value = o.output_dir || "";
    const concSel = $("concurrency-select");
    if (concSel) concSel.value = state.options.concurrency_mode || "auto";
    // 切换任务/范围时回到默认折叠，仅当该任务已有手工选定 CPU 才展开
    state.affinityManualOpen = false;
    updateHwScaleControl();
    renderScopeBar();
  }

  function schedulePreview() {
    clearTimeout(state.previewTimer);
    state.previewTimer = setTimeout(refreshPreview, 100);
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

  function renderPlanPreview(plan) {
    $("preview-target-tag").textContent = plan.is_sample
      ? "预览基准：1小时 10GB 样本"
      : `预览基准：${plan.task_filename}`;

    const src = plan.source || {};
    const proj = plan.projected || {};

    // 表头：时长与容器格式
    $("cmp-duration").textContent = formatDuration(src.duration_sec || plan.duration_sec);
    $("cmp-src-container").textContent = src.container || "MP4";
    if (proj.output_ext) {
      $("container-select").value = proj.output_ext;
    }

    // 1. 文件体积
    $("cmp-src-size").textContent = formatSize(src.file_size_mb ?? plan.source_size_mb);
    const outSizeEl = $("cmp-out-size");
    const deltaEl = $("cmp-size-delta");
    if (plan.mode === "target_size") {
      if (proj.target_size_mb != null && proj.target_size_mb > 0) {
        outSizeEl.textContent = formatSize(proj.target_size_mb);
        outSizeEl.className = "cmp-val-accent";
        if (proj.size_change_pct != null) {
          const pct = proj.size_change_pct;
          deltaEl.textContent = pct < 0 ? `节省 ${Math.abs(pct).toFixed(0)}%` : `+${pct.toFixed(0)}%`;
          deltaEl.className = `delta-chip ${pct < 0 ? "delta-chip-good" : "delta-chip-warn"}`;
        } else {
          deltaEl.className = "delta-chip hidden";
        }
      } else {
        outSizeEl.textContent = "无效体积";
        outSizeEl.className = "cmp-val-accent cmp-val-err";
        deltaEl.className = "delta-chip hidden";
      }
    } else {
      outSizeEl.textContent = `动态体积 (Q${proj.quality ?? state.options.quality})`;
      outSizeEl.className = "cmp-val";
      deltaEl.className = "delta-chip hidden";
    }

    // 2. 视频编码与管线
    $("cmp-src-codec").textContent = src.video_codec || "--";
    $("cmp-out-codec").textContent = proj.video_codec || "--";
    $("cmp-out-encoder").textContent = proj.encoder || plan.encoder || "--";
    const pipePill = $("cmp-out-pipeline");
    if (plan.scale_mode === "hardware") {
      pipePill.textContent = "硬件缩放";
      pipePill.className = "mini-pill mini-pill-hw";
    } else if (plan.scale_mode === "hw_decode") {
      pipePill.textContent = "硬件直通";
      pipePill.className = "mini-pill mini-pill-hw";
    } else if (plan.scale_mode === "software") {
      pipePill.textContent = "软缩";
      pipePill.className = "mini-pill mini-pill-sw";
    } else {
      pipePill.className = "mini-pill hidden";
      pipePill.textContent = "";
    }

    const bfPill = $("cmp-out-bframe");
    if (bfPill) {
      if (plan.av1_bframes_enabled) {
        bfPill.textContent = "AV1 B帧";
        bfPill.className = "mini-pill mini-pill-bf";
      } else {
        bfPill.className = "mini-pill hidden";
        bfPill.textContent = "";
      }
    }

    const avxPill = $("cmp-out-avx512");
    if (avxPill) {
      if (plan.avx512_enabled) {
        avxPill.textContent = "AVX-512";
        avxPill.className = "mini-pill mini-pill-avx512";
      } else {
        avxPill.className = "mini-pill hidden";
        avxPill.textContent = "";
      }
    }

    const affinityPill = $("cmp-out-affinity");
    if (affinityPill) {
      const affinityCpus = proj.affinity_cpus || [];
      if (affinityCpus.length > 0) {
        affinityPill.textContent = `亲和性 ${formatCpuList(affinityCpus)}`;
        affinityPill.className = "mini-pill mini-pill-affinity";
      } else {
        affinityPill.className = "mini-pill hidden";
        affinityPill.textContent = "";
      }
    }

    // 3. 分辨率
    const srcW = src.width || 0;
    const srcH = src.height || 0;
    const outW = proj.width || srcW;
    const outH = proj.height || srcH;
    $("cmp-src-res").textContent = srcW && srcH ? `${srcW}×${srcH}` : "--";
    const outResEl = $("cmp-out-res");
    const resChanged = srcW && srcH && (outW !== srcW || outH !== srcH);
    const activeOpts = getActiveOptions();
    const resLimited = activeOpts.resolution && activeOpts.resolution !== "original";
    outResEl.textContent = outW && outH
      ? (resChanged ? `缩放至 ${outW}×${outH}` : resLimited ? `保持 ${outW}×${outH}（只降不升）` : `保持 ${outW}×${outH}`)
      : "--";
    outResEl.className = `cmp-sub${resChanged ? " changed" : ""}`;

    // 4. 帧率
    const srcFps = src.fps || 0;
    const outFps = proj.fps || srcFps;
    $("cmp-src-fps").textContent = formatFps(srcFps);
    const outFpsEl = $("cmp-out-fps");
    const fpsChanged = srcFps > 0 && outFps > 0 && Math.abs(outFps - srcFps) >= 0.5;
    const fpsLimited = activeOpts.max_fps && activeOpts.max_fps !== "original";
    outFpsEl.textContent = outFps > 0
      ? (fpsChanged ? `降至 ${formatFps(outFps)}` : fpsLimited ? `保持 ${formatFps(outFps)}（只降不升）` : `保持 ${formatFps(outFps)}`)
      : "--";
    outFpsEl.className = `cmp-sub${fpsChanged ? " changed" : ""}`;

    // 5. 视频码率
    $("cmp-src-bitrate").textContent = formatBitrate(src.video_bitrate_kbps);
    const outBrEl = $("cmp-out-bitrate");
    const outBrSubEl = $("cmp-bitrate-sub");
    if (plan.mode === "target_size") {
      if (plan.target_video_kbps != null && plan.target_video_kbps > 0) {
        outBrEl.textContent = formatBitrate(plan.target_video_kbps);
        outBrSubEl.textContent = `${plan.target_video_kbps} kbps`;
        if (plan.target_video_kbps < 500) {
          outBrEl.className = "cmp-val-accent cmp-val-warn";
          $("calc-hint").textContent = "视频码率偏低（<500 kbps），建议增大目标体积或下调输出分辨率。";
        } else if (plan.target_video_kbps < 2500) {
          outBrEl.className = "cmp-val-accent";
          $("calc-hint").textContent = "偏紧凑码率，适合 720p/1080p 常规画面。";
        } else {
          outBrEl.className = "cmp-val-accent";
          $("calc-hint").textContent = `码率充裕，${proj.video_codec || "硬件"} 压制可保持良好观感。`;
        }
      } else {
        outBrEl.textContent = "无效码率";
        outBrEl.className = "cmp-val-accent cmp-val-err";
        outBrSubEl.textContent = "请调大目标体积";
        $("calc-hint").textContent = "目标体积过小，扣除音频后无可用视频码率。";
      }
    } else {
      outBrEl.textContent = `动态码率 (Q${proj.quality ?? state.options.quality})`;
      outBrEl.className = "cmp-val";
      outBrSubEl.textContent = "由画面复杂度自适应分配";
      const isModernCodec = proj.video_codec === "HEVC" || proj.video_codec === "AV1";
      $("calc-hint").textContent = isModernCodec
        ? "画质优先模式下体积随画面复杂度浮动（当前编码器常用区间 Q22~28，过低易反增体积）。"
        : "画质优先模式下体积随画面复杂度浮动（当前编码器常用区间 Q18~24，过低易反增体积）。";
    }

    // 6. 音频
    $("cmp-src-audio").textContent = src.audio_summary || "--";
    const outAudioEl = $("cmp-out-audio");
    outAudioEl.textContent = formatAudioStrategyLabel(plan.audio_strategy);
    const audioChanged = Boolean(plan.audio_strategy && plan.audio_strategy.includes("transcode"));
    outAudioEl.className = `cmp-sub${audioChanged ? " changed" : ""}`;

    const alertsEl = $("plan-alerts");
    const items = [];
    (plan.errors || []).forEach((e) => {
      items.push(`<div class="alert-item alert-error">${escapeHtml(e)}</div>`);
    });
    (plan.warnings || []).forEach((w) => {
      items.push(`<div class="alert-item alert-warning">${escapeHtml(w)}</div>`);
    });
    if (items.length > 0) {
      alertsEl.innerHTML = items.join("");
      alertsEl.classList.remove("hidden");
    } else {
      alertsEl.innerHTML = "";
      alertsEl.classList.add("hidden");
    }

    state.lastAutoCommand = plan.command_preview || "";
    if (!state.manualCmdEnabled) {
      $("cmd-textarea").value = state.lastAutoCommand;
    }

    const scaleBadge = $("cmd-scale-badge");
    if (scaleBadge) {
      if (plan.scale_mode === "hardware") {
        const resTxt = plan.target_resolution ? ` → ${plan.target_resolution[0]}×${plan.target_resolution[1]}` : "";
        scaleBadge.textContent = `硬件缩放 (${plan.scale_filter.split("=")[0]})${resTxt}`;
        scaleBadge.className = "scale-badge scale-badge-hw";
      } else if (plan.scale_mode === "hw_decode") {
        scaleBadge.textContent = `全硬件零拷贝直通 (${plan.scale_filter || "hwaccel"})`;
        scaleBadge.className = "scale-badge scale-badge-hw";
      } else if (plan.scale_mode === "software") {
        const resTxt = plan.target_resolution ? ` → ${plan.target_resolution[0]}×${plan.target_resolution[1]}` : "";
        scaleBadge.textContent = `软件缩放 (lanczos)${resTxt}`;
        scaleBadge.className = "scale-badge scale-badge-sw";
      } else {
        scaleBadge.className = "scale-badge hidden";
        scaleBadge.textContent = "";
      }
    }

    const bfBadge = $("cmd-bframe-badge");
    if (bfBadge) {
      const isAv1Target = plan.encoder === "av1_amf" || plan.encoder === "av1_nvenc";
      if (plan.av1_bframes_enabled) {
        bfBadge.textContent = "AV1 B帧 已启用";
        bfBadge.className = "scale-badge scale-badge-bf";
      } else if (isAv1Target) {
        bfBadge.textContent = "AV1 B帧 未启用";
        bfBadge.className = "scale-badge scale-badge-sw";
      } else {
        bfBadge.className = "scale-badge hidden";
        bfBadge.textContent = "";
      }
    }

    const avxBadge = $("cmd-avx512-badge");
    if (avxBadge) {
      const isCpuTarget = plan.vendor === "cpu";
      if (plan.avx512_enabled) {
        avxBadge.textContent = "AVX-512 已启用";
        avxBadge.className = "scale-badge scale-badge-avx512";
      } else if (isCpuTarget && plan.cpu_avx512) {
        avxBadge.textContent = "AVX-512 未启用";
        avxBadge.className = "scale-badge scale-badge-sw";
      } else {
        avxBadge.className = "scale-badge hidden";
        avxBadge.textContent = "";
      }
    }

    const affinityBadge = $("cmd-affinity-badge");
    if (affinityBadge) {
      const affinityCpus = proj.affinity_cpus || [];
      if (affinityCpus.length > 0) {
        affinityBadge.textContent = `CPU 亲和性：${formatCpuList(affinityCpus)}（进程级）`;
        affinityBadge.className = "scale-badge scale-badge-affinity";
      } else if (plan.vendor === "cpu") {
        affinityBadge.textContent = "CPU 亲和性：自动";
        affinityBadge.className = "scale-badge scale-badge-sw";
      } else {
        affinityBadge.className = "scale-badge hidden";
        affinityBadge.textContent = "";
      }
    }
  }

  // ==================== 后端主动推送事件 ====================
  window.__onBackendEvent = function (event, payload) {
    if (event === "queue_updated") {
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
      showToast(payload.aborted ? "已中止所有压制任务" : "队列压制已全部完成", payload.aborted ? "info" : "success");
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
      if (payload.app_info) {
        state.appInfo = payload.app_info;
      }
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
      if (payload.ffmpeg_info) {
        state.ffmpegInfo = payload.ffmpeg_info;
      }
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
    }
  };

  window.__setDropOverlay = function (active) {
    $("drop-overlay").classList.toggle("hidden", !active);
  };

  // ==================== 事件绑定 ====================
  function bindEvents() {
    // 编码器切换
    $("encoder-select").addEventListener("change", (e) => {
      state.options.encoder = e.target.value;
      updateCodecPills();
      updateHwScaleControl();
      schedulePreview();
    });

    // 编码格式快捷胶囊（自动挑选该格式下优先级最高的可用编码器）
    document.querySelectorAll(".codec-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const codec = btn.dataset.codec;
        const details = (state.hardware && state.hardware.details) || [];
        const match = details.find((d) => d.codec === codec && d.available);
        if (match) {
          state.options.encoder = match.encoder;
          $("encoder-select").value = match.encoder;
          updateCodecPills();
          updateHwScaleControl();
          schedulePreview();
        }
      });
    });

    // 重新检测硬件
    $("btn-redetect").addEventListener("click", async () => {
      const btn = $("btn-redetect");
      btn.disabled = true;
      btn.querySelector("span").textContent = "检测中...";
      try {
        const hw = await getApi().redetect_hardware();
        state.hardware = hw;
        state.options.encoder = hw.recommended_encoder;
        renderHardware();
        schedulePreview();
        showToast(`硬件自检完成（耗时 ${hw.probe_duration_sec.toFixed(2)}s），推荐 ${hw.recommended_encoder}`, "success");
      } catch (err) {
        showToast(`硬件自检失败: ${err}`, "error");
      } finally {
        btn.disabled = false;
        btn.querySelector("span").textContent = "重新检测";
      }
    });

    // 添加文件
    const pickFilesHandler = async () => {
      try {
        await getApi().pick_files();
      } catch (err) {
        showToast(`打开文件失败: ${err}`, "error");
      }
    };
    $("btn-add-files").addEventListener("click", pickFilesHandler);
    $("empty-drop-trigger").addEventListener("click", pickFilesHandler);

    // 清空已完成
    $("btn-clear-finished").addEventListener("click", async () => {
      await getApi().clear_finished();
    });

    // 并发数切换（立即持久化）
    const concSelect = $("concurrency-select");
    if (concSelect) {
      concSelect.addEventListener("change", async (e) => {
        const val = e.target.value || "auto";
        state.options.concurrency_mode = val;
        try {
          await getApi().save_concurrency_mode(val);
        } catch (err) {
          console.error("save_concurrency_mode error:", err);
        }
      });
    }

    // 开始压制 / 全部中止
    $("btn-start-queue").addEventListener("click", async () => {
      await flushPendingTaskSync();
      const customCmd = state.manualCmdEnabled ? $("cmd-textarea").value.trim() : null;
      const res = await getApi().start_queue(state.options, customCmd, state.selectedTaskId);
      if (res && !res.ok && res.error) {
        showToast(res.error, "error");
      }
    });

    // 作用范围切换（应用到全部 vs 仅当前视频）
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

    // 恢复当前视频为全局默认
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

    // 将当前参数设为全局默认，并覆盖所有非运行中任务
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

    // 模式切换 Tab
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        updateActiveOption({ mode: btn.dataset.mode }, { rerenderQueue: true });
        syncFormFromOptions();
      });
    });

    // 目标体积输入与单位切换
    $("target-value-input").addEventListener("input", (e) => {
      const val = parseFloat(e.target.value);
      updateActiveOption({ target_value: isNaN(val) ? 0 : val });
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

    // 预设体积按钮
    document.querySelectorAll(".preset-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        updateActiveOption(
          { target_value: Number(btn.dataset.val), target_unit: btn.dataset.unit },
          { rerenderQueue: true }
        );
        syncFormFromOptions();
      });
    });

    // 画质滑块
    $("quality-range").addEventListener("input", (e) => {
      const q = Number(e.target.value);
      renderQualityBadge(q);
      updateActiveOption({ quality: q });
    });

    // 压制速度 / 画质精细度滑块（目标体积模式）
    $("encoding-preset-range").addEventListener("input", (e) => {
      const idx = Number(e.target.value);
      const key = ENCODING_PRESET_KEYS[idx] || "balanced";
      renderEncodingPreset(key);
      updateActiveOption({ encoding_preset: key }, { rerenderQueue: true });
    });

    // 码率控制模式（仅目标体积 + CPU 软编可见）
    $("rate-control-select").addEventListener("change", (e) => {
      const key = RATE_CONTROL_LABELS[e.target.value] ? e.target.value : "abr_1pass";
      $("rate-control-badge").textContent = RATE_CONTROL_LABELS[key];
      $("rate-control-hint").textContent = RATE_CONTROL_HINTS[key];
      updateActiveOption({ rate_control: key }, { rerenderQueue: true });
    });

    // 恢复全局默认偏好（保留硬件缓存，不影响队列任务）
    $("btn-reset-prefs").addEventListener("click", async () => {
      await flushPendingTaskSync();
      const res = await getApi().reset_preferences();
      if (res && res.ok && res.preferences) {
        Object.assign(state.options, res.preferences);
        state.editScope = "global";
        renderQueue();
        syncFormFromOptions();
        schedulePreview();
        showToast("已恢复默认偏好设置", "success");
      } else {
        showToast("恢复默认偏好失败", "error");
      }
    });

    // 高级选项与对照表内联设置
    $("resolution-select").addEventListener("change", (e) => {
      updateActiveOption({ resolution: e.target.value }, { rerenderQueue: true });
    });

    $("fps-select").addEventListener("change", (e) => {
      updateActiveOption({ max_fps: e.target.value }, { rerenderQueue: true });
    });

    $("audio-select").addEventListener("change", (e) => {
      updateActiveOption({ audio_mode: e.target.value }, { rerenderQueue: true });
    });

    $("container-select").addEventListener("change", (e) => {
      updateActiveOption({ output_ext: e.target.value }, { rerenderQueue: true });
    });

    $("hw-scale-checkbox").addEventListener("change", (e) => {
      updateActiveOption({ enable_hw_scale: Boolean(e.target.checked) });
    });

    $("avx512-checkbox").addEventListener("change", (e) => {
      updateActiveOption({ enable_avx512: Boolean(e.target.checked) }, { rerenderQueue: true });
    });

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

    $("btn-pick-dir").addEventListener("click", async () => {
      const res = await getApi().pick_output_dir();
      if (res && res.path) {
        updateActiveOption({ output_dir: res.path }, { rerenderQueue: true });
        $("output-dir-input").value = res.path;
      }
    });

    $("btn-reset-dir").addEventListener("click", () => {
      updateActiveOption({ output_dir: "" }, { rerenderQueue: true });
      $("output-dir-input").value = "";
    });

    // 命令行折叠抽屉
    $("cmd-bar-toggle").addEventListener("click", () => {
      const drawer = $("cmd-drawer");
      const body = $("cmd-body");
      const willOpen = body.classList.contains("hidden");
      body.classList.toggle("hidden", !willOpen);
      drawer.classList.toggle("open", willOpen);
    });

    // 手动微调命令开关
    $("toggle-manual-cmd").addEventListener("change", (e) => {
      state.manualCmdEnabled = e.target.checked;
      const ta = $("cmd-textarea");
      ta.readOnly = !state.manualCmdEnabled;
      $("manual-cmd-badge").classList.toggle("hidden", !state.manualCmdEnabled);
      $("btn-reset-cmd").classList.toggle("hidden", !state.manualCmdEnabled);
      if (state.manualCmdEnabled) {
        $("cmd-body").classList.remove("hidden");
        $("cmd-drawer").classList.add("open");
        ta.focus();
      } else {
        ta.value = state.lastAutoCommand;
      }
    });

    $("btn-reset-cmd").addEventListener("click", () => {
      $("cmd-textarea").value = state.lastAutoCommand;
      showToast("已恢复自动生成的 FFmpeg 命令");
    });

    // 复制命令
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

    // FFmpeg 版本与更新管理弹窗
    $("btn-ffmpeg-modal").addEventListener("click", openFfmpegModal);
    $("btn-close-ffmpeg-modal").addEventListener("click", closeFfmpegModal);
    $("ffmpeg-modal").addEventListener("click", (e) => {
      if (e.target === $("ffmpeg-modal")) closeFfmpegModal();
    });

    // 应用版本与自动更新弹窗
    $("btn-app-update-modal").addEventListener("click", openAppUpdateModal);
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

    $("btn-app-check").addEventListener("click", async () => {
      const btn = $("btn-app-check");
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
              const pkgDesc = res.is_lightweight ? "轻量更新包（保留本地 FFmpeg）" : "完整便携包（保留 config.json 与 FFmpeg）";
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
    });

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

    // 删除膨胀输出文件确认弹窗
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

    $("btn-ff-open-page").addEventListener("click", async () => {
      const url = (state.ffmpegInfo && state.ffmpegInfo.download_page_url) || "https://www.gyan.dev/ffmpeg/builds/";
      await getApi().open_external_url(url);
    });

    $("github-link").addEventListener("click", async (event) => {
      event.preventDefault();
      const url = "https://github.com/UFiie/ffmpeg-video-compressor";
      try {
        await getApi().open_external_url(url);
      } catch (_) {
        window.open(url, "_blank", "noopener");
      }
    });

    $("btn-ff-check").addEventListener("click", async () => {
      const btn = $("btn-ff-check");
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
    });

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
      state.ffmpegInfo = init.ffmpeg_info || null;
      state.appInfo = init.app_info || null;
      state.tasks = init.tasks || [];
      state.queueRunning = Boolean(init.queue_running);
      if (init.preferences) {
        Object.assign(state.options, init.preferences);
      }
      renderHardware();
      renderFfmpegBadge();
      renderAppVersionBadge();
      syncFormFromOptions();
      renderQueue();
      await refreshPreview();

      if (init.update_notice) {
        if (init.update_notice.type === "success") {
          const toTag = init.update_notice.to_version || (state.appInfo && state.appInfo.current_tag) || "";
          showToast(`应用已成功更新至 ${toTag}`, "success");
        } else if (init.update_notice.type === "error") {
          state.appLastNoticeError = init.update_notice.message || "上次应用更新失败，已回滚至原版本。";
          showToast("上次应用更新失败，已回滚至原版本（点击顶部版本号查看详情）", "error");
        }
      }
    } catch (err) {
      showToast(`初始化失败: ${err}`, "error");
    }
  }

  window.addEventListener("pywebviewready", bootstrap);
})();
