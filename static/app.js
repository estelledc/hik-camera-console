(() => {
  const _elCache = Object.create(null);
  const $ = (id) => _elCache[id] || (_elCache[id] = document.getElementById(id));
  const setText = (el, val) => {
    const s = String(val);
    if (el && el.textContent !== s) el.textContent = s;
  };

  const IMAGE_SLIDERS = [
    ["imgBrightness", "imgBrightnessVal", "brightness"],
    ["imgContrast", "imgContrastVal", "contrast"],
    ["imgSaturation", "imgSaturationVal", "saturation"],
    ["imgSharpness", "imgSharpnessVal", "sharpness"],
    ["imgNoise", "imgNoiseVal", "noise_level"],
    ["imgExposure", "imgExposureVal", "exposure_level"],
  ];

  const KEY_MAP = {
    ArrowUp: [0, 1, 0], KeyW: [0, 1, 0],
    ArrowDown: [0, -1, 0], KeyS: [0, -1, 0],
    ArrowLeft: [-1, 0, 0], KeyA: [-1, 0, 0],
    ArrowRight: [1, 0, 0], KeyD: [1, 0, 0],
    Equal: [0, 0, 1], NumpadAdd: [0, 0, 1], KeyE: [0, 0, 1],
    Minus: [0, 0, -1], NumpadSubtract: [0, 0, -1], KeyQ: [0, 0, -1],
  };

  const state = {
    mode: "hold", // hold | step
    speed: 35,
    moving: false,
    ptz: { azimuth_deg: 0, elevation_deg: 0, zoom_x: 1 },
    caps: {
      pan_min: 0,
      pan_max: 3600,
      tilt_min: 0,
      tilt_max: 900,
      zoom_min: 10,
      zoom_max: 40,
      max_preset_num: 300,
      special_preset_ids: [],
    },
    activeKey: null,
    activeKeyMode: null,
    pollTimer: null,
    pollInFlight: false,
    reconnectTimer: null,
    lastAutoReconnect: 0,
    capsLoaded: false,
    infoLoaded: false,
    presetsLoaded: false,
    configured: true,
    serverOnline: true,
    cameraOnline: false,
    autoSwitchedToSetup: false,
    box3dMode: false,
    recording: false,
    timelapseRunning: false,
    alertsRunning: false,
    alertsPollCounter: 0,
    lastAlertId: 0,
    alertsInitialized: false,
    listening: false,
    talking: false,
    audioStatus: null,
    talkStatus: null,
    talkCtx: null,
    talkStream: null,
    talkProc: null,
    talkSampleBuf: [],
    talkSendInFlight: false,
    talkQueue: [],
    zonesLoaded: false,
    zones: { line: null, field: null, motion: null },
    zoneDrawMode: false,
    zoneDraftLine: null,
    zoneDraftField: null,
    zoneDraftMotion: null,
    zoneClickPts: [],
    mediaCache: { recordings: [], captures: [], recordings_bytes: 0, captures_bytes: 0 },
  };

  function getRenderedVideoRect(containerRect) {
    const imgEl = $("liveImg");
    const nw = imgEl ? (imgEl.naturalWidth || 0) : 0;
    const nh = imgEl ? (imgEl.naturalHeight || 0) : 0;
    const cw = containerRect.width;
    const ch = containerRect.height;
    if (!nw || !nh || !cw || !ch) {
      return { left: 0, top: 0, width: cw, height: ch };
    }
    const imgAspect = nw / nh;
    const boxAspect = cw / ch;
    if (imgAspect > boxAspect) {
      const h = cw / imgAspect;
      return { left: 0, top: (ch - h) / 2, width: cw, height: h };
    }
    const w = ch * imgAspect;
    return { left: (cw - w) / 2, top: 0, width: w, height: ch };
  }

  const ALAW_LUT = (() => {
    const lut = new Uint8Array(8192);
    const segEnd = [0x1f, 0x3f, 0x7f, 0xff, 0x1ff, 0x3ff, 0x7ff, 0xfff];
    for (let idx = 0; idx < 8192; idx++) {
      let pcm = idx - 4096;
      let mask;
      if (pcm >= 0) {
        mask = 0xd5;
      } else {
        mask = 0x55;
        pcm = -pcm - 1;
      }
      let seg = 8;
      for (let s = 0; s < 8; s++) {
        if (pcm <= segEnd[s]) {
          seg = s;
          break;
        }
      }
      if (seg >= 8) {
        lut[idx] = 0x7f ^ mask;
      } else {
        let aval = seg << 4;
        aval |= seg < 2 ? (pcm >> 1) & 0x0f : (pcm >> seg) & 0x0f;
        lut[idx] = aval ^ mask;
      }
    }
    return lut;
  })();

  function float32ToAlaw(samples, srcRate) {
    const dstRate = 8000;
    const ratio = srcRate / dstRate;
    const outLen = Math.floor(samples.length / ratio);
    const out = new Uint8Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const start = Math.floor(i * ratio);
      const end = Math.min(samples.length, Math.max(start + 1, Math.floor((i + 1) * ratio)));
      let sum = 0;
      for (let j = start; j < end; j++) sum += samples[j];
      let f = sum / (end - start);
      if (f > 1) f = 1;
      else if (f < -1) f = -1;
      const pcm = Math.round(f < 0 ? f * 32768 : f * 32767);
      out[i] = ALAW_LUT[(pcm >> 3) + 4096];
    }
    return out;
  }

  function toast(msg, kind = "") {
    const el = document.createElement("div");
    el.className = "toast" + (kind ? " " + kind : "");
    el.textContent = msg;
    $("toastWrap").appendChild(el);
    setTimeout(() => el.remove(), 3400);
  }

  function escapeHtml(str) {
    return String(str).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      cache: "no-store",
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  async function withBusy(btn, fn) {
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    try {
      await fn();
    } finally {
      btn.disabled = false;
    }
  }

  function formatUptime(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return "--";
    const s = Math.max(0, Math.floor(Number(sec)));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    return (d ? `${d}天 ` : "") + `${h}时 ${m}分 ${s % 60}秒`;
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function formatDuration(sec) {
    const s = Math.max(0, Math.floor(Number(sec || 0)));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function switchTab(target) {
    document.querySelectorAll(".side-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === target);
    });
    document.querySelectorAll(".tab-pane").forEach((p) => {
      p.classList.toggle("active", p.id === `pane-${target}`);
    });
    if (target === "media") {
      loadMedia();
    } else if (target === "image") {
      if (!state.capsLoaded && state.configured) loadCapabilitiesOverview();
      if (state.configured) loadStreamVideo({ silent: true });
    } else if (target === "advanced") {
      if (!state.capsLoaded && state.configured) loadCapabilitiesOverview();
      if (!state.zonesLoaded && state.configured) loadSmartZones({ silent: true });
    } else if (target !== "ptz" && !state.capsLoaded && state.configured) {
      loadCapabilitiesOverview();
    }
  }

  function renderChips(el, onList, offList) {
    el.innerHTML = "";
    (onList || []).forEach((name) => {
      const c = document.createElement("span");
      c.className = "cap-chip on";
      c.textContent = "✓ " + name.replace(/^isSupport/, "");
      el.appendChild(c);
    });
    (offList || []).forEach((name) => {
      const c = document.createElement("span");
      c.className = "cap-chip off";
      c.textContent = "× " + name.replace(/^isSupport/, "");
      el.appendChild(c);
    });
  }

  // ------------------------------------------------------------------
  // Stream & Status UI
  // ------------------------------------------------------------------

  function refreshMjpegImg() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }
    $("liveImg").src = `/stream.mjpg?t=${Date.now()}`;
  }

  function scheduleMjpegReconnect(delayMs = 1500) {
    if (document.hidden || state.reconnectTimer) return;
    state.reconnectTimer = setTimeout(() => {
      state.reconnectTimer = null;
      if (!document.hidden) refreshMjpegImg();
    }, delayMs);
  }

  function applyPtzUI(ptz) {
    if (!ptz) return;
    state.ptz = ptz;
    const az = ptz.azimuth_deg.toFixed(1);
    const el = ptz.elevation_deg.toFixed(1);
    const zm = ptz.zoom_x.toFixed(1);
    setText($("hudPose"), `P: ${az}°  T: ${el}°  Z: ${zm}×`);
    setText($("infoPose"), `${az}° / ${el}° / ${zm}×`);
    setText($("zoomReadout"), `${zm}×`);
    setText($("metaMove"), ptz.moving ? "转动中" : "静止");
  }

  function applyWorkerUI(w, ptzError = "", configured = true) {
    if (!w) return;
    const pill = $("statusPill");
    const txt = $("statusText");
    const overlay = $("streamOverlay");
    const scanBtn = $("overlayScanBtn");
    let pillClass = "status-pill";
    let showScan = false;
    let showOverlay = false;
    if (!configured || w.state === "unconfigured") {
      pillClass = "status-pill warn";
      setText(txt, "待配置");
      setText($("overlayTitle"), "尚未配置摄像头连接信息");
      setText($("overlayDetail"), "请在右侧「设备」面板扫描局域网并输入密码保存");
      showScan = true;
      showOverlay = true;
    } else if (w.state === "streaming") {
      pillClass = ptzError ? "status-pill warn" : "status-pill live";
      setText(txt, ptzError ? `画面在线 (控制异常)` : `实时 ${w.fps.toFixed(1)} FPS`);
      showOverlay = false;
      if (!document.hidden && w.viewers === 0 && Date.now() - state.lastAutoReconnect > 5000) {
        state.lastAutoReconnect = Date.now();
        refreshMjpegImg();
      }
    } else if (w.state === "connecting" || w.state === "reconnecting") {
      pillClass = ptzError ? "status-pill err" : "status-pill warn";
      setText(txt, ptzError ? "设备不可达" : (w.state === "reconnecting" ? "正在重连" : "连接中"));
      setText($("overlayTitle"), w.state === "reconnecting"
        ? "视频流断开，正在自动重连..."
        : "正在拉取 RTSP 实时画面...");
      setText($("overlayDetail"), w.error || ptzError || "建立连接通常需要 2–4 秒");
      showScan = !!ptzError;
      showOverlay = true;
    } else {
      if (ptzError) {
        pillClass = "status-pill err";
        setText(txt, "设备不可达");
        setText($("overlayTitle"), "摄像头离线或 IP 已变化");
        setText($("overlayDetail"), `${ptzError}（可前往「设备」面板扫描局域网）`);
        showScan = true;
      } else {
        setText(txt, w.state === "idle" ? "待机" : "异常");
        if (w.state === "idle") {
          setText($("overlayTitle"), "视频流已待机，正在自动重连...");
          setText($("overlayDetail"), "若画面未自动恢复，请点击右上角「重连」");
          if (!document.hidden && Date.now() - state.lastAutoReconnect > 5000) {
            state.lastAutoReconnect = Date.now();
            refreshMjpegImg();
          }
        } else {
          setText($("overlayTitle"), "视频流异常");
          setText($("overlayDetail"), w.error || "请点击右上角「重连」");
        }
      }
      showOverlay = true;
    }
    if (pill.className !== pillClass) pill.className = pillClass;
    scanBtn.classList.toggle("hidden", !showScan);
    overlay.classList.toggle("hidden", !showOverlay);
    const fpsStr = w.fps.toFixed(1);
    setText($("hudFps"), `${fpsStr} FPS`);
    const liveStreamInfo = state.streamsById && state.streamsById[w.stream_id];
    setText($("metaStream"), (liveStreamInfo && liveStreamInfo.label) || w.stream_label || w.stream_id);
    setText($("metaFps"), `${fpsStr} fps`);
    setText($("metaAge"), w.last_frame_age_ms != null ? `${w.last_frame_age_ms} ms` : "--");
    setText($("metaViewers"), String(w.viewers));
    const sel = $("streamSelect");
    if (sel.value !== w.stream_id && [...sel.options].some((o) => o.value === w.stream_id)) {
      sel.value = w.stream_id;
    }
  }

  function fillAbsoluteFromCurrent() {
    $("absAz").value = state.ptz.azimuth_deg.toFixed(1);
    $("absEl").value = state.ptz.elevation_deg.toFixed(1);
    $("absZm").value = state.ptz.zoom_x.toFixed(1);
  }

  function applyConfigForm(cfg) {
    if (!cfg) return;
    state.configured = !!cfg.configured;
    $("cfgHost").value = cfg.host || "";
    $("cfgHttpPort").value = String(cfg.http_port || 80);
    $("cfgRtspPort").value = String(cfg.rtsp_port || 554);
    $("cfgUser").value = cfg.username || "admin";
    $("cfgPass").value = "";
    $("cfgPass").placeholder = cfg.has_password ? "已保存（留空保持不变）" : "请输入摄像头密码";
    $("cfgChannel").value = String(cfg.channel || 1);
    $("cfgMac").value = cfg.mac || "";
    if (!state.configured && !state.autoSwitchedToSetup) {
      state.autoSwitchedToSetup = true;
      switchTab("system");
    }
  }

  async function loadConfig() {
    try {
      const data = await api("/api/config");
      applyConfigForm(data.config);
      return data.config;
    } catch (_) {
      return null;
    }
  }

  async function discoverCameras() {
    const box = $("discoverList");
    box.innerHTML = '<div class="note-inline">正在通过 SADP 组播与 ARP 扫描局域网...</div>';
    try {
      const data = await api("/api/discover?timeout=2.2");
      const devices = data.devices || [];
      if (!devices.length) {
        box.innerHTML = '<div class="note-inline">未发现海康设备，请确认摄像头已通电且与本机在同一局域网。</div>';
        return;
      }
      const savedMac = ($("cfgMac").value || "").toLowerCase();
      box.innerHTML = "";
      devices.forEach((d) => {
        const matched = savedMac && d.mac && d.mac.toLowerCase() === savedMac;
        const row = document.createElement("div");
        row.className = "discover-item" + (matched ? " matched" : "");
        row.innerHTML = `
          <div class="discover-info">
            <div class="discover-host">${escapeHtml(d.host)}:${escapeHtml(d.http_port || 80)}${matched ? " (原设备)" : ""}</div>
            <div class="discover-meta">${escapeHtml(d.model || "Hikvision")} · ${escapeHtml(d.mac || "--")} · ${escapeHtml(d.source || "")}</div>
          </div>
          <button type="button" class="btn btn-sm btn-primary">填入</button>
        `;
        row.querySelector("button").addEventListener("click", () => {
          $("cfgHost").value = d.host || "";
          $("cfgHttpPort").value = String(d.http_port || 80);
          if (d.mac) $("cfgMac").value = d.mac;
          toast(`已填入 ${d.host}，点击「保存配置并立即重连」生效`, "ok");
        });
        box.appendChild(row);
      });
    } catch (err) {
      box.innerHTML = "";
      toast("局域网扫描失败: " + err.message, "err");
    }
  }

  async function loadInfo({ silent = false } = {}) {
    if (!state.configured) return;
    try {
      const data = await api("/api/info");
      state.infoLoaded = true;
      state.cameraOnline = true;
      const dev = data.device || {};
      $("devTitle").textContent = `${dev.model || "海康球机"} 控制台`;
      $("devSub").textContent = `${data.host} · ${dev.firmwareVersion || ""}`;
      $("infoModel").textContent = dev.model || "--";
      $("infoFw").textContent = `${dev.firmwareVersion || ""} ${dev.firmwareReleasedDate || ""}`.trim();
      $("infoIp").textContent = `${data.host}:${data.http_port}`;
      $("infoRtsp").textContent = String(data.rtsp_port);
      if (dev.macAddress && !$("cfgMac").value) {
        $("cfgMac").value = dev.macAddress.toLowerCase();
      }
      if (data.capabilities) {
        state.caps = data.capabilities;
        $("absAz").min = String(state.caps.pan_min / 10);
        $("absAz").max = String(state.caps.pan_max / 10);
        $("absEl").min = String(state.caps.tilt_min / 10);
        $("absEl").max = String(state.caps.tilt_max / 10);
        $("absZm").min = String(state.caps.zoom_min / 10);
        $("absZm").max = String(state.caps.zoom_max / 10);
        $("presetIdInput").max = String(state.caps.max_preset_num || 300);
      }
      if (Array.isArray(data.streams) && data.streams.length) {
        updateStreamsUI(data.streams);
      }
      applyPtzUI(data.ptz);
      fillAbsoluteFromCurrent();
      applyWorkerUI(data.stream_worker, "", true);
    } catch (err) {
      state.cameraOnline = false;
      if (!silent) toast("读取设备信息失败: " + err.message, "err");
      $("statusPill").className = "status-pill err";
      $("statusText").textContent = "设备不可达";
    }
  }

  function schedulePoll(delayMs = 1500) {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    if (document.hidden) return;
    state.pollTimer = setTimeout(pollStatus, delayMs);
  }

  async function pollStatus() {
    if (state.pollInFlight) return;
    if (state.moving) {
      schedulePoll(500);
      return;
    }
    state.pollInFlight = true;
    let nextDelay = 1500;
    try {
      const data = await api("/api/status");
      const wasServerDown = !state.serverOnline;
      state.serverOnline = true;
      state.configured = data.configured !== false;
      if (!state.configured && !state.autoSwitchedToSetup) {
        state.autoSwitchedToSetup = true;
        switchTab("system");
      }
      if (data.ptz) {
        applyPtzUI(data.ptz);
        const wasOffline = !state.cameraOnline;
        state.cameraOnline = true;
        if (wasOffline || !state.infoLoaded) {
          loadInfo({ silent: true });
        }
        if (wasOffline || !state.presetsLoaded) {
          loadPresets({ silent: true });
        }
      } else {
        state.cameraOnline = false;
        nextDelay = 2500;
      }
      applyWorkerUI(data.stream_worker, data.ptz_error || "", state.configured);
      applyAudioLiveUI(data.audio_worker, data.talk);
      applyRecorderUI(data.recorder);
      applyTimelapseUI(data.timelapse);
      if (state.alertsRunning) {
        state.alertsPollCounter = (state.alertsPollCounter + 1) % 3;
        if (state.alertsPollCounter === 0) loadAlerts({ silent: true });
      }
      if (wasServerDown && state.configured) {
        refreshMjpegImg();
      }
      setText($("hudTime"), data.server_time || "--:--:--");
    } catch (_) {
      state.serverOnline = false;
      state.cameraOnline = false;
      nextDelay = 2500;
      $("statusPill").className = "status-pill err";
      $("statusText").textContent = "本地服务断开";
    } finally {
      state.pollInFlight = false;
      schedulePoll(nextDelay);
    }
  }

  // ------------------------------------------------------------------
  // Presets & PTZ
  // ------------------------------------------------------------------

  async function loadPresets({ silent = false } = {}) {
    if (!state.configured) return;
    try {
      const data = await api("/api/presets");
      state.presetsLoaded = true;
      const userBox = $("userPresetsList");
      const specBox = $("specialPresetsList");
      const users = data.user_presets || [];
      const specials = data.special_presets || [];

      if (!users.length) {
        userBox.innerHTML = '<div class="empty-note">暂无自定义预置位，调整好视角后在上方输入编号和名称即可保存。</div>';
      } else {
        userBox.innerHTML = "";
        users.forEach((p) => {
          const row = document.createElement("div");
          row.className = "preset-item";
          row.innerHTML = `
            <div class="preset-info">
              <div class="preset-name">#${p.id} ${escapeHtml(p.name)}</div>
              <div class="preset-sub">${p.azimuth_deg.toFixed(1)}° / ${p.elevation_deg.toFixed(1)}° / ${p.zoom_x.toFixed(1)}×</div>
            </div>
            <div class="preset-actions">
              <button class="btn btn-sm btn-primary" data-go="${p.id}">调用</button>
              <button class="btn btn-sm btn-danger" data-del="${p.id}">删</button>
            </div>
          `;
          row.querySelector("[data-go]").addEventListener("click", () => gotoPreset(p.id, p.name));
          row.querySelector("[data-del]").addEventListener("click", () => deletePreset(p.id, p.name));
          userBox.appendChild(row);
        });
      }

      $("specialSummary").textContent = `设备内置指令预置位（${specials.length} 个，禁止覆盖）`;
      specBox.innerHTML = "";
      specials.forEach((p) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "chip-btn" + (p.dangerous ? " danger" : "");
        b.textContent = `${p.id} · ${p.name}`;
        b.addEventListener("click", () => {
          if (p.dangerous && !confirm(`确定要执行「${p.id} · ${p.name}」吗？这会导致摄像头重启！`)) return;
          gotoPreset(p.id, p.name);
        });
        specBox.appendChild(b);
      });
    } catch (err) {
      if (!silent) toast("加载预置位失败: " + err.message, "err");
    }
  }

  async function gotoPreset(id, name) {
    try {
      await api("/api/ptz/preset/goto", { method: "POST", body: JSON.stringify({ id }) });
      toast(`已调用预置位 #${id} ${name || ""}`, "ok");
    } catch (err) {
      toast("调用预置位失败: " + err.message, "err");
    }
  }

  async function deletePreset(id, name) {
    if (!confirm(`确定删除预置位 #${id}「${name}」吗？`)) return;
    try {
      await api(`/api/ptz/preset/${id}`, { method: "DELETE" });
      toast(`已删除预置位 #${id}`, "ok");
      loadPresets();
    } catch (err) {
      toast("删除预置位失败: " + err.message, "err");
    }
  }

  async function sendMove(panDir, tiltDir, zoomDir, durationMs = null) {
    const pan = panDir * state.speed;
    const tilt = tiltDir * state.speed;
    const zoom = zoomDir * state.speed;
    if (pan === 0 && tilt === 0 && zoom === 0) return stopMove();
    state.moving = true;
    try {
      await api("/api/ptz/continuous", {
        method: "POST",
        body: JSON.stringify(durationMs ? { pan, tilt, zoom, duration_ms: durationMs } : { pan, tilt, zoom }),
      });
      if (durationMs) state.moving = false;
    } catch (err) {
      state.moving = false;
      toast("云台控制失败: " + err.message, "err");
    }
  }

  async function stopMove() {
    state.moving = false;
    document.querySelectorAll(".ptz-btn.active, .zoom-btn.active").forEach((el) => el.classList.remove("active"));
    try {
      await api("/api/ptz/stop", { method: "POST", body: "{}" });
    } catch (_) {}
    schedulePoll(250);
  }

  function bindHoldButton(btn, panDir, tiltDir, zoomDir) {
    const onDown = (e) => {
      e.preventDefault();
      btn.setPointerCapture?.(e.pointerId);
      btn.classList.add("active");
      if (state.mode === "step") {
        sendMove(panDir, tiltDir, zoomDir, 350);
        setTimeout(() => btn.classList.remove("active"), 360);
      } else {
        sendMove(panDir, tiltDir, zoomDir);
      }
    };
    const onUp = () => {
      if (state.mode === "hold" && btn.classList.contains("active")) {
        btn.classList.remove("active");
        stopMove();
      }
    };
    btn.addEventListener("pointerdown", onDown);
    btn.addEventListener("pointerup", onUp);
    btn.addEventListener("pointercancel", onUp);
    btn.addEventListener("lostpointercapture", onUp);
  }

  async function saveSnapshot() {
    try {
      const res = await api("/api/snapshot/save", { method: "POST", body: "{}" });
      toast(`已保存抓拍: captures/${res.filename} (${Math.round(res.bytes / 1024)} KB)`, "ok");
    } catch (err) {
      toast("抓拍失败: " + err.message, "err");
    }
  }

  function toggleFullscreen() {
    if (state.box3dMode || state.zoneDrawMode) return;
    const vp = $("viewport");
    if (!document.fullscreenElement) {
      vp.requestFullscreen?.().catch(() => {});
    } else {
      document.exitFullscreen?.().catch(() => {});
    }
  }

  // ------------------------------------------------------------------
  // Official Capabilities Panels
  // ------------------------------------------------------------------

  function applyImageFields(img) {
    if (!img || img.error) return;
    $("imgIrcut").value = img.ircut_type || "day";
    $("imgWb").value = img.white_balance || "auto";
    $("imgFocus").value = img.focus_style || "SEMIAUTOMATIC";
    $("imgWdr").value = img.wdr_mode || "close";
    IMAGE_SLIDERS.forEach(([inpId, valId, key]) => {
      const v = img[key];
      if (v != null) {
        $(inpId).value = String(v);
        $(valId).textContent = String(v);
      }
    });
    $("imgFlip").checked = !!img.flip_enabled;
    $("imgHlc").checked = !!img.hlc_enabled;
    $("roIrLight").textContent = img.ir_light_mode || "--";
    $("roDehaze").textContent = img.dehaze_mode || "--";
    $("roEis").textContent = img.eis_enabled ? "开" : "关";
    $("roFreq").textContent = img.power_line_freq || "--";
    $("roBlc").textContent = img.blc_enabled ? "开" : "关";
  }

  function applyOverlayFields(ov, ev) {
    if (ov) {
      $("ovDateTime").checked = !!ov.date_time_enabled;
      $("ovWeek").checked = !!ov.display_week;
      $("ovChannelName").checked = !!ov.channel_name_enabled;
      $("ovPrivacy").checked = !!ov.privacy_mask_enabled;
    }
    if (ev) {
      $("evMotion").checked = !!ev.motion_enabled;
      if (ev.tamper_enabled !== undefined) {
        $("roTamper").textContent = ev.tamper_enabled ? "开" : "关（需区域）";
      }
    }
  }

  function applyParkFields(pk) {
    const data = pk || {};
    $("parkEnabled").checked = !!data.enabled;
    $("parkTime").value = String(data.parktime ?? 5);
    $("parkPresetNum").value = String(data.action_num ?? 32);
    $("parkBadge").textContent = data.enabled ? "已开启" : "已关闭";
  }

  function applyRecorderUI(rec) {
    if (!rec) return;
    state.recording = !!rec.recording;
    const topBtn = $("recordBtn");
    const topLabel = $("recordBtnLabel");
    const hudRec = $("hudRecChip");
    const tabDot = $("tabDotMedia");
    const mediaBtn = $("mediaRecBtn");
    const badge = $("recBadge");
    const detail = $("recDetail");
    if (state.recording) {
      const dur = formatDuration(rec.duration_sec);
      topBtn.classList.add("recording");
      if (topLabel) topLabel.textContent = dur;
      else topBtn.textContent = `■ ${dur}`;
      if (hudRec) hudRec.style.display = "inline-flex";
      if (tabDot) tabDot.classList.remove("hidden");
      mediaBtn.classList.add("btn-danger");
      mediaBtn.classList.remove("btn-primary");
      mediaBtn.textContent = `停止录像 (${dur})`;
      badge.textContent = "录像中";
      detail.textContent = `正在录制 ${rec.filename} · ${formatBytes(rec.bytes)} (码流 ${rec.stream_id})`;
    } else {
      topBtn.classList.remove("recording");
      if (topLabel) topLabel.textContent = "录像";
      else topBtn.textContent = "● 录像";
      if (hudRec) hudRec.style.display = "none";
      if (tabDot) tabDot.classList.add("hidden");
      mediaBtn.classList.remove("btn-danger");
      mediaBtn.classList.add("btn-primary");
      mediaBtn.textContent = "开始录像";
      badge.textContent = "未录像";
      detail.textContent = rec.error
        ? `上次录像异常: ${rec.error}`
        : "采用 -c:v copy 分片 MP4 写入 recordings/，断电不损坏文件。";
    }
  }

  function applyTimelapseUI(tl) {
    if (!tl) return;
    state.timelapseRunning = !!tl.running;
    const btn = $("tlToggleBtn");
    const badge = $("tlBadge");
    const detail = $("tlDetail");
    if (state.timelapseRunning) {
      btn.classList.add("btn-danger");
      btn.classList.remove("btn-primary");
      btn.textContent = "停止定时抓拍";
      badge.textContent = `已拍 ${tl.count} 张`;
      detail.textContent = `每 ${tl.interval_sec} 秒自动抓拍 · 最近: ${tl.last_capture_time || "等待首次"} (${tl.last_filename || "--"})`;
    } else {
      btn.classList.remove("btn-danger");
      btn.classList.add("btn-primary");
      btn.textContent = "开始定时抓拍";
      badge.textContent = "未运行";
      detail.textContent = tl.error
        ? `定时抓拍异常: ${tl.error}`
        : "自动将高清抓拍写入 captures/。";
    }
  }

  function renderPatrols(patrols) {
    const box = $("patrolList");
    const list = patrols || [];
    if (!list.length) {
      box.innerHTML = '<div class="empty-note">暂无已配置的巡航路径。</div>';
      return;
    }
    box.innerHTML = "";
    list.forEach((p) => {
      const seqTxt = (p.sequences || [])
        .map((s) => `#${s.preset_id}(${s.speed ?? 15}/${s.delay}s)`)
        .join(" → ") || "空路径";
      const row = document.createElement("div");
      row.className = "preset-item";
      row.innerHTML = `
        <div class="preset-info">
          <div class="preset-name">#${p.id} ${escapeHtml(p.name || "")}</div>
          <div class="preset-sub">${escapeHtml(seqTxt)}</div>
        </div>
        <div class="preset-actions">
          <button class="btn btn-sm" data-edit="${p.id}">编</button>
          <button class="btn btn-sm btn-primary" data-start="${p.id}">启动</button>
          <button class="btn btn-sm" data-stop="${p.id}">停</button>
          <button class="btn btn-sm btn-danger" data-del="${p.id}">删</button>
        </div>
      `;
      row.querySelector("[data-edit]").addEventListener("click", () => {
        $("patrolIdInput").value = String(p.id);
        $("patrolNameInput").value = p.name || "";
        const seqs = p.sequences || [];
        const uniform = seqs.every(
          (s) => s.speed === seqs[0].speed && s.delay === seqs[0].delay
        );
        $("patrolPresetsInput").value = uniform
          ? seqs.map((s) => s.preset_id).join(",")
          : seqs.map((s) => `${s.preset_id}@${s.speed ?? 15}/${s.delay ?? 15}`).join(",");
        if (seqs.length) {
          $("patrolSpeedInput").value = String(seqs[0].speed ?? 15);
          $("patrolDelayInput").value = String(seqs[0].delay ?? 15);
        }
        toast(`已回填巡航 #${p.id} 到上方表单`, "");
      });
      row.querySelector("[data-start]").addEventListener("click", async () => {
        try {
          await api("/api/ptz/patrol/start", { method: "POST", body: JSON.stringify({ id: p.id }) });
          toast(`已启动巡航 #${p.id}`, "ok");
        } catch (err) {
          toast("启动巡航失败: " + err.message, "err");
        }
      });
      row.querySelector("[data-stop]").addEventListener("click", async () => {
        try {
          await api("/api/ptz/patrol/stop", { method: "POST", body: JSON.stringify({ id: p.id }) });
          toast(`已停止巡航 #${p.id}`, "ok");
        } catch (err) {
          toast("停止巡航失败: " + err.message, "err");
        }
      });
      row.querySelector("[data-del]").addEventListener("click", async () => {
        if (!confirm(`确定删除巡航路径 #${p.id} 吗？`)) return;
        try {
          await api(`/api/ptz/patrol/${p.id}`, { method: "DELETE" });
          toast(`已删除巡航 #${p.id}`, "ok");
          loadPatrols();
        } catch (err) {
          toast("删除巡航失败: " + err.message, "err");
        }
      });
      box.appendChild(row);
    });
  }

  async function loadPatrols() {
    try {
      const data = await api("/api/patrols");
      renderPatrols(data.patrols);
    } catch (err) {
      toast("加载巡航路径失败: " + err.message, "err");
    }
  }

  function openMediaModal(title, type, url) {
    $("mediaModalTitle").textContent = title;
    const body = $("mediaModalBody");
    body.innerHTML = "";
    if (type === "video") {
      const v = document.createElement("video");
      v.src = url;
      v.controls = true;
      v.autoplay = true;
      body.appendChild(v);
    } else {
      const img = document.createElement("img");
      img.src = url;
      img.alt = title;
      body.appendChild(img);
    }
    $("mediaModal").classList.remove("hidden");
  }

  function closeMediaModal() {
    $("mediaModal").classList.add("hidden");
    $("mediaModalBody").innerHTML = "";
  }

  function renderMediaList(boxId, items, kind) {
    const box = $(boxId);
    if (!items || !items.length) {
      box.innerHTML = `<div class="empty-note">${kind === "recordings" ? "暂无本地录像。" : "暂无本地抓拍。"}</div>`;
      return;
    }
    box.innerHTML = "";
    items.forEach((f) => {
      const encoded = encodeURIComponent(f.name);
      const url = `/media/${kind}/${encoded}`;
      const row = document.createElement("div");
      row.className = "preset-item";
      row.innerHTML = `
        <div class="preset-info">
          <div class="preset-name">${escapeHtml(f.name)}</div>
          <div class="preset-sub">${escapeHtml(f.mtime)} · ${formatBytes(f.bytes)}</div>
        </div>
        <div class="preset-actions">
          <button class="btn btn-sm btn-primary" data-play="1">${kind === "recordings" ? "播放" : "预览"}</button>
          <a class="btn btn-sm" href="${url}?download=1" download="${escapeHtml(f.name)}">下</a>
          <button class="btn btn-sm btn-danger" data-del="1">删</button>
        </div>
      `;
      row.querySelector("[data-play]").addEventListener("click", () => {
        openMediaModal(f.name, kind === "recordings" ? "video" : "image", url);
      });
      row.querySelector("[data-del]").addEventListener("click", async () => {
        if (!confirm(`确定删除文件「${f.name}」吗？`)) return;
        try {
          await api(`/api/media/${kind}/${encoded}`, { method: "DELETE" });
          toast(`已删除 ${f.name}`, "ok");
          loadMedia();
        } catch (err) {
          toast("删除失败: " + err.message, "err");
        }
      });
      box.appendChild(row);
    });
  }

  function applyMediaFilter() {
    const sel = $("mediaDateFilter");
    const dateVal = sel ? sel.value : "";
    const recs = (state.mediaCache.recordings || []).filter(
      (f) => !dateVal || String(f.mtime || "").startsWith(dateVal)
    );
    const caps = (state.mediaCache.captures || []).filter(
      (f) => !dateVal || String(f.mtime || "").startsWith(dateVal)
    );
    const recBytes = recs.reduce((acc, f) => acc + Number(f.bytes || 0), 0);
    const capBytes = caps.reduce((acc, f) => acc + Number(f.bytes || 0), 0);
    $("recordingsTitle").textContent = `录像文件 (${recs.length} · ${formatBytes(recBytes)})`;
    $("capturesTitle").textContent = `抓拍图片 (${caps.length} · ${formatBytes(capBytes)})`;
    renderMediaList("recordingsList", recs, "recordings");
    renderMediaList("capturesList", caps, "captures");
  }

  async function loadMedia() {
    try {
      const data = await api("/api/media");
      applyRecorderUI(data.recorder);
      applyTimelapseUI(data.timelapse);
      $("diskInfoLine").textContent = `磁盘剩余：${formatBytes(data.disk_free_bytes)}`;
      state.mediaCache = {
        recordings: data.recordings || [],
        captures: data.captures || [],
      };
      const dates = new Set();
      state.mediaCache.recordings.forEach((f) => {
        if (f.mtime && f.mtime.length >= 10) dates.add(f.mtime.slice(0, 10));
      });
      state.mediaCache.captures.forEach((f) => {
        if (f.mtime && f.mtime.length >= 10) dates.add(f.mtime.slice(0, 10));
      });
      const sel = $("mediaDateFilter");
      const prev = sel.value;
      sel.innerHTML = '<option value="">全部日期</option>';
      [...dates].sort().reverse().forEach((d) => {
        const opt = document.createElement("option");
        opt.value = d;
        opt.textContent = d;
        sel.appendChild(opt);
      });
      if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
      applyMediaFilter();
    } catch (err) {
      toast("加载媒体列表失败: " + err.message, "err");
    }
  }

  function applyAlertsUI(al) {
    if (!al) return;
    state.alertsRunning = !!al.running;
    const autoChk = $("alertAutoSnapChk");
    const coolInp = $("alertCooldownInput");
    if (autoChk && document.activeElement !== autoChk && al.auto_snapshot !== undefined) {
      autoChk.checked = !!al.auto_snapshot;
    }
    if (coolInp && document.activeElement !== coolInp && al.cooldown_sec != null) {
      coolInp.value = String(al.cooldown_sec);
    }
    const btn = $("alertToggleBtn");
    const status = $("alertStatusText");
    const tabDotAdv = $("tabDotAdvanced");
    if (tabDotAdv) tabDotAdv.classList.toggle("hidden", !al.running);
    if (al.running) {
      btn.textContent = "停止监听";
      btn.classList.add("btn-danger");
      status.textContent = al.connected
        ? "监听中（已连接事件流）"
        : (al.error ? `重连中: ${al.error}` : "正在连接事件流...");
    } else {
      btn.textContent = "开启监听";
      btn.classList.remove("btn-danger");
      status.textContent = "未开启";
    }
    const box = $("alertEventsList");
    const evs = al.events || [];
    if (evs.length) {
      const topId = Number(evs[0].id || 0);
      if (state.alertsInitialized && topId > state.lastAlertId) {
        const ev0 = evs[0];
        toast(`告警: [${ev0.type}] ${ev0.description || ""}`, "err");
        const vp = $("viewport");
        vp.classList.add("alert-flash");
        setTimeout(() => vp.classList.remove("alert-flash"), 900);
      }
      if (topId > state.lastAlertId) state.lastAlertId = topId;
    }
    state.alertsInitialized = true;

    if (!evs.length) {
      box.innerHTML = '<div class="empty-note">暂无告警事件记录。</div>';
      return;
    }
    box.innerHTML = "";
    evs.slice(0, 15).forEach((ev) => {
      const row = document.createElement("div");
      row.className = "alert-row mono-line";
      const txt = document.createElement("span");
      txt.innerHTML = `<b>${escapeHtml(ev.time)}</b> [${escapeHtml(ev.type)}] ${escapeHtml(ev.description || "")}`;
      row.appendChild(txt);
      if (ev.snapshot) {
        const btnSnap = document.createElement("button");
        btnSnap.type = "button";
        btnSnap.className = "alert-snap-link";
        btnSnap.textContent = "抓拍";
        btnSnap.addEventListener("click", () => {
          openMediaModal(
            ev.snapshot,
            "image",
            `/media/captures/${encodeURIComponent(ev.snapshot)}`
          );
        });
        row.appendChild(btnSnap);
      }
      box.appendChild(row);
    });
  }

  async function loadAlerts({ silent = false } = {}) {
    try {
      const res = await api("/api/alerts");
      applyAlertsUI(res.alerts);
    } catch (err) {
      if (!silent) toast("读取告警状态失败: " + err.message, "err");
    }
  }

  async function toggleRecording() {
    try {
      if (state.recording) {
        const res = await api("/api/record/stop", { method: "POST", body: "{}" });
        applyRecorderUI(res.recorder);
        toast(`录像已保存: recordings/${res.recorder.last_filename || ""}`, "ok");
        loadMedia();
      } else {
        const sid = $("streamSelect").value || "101";
        const seg = Number($("recSegmentSelect").value || 0);
        const res = await api("/api/record/start", {
          method: "POST",
          body: JSON.stringify({ stream_id: sid, segment_sec: seg }),
        });
        applyRecorderUI(res.recorder);
        toast(`开始无损录像: ${res.recorder.filename}`, "ok");
      }
    } catch (err) {
      toast("录像操作失败: " + err.message, "err");
    }
  }

  function applyAudioFields(aud) {
    const data = aud || {};
    $("audEnabledChk").checked = !!data.audio_enabled;
    const tw = data.two_way || {};
    $("audTwoWayChk").checked = !!tw.enabled;
    if (tw.speaker_volume != null) {
      $("audVolRange").value = String(tw.speaker_volume);
      $("audVolVal").textContent = String(tw.speaker_volume);
    }
    $("audCodec").textContent = tw.codec ? `${tw.codec} / ${tw.input_type || ""}` : "--";
    if ($("audStreamChk")) {
      $("audStreamChk").checked = !!data.stream_audio_enabled;
    }
    if ($("audStreamCodec")) {
      $("audStreamCodec").textContent = data.stream_audio_codec || "--";
    }
  }

  function applyAudioLiveUI(listenSt, talkSt) {
    if (listenSt) state.audioStatus = listenSt;
    if (talkSt) state.talkStatus = talkSt;
    const parts = [];
    if (state.listening) {
      const ls = state.audioStatus || {};
      if (ls.state === "streaming") parts.push("监听中");
      else if (ls.state === "no_audio") {
        stopListening();
        toast(ls.error || "当前码流未封装音频轨，请先在「进阶 → 音频」开启主码流封装音频", "err");
        return;
      }
      else if (ls.state === "error") parts.push(`监听异常: ${ls.error || "重连中"}`);
      else parts.push("正在连接音频流...");
    } else {
      parts.push("未开启监听");
    }
    if (state.talking) {
      const ts = state.talkStatus || {};
      parts.push(ts.connected ? `对讲中 (${formatBytes(ts.bytes_sent)})` : "对讲连接中...");
    } else {
      parts.push("未开启对讲");
    }
    const statusEl = $("audioLiveStatus");
    if (statusEl) statusEl.textContent = parts.join(" / ");
    $("listenBtn")?.classList.toggle("listening", state.listening);
    $("cardListenBtn")?.classList.toggle("listening", state.listening);
    if ($("cardListenBtn")) $("cardListenBtn").textContent = state.listening ? "停止监听" : "开启监听";
    $("talkBtn")?.classList.toggle("talking", state.talking);
    $("cardTalkBtn")?.classList.toggle("talking", state.talking);
    if ($("cardTalkBtn")) $("cardTalkBtn").textContent = state.talking ? "停止对讲" : "开始对讲";
  }

  function stopListening() {
    state.listening = false;
    const aud = $("liveAudio");
    if (aud) {
      try {
        aud.pause();
        aud.removeAttribute("src");
        aud.load();
      } catch (_) {}
    }
    applyAudioLiveUI();
  }

  function toggleListening() {
    if (!state.configured) {
      toast("请先配置摄像头连接信息", "err");
      return;
    }
    if (state.listening) {
      stopListening();
      toast("已停止声音监听", "");
      return;
    }
    const aud = $("liveAudio");
    aud.volume = Math.max(0, Math.min(1, Number($("listenVolRange")?.value ?? 80) / 100));
    aud.src = `/stream.audio?t=${Date.now()}`;
    state.listening = true;
    applyAudioLiveUI();
    aud.play().catch((err) => {
      if (state.listening) {
        toast("浏览器未能自动播放音频: " + err.message, "err");
      }
    });
  }

  async function flushTalkQueue() {
    if (state.talkSendInFlight) return;
    state.talkSendInFlight = true;
    try {
      while (state.talking && state.talkQueue.length) {
        const chunk = state.talkQueue.shift();
        await fetch("/api/talk/chunk?format=alaw", {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: chunk,
        });
      }
    } catch (_) {
    } finally {
      state.talkSendInFlight = false;
    }
  }

  async function stopTalking({ notifyServer = true } = {}) {
    const wasTalking = state.talking;
    state.talking = false;
    state.talkQueue = [];
    state.talkSampleBuf = [];
    try {
      if (state.talkProc) {
        state.talkProc.disconnect();
        state.talkProc.onaudioprocess = null;
      }
    } catch (_) {}
    state.talkProc = null;
    try {
      if (state.talkStream) {
        state.talkStream.getTracks().forEach((t) => t.stop());
      }
    } catch (_) {}
    state.talkStream = null;
    try {
      if (state.talkCtx && state.talkCtx.state !== "closed") {
        await state.talkCtx.close();
      }
    } catch (_) {}
    state.talkCtx = null;
    applyAudioLiveUI();
    if (notifyServer && wasTalking) {
      try {
        await api("/api/talk/stop", { method: "POST", body: "{}" });
      } catch (_) {}
    }
  }

  async function toggleTalking() {
    if (state.talking) {
      await stopTalking();
      toast("已停止双向对讲", "");
      return;
    }
    if (!state.configured) {
      toast("请先配置摄像头连接信息", "err");
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      toast("当前浏览器不支持麦克风采集（需 localhost 或 HTTPS）", "err");
      return;
    }
    let stream = null;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
      });
      await api("/api/talk/start", { method: "POST", body: "{}" });
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      const ctx = new AudioCtx();
      const src = ctx.createMediaStreamSource(stream);
      const proc = ctx.createScriptProcessor(4096, 1, 1);
      const sink = ctx.createGain();
      sink.gain.value = 0;
      state.talkStream = stream;
      state.talkCtx = ctx;
      state.talkProc = proc;
      state.talkSampleBuf = [];
      state.talkQueue = [];
      state.talking = true;
      const chunkSamples = Math.max(800, Math.round(ctx.sampleRate * 0.2));
      let buf = new Float32Array(chunkSamples * 2);
      let bufLen = 0;
      proc.onaudioprocess = (ev) => {
        if (!state.talking) return;
        const input = ev.inputBuffer.getChannelData(0);
        if (bufLen + input.length > buf.length) {
          const grown = new Float32Array((bufLen + input.length) * 2);
          grown.set(buf.subarray(0, bufLen));
          buf = grown;
        }
        buf.set(input, bufLen);
        bufLen += input.length;
        let offset = 0;
        while (bufLen - offset >= chunkSamples) {
          const slice = buf.subarray(offset, offset + chunkSamples);
          const alaw = float32ToAlaw(slice, ctx.sampleRate);
          if (state.talkQueue.length > 10) state.talkQueue.shift();
          state.talkQueue.push(alaw);
          flushTalkQueue();
          offset += chunkSamples;
        }
        if (offset > 0) {
          const rem = bufLen - offset;
          if (rem > 0) buf.copyWithin(0, offset, bufLen);
          bufLen = rem;
        }
      };
      src.connect(proc);
      proc.connect(sink);
      sink.connect(ctx.destination);
      applyAudioLiveUI();
      toast("已开启双向对讲，对着麦克风说话即可", "ok");
    } catch (err) {
      if (stream) stream.getTracks().forEach((t) => t.stop());
      await stopTalking({ notifyServer: true });
      toast("开启对讲失败: " + err.message, "err");
    }
  }

  // ------------------------------------------------------------------
  // Interactive Smart Detection Zones (Line / Field / Motion Grid)
  // ------------------------------------------------------------------

  function syncZoneFormFromData() {
    const mode = $("zoneModeSelect").value;
    const slot = Number($("zoneSlotSelect").value || 1);
    $("zoneSlotField").classList.toggle("hidden", mode === "motion");
    $("zoneDirField").classList.toggle("hidden", mode !== "line");
    $("zoneTimeField").classList.toggle("hidden", mode !== "field");
    $("motionSelectAllBtn").classList.toggle("hidden", mode !== "motion");

    if (mode === "line") {
      const item = ((state.zones.line && state.zones.line.items) || []).find((x) => x.id === slot);
      $("zoneSensInput").value = String(item ? item.sensitivity : 50);
      $("zoneDirSelect").value = item ? item.direction : "any";
      $("zoneRuleEnabledChk").checked = item ? !!item.enabled : true;
      $("zoneHintText").textContent = "在画面上拖拽或依次点击 2 个端点即可绘制越界线，完成后点击「保存到摄像头」。";
    } else if (mode === "field") {
      const reg = ((state.zones.field && state.zones.field.regions) || []).find((x) => x.id === slot);
      $("zoneSensInput").value = String(reg ? reg.sensitivity : 50);
      $("zoneTimeInput").value = String(reg ? reg.time_threshold : 5);
      $("zoneRuleEnabledChk").checked = reg ? !!reg.enabled : true;
      $("zoneHintText").textContent = "在画面上拖拽框选矩形（自动生成 4 角），或依次点击 4 个顶点绘制多边形。";
    } else {
      const mot = state.zones.motion;
      $("zoneSensInput").value = String(mot ? mot.sensitivity : 50);
      $("zoneRuleEnabledChk").checked = mot ? !!mot.enabled : false;
      $("zoneHintText").textContent = "点击或拖拽 18×22 网格涂选移动侦测区域，完成后点击「保存到摄像头」。";
    }
    renderZoneOverlay();
  }

  async function loadSmartZones({ silent = false } = {}) {
    if (!state.configured) return;
    try {
      const data = await api("/api/smart/zones");
      state.zonesLoaded = true;
      state.zones = {
        line: data.line || null,
        field: data.field || null,
        motion: data.motion || null,
      };
      if (data.line) $("smartLineChk").checked = !!data.line.enabled;
      if (data.field) $("smartFieldChk").checked = !!data.field.enabled;
      if (data.motion) $("evMotion").checked = !!data.motion.enabled;
      syncZoneFormFromData();
    } catch (err) {
      if (!silent) toast("读取侦测区域失败: " + err.message, "err");
    }
  }

  function svgEl(tag, attrs = {}) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, String(v)));
    return el;
  }

  let _zoneRafId = 0;
  function scheduleZoneRender() {
    if (_zoneRafId) return;
    _zoneRafId = requestAnimationFrame(() => {
      _zoneRafId = 0;
      renderZoneOverlay();
    });
  }

  function renderZoneOverlay() {
    const svg = $("zoneLayer");
    if (!svg) return;
    svg.innerHTML = "";
    const show = $("showZonesChk")?.checked || state.zoneDrawMode;
    svg.classList.toggle("editing", state.zoneDrawMode);
    if (!show) return;

    const r = svg.getBoundingClientRect();
    const v = getRenderedVideoRect(r);
    if (v.width <= 0 || v.height <= 0) return;

    const frag = document.createDocumentFragment();
    const toPx = (pt) => ({
      x: v.left + (pt.x / 1000) * v.width,
      y: v.top + (pt.y / 1000) * v.height,
    });
    const mode = $("zoneModeSelect").value;
    const slot = Number($("zoneSlotSelect").value || 1);

    // Motion grid
    const mot = state.zoneDraftMotion && mode === "motion"
      ? state.zoneDraftMotion
      : (state.zones.motion && state.zones.motion.cells);
    const shouldShowMotion = (state.zoneDrawMode && mode === "motion") || (state.zones.motion && state.zones.motion.enabled);
    if (mot && shouldShowMotion) {
      const rows = mot.length || 18;
      const cols = (mot[0] && mot[0].length) || 22;
      const cw = v.width / cols;
      const ch = v.height / rows;
      for (let ri = 0; ri < rows; ri++) {
        for (let ci = 0; ci < cols; ci++) {
          const active = !!(mot[ri] && mot[ri][ci]);
          if (!active && !(state.zoneDrawMode && mode === "motion")) continue;
          frag.appendChild(svgEl("rect", {
            x: v.left + ci * cw,
            y: v.top + ri * ch,
            width: cw,
            height: ch,
            fill: active ? "rgba(239,68,68,0.28)" : "rgba(255,255,255,0.03)",
            stroke: active ? "rgba(248,113,113,0.75)" : "rgba(255,255,255,0.12)",
            "stroke-width": 1,
          }));
        }
      }
    }

    // Field polygons
    const regions = (state.zones.field && state.zones.field.regions) || [];
    regions.forEach((reg) => {
      const isDraft = state.zoneDrawMode && mode === "field" && reg.id === slot && state.zoneDraftField;
      const pts = isDraft ? state.zoneDraftField : reg.points;
      if (!pts || pts.length < 3) return;
      const activeColor = reg.id === slot && mode === "field" ? "#f59e0b" : "#34d399";
      const polyStr = pts.map((p) => {
        const q = toPx(p);
        return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
      }).join(" ");
      frag.appendChild(svgEl("polygon", {
        points: polyStr,
        fill: reg.enabled || isDraft ? "rgba(245,158,11,0.18)" : "rgba(148,163,184,0.1)",
        stroke: activeColor,
        "stroke-width": reg.id === slot && mode === "field" ? 2.5 : 1.5,
      }));
      const p0 = toPx(pts[0]);
      const lbl = svgEl("text", { x: p0.x + 5, y: p0.y + 14, fill: activeColor, "font-size": 12, "font-weight": 600 });
      lbl.textContent = `F#${reg.id}`;
      frag.appendChild(lbl);
    });
    if (state.zoneDrawMode && mode === "field" && state.zoneDraftField && state.zoneDraftField.length === 4) {
      const polyStr = state.zoneDraftField.map((p) => {
        const q = toPx(p);
        return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
      }).join(" ");
      frag.appendChild(svgEl("polygon", {
        points: polyStr,
        fill: "rgba(245,158,11,0.22)",
        stroke: "#fbbf24",
        "stroke-width": 2.5,
      }));
    }

    // Line items
    const items = (state.zones.line && state.zones.line.items) || [];
    items.forEach((it) => {
      const isDraft = state.zoneDrawMode && mode === "line" && it.id === slot && state.zoneDraftLine;
      const pts = isDraft ? state.zoneDraftLine : (it.configured ? it.points : null);
      if (!pts || pts.length < 2) return;
      const p1 = toPx(pts[0]);
      const p2 = toPx(pts[1]);
      const color = it.id === slot && mode === "line" ? "#38bdf8" : "#60a5fa";
      frag.appendChild(svgEl("line", {
        x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y,
        stroke: color,
        "stroke-width": it.id === slot && mode === "line" ? 3 : 2,
      }));
      [p1, p2].forEach((p, idx) => {
        frag.appendChild(svgEl("circle", { cx: p.x, cy: p.y, r: 4, fill: color }));
        const t = svgEl("text", { x: p.x + 6, y: p.y - 6, fill: color, "font-size": 11, "font-weight": 600 });
        t.textContent = idx === 0 ? `L#${it.id} A` : "B";
        frag.appendChild(t);
      });
    });

    // Click-in-progress vertices
    if (state.zoneDrawMode && state.zoneClickPts.length) {
      state.zoneClickPts.forEach((p, idx) => {
        const q = toPx(p);
        frag.appendChild(svgEl("circle", { cx: q.x, cy: q.y, r: 5, fill: "#fbbf24", stroke: "#000", "stroke-width": 1 }));
        const t = svgEl("text", { x: q.x + 7, y: q.y - 6, fill: "#fbbf24", "font-size": 11 });
        t.textContent = String(idx + 1);
        frag.appendChild(t);
      });
      if (state.zoneClickPts.length >= 2) {
        const ptsStr = state.zoneClickPts.map((p) => {
          const q = toPx(p);
          return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
        }).join(" ");
        frag.appendChild(svgEl("polyline", {
          points: ptsStr,
          fill: "none",
          stroke: "#fbbf24",
          "stroke-width": 2,
          "stroke-dasharray": "5,4",
        }));
      }
    }
    svg.appendChild(frag);
  }

  function enterZoneDrawMode() {
    if (!state.configured) {
      toast("请先配置摄像头连接信息", "err");
      return;
    }
    if (state.box3dMode) {
      state.box3dMode = false;
      $("toggle3dBtn").classList.remove("active-toggle");
      $("box3dLayer").classList.remove("on");
      if ($("hud3dChip")) $("hud3dChip").style.display = "none";
    }
    const mode = $("zoneModeSelect").value;
    state.zoneDrawMode = true;
    state.zoneClickPts = [];
    if (mode === "motion") {
      const existing = state.zones.motion && state.zones.motion.cells;
      state.zoneDraftMotion = existing
        ? existing.map((row) => row.slice())
        : Array.from({ length: 18 }, () => Array(22).fill(0));
    }
    $("showZonesChk").checked = true;
    $("drawBanner").classList.remove("hidden");
    $("drawBannerText").textContent =
      mode === "line"
        ? "越界线绘制：在画面拖拽或点击 2 个端点"
        : mode === "field"
          ? "入侵框绘制：在画面拖拽矩形或依次点击 4 个顶点"
          : "移动网格绘制：点击或拖拽涂选/擦除网格";
    renderZoneOverlay();
  }

  function exitZoneDrawMode({ keepDraft = true } = {}) {
    state.zoneDrawMode = false;
    state.zoneClickPts = [];
    if (!keepDraft) {
      state.zoneDraftLine = null;
      state.zoneDraftField = null;
      state.zoneDraftMotion = null;
    }
    $("drawBanner").classList.add("hidden");
    renderZoneOverlay();
  }

  async function loadCapabilitiesOverview() {
    try {
      const data = await api("/api/capabilities/overview");
      state.capsLoaded = true;
      applyImageFields(data.image);
      applyOverlayFields(data.overlays, data.events);

      const pa = data.ptz_advanced || {};
      $("advMaxPreset").textContent = String(pa.max_preset_num ?? 300);
      $("advPatrols").textContent = `${(pa.patrols || []).length} / ${pa.max_patrol_num ?? 8}`;
      $("advPatterns").textContent = pa.max_pattern_num > 0 ? String(pa.max_pattern_num) : "不支持 (0)";
      $("adv3d").textContent = pa.support_3d_pos ? "支持" : "不支持";
      $("advLimits").textContent = pa.support_limits ? "支持" : "不支持";
      applyParkFields(pa.parkaction);
      renderPatrols(pa.patrols);

      applyAudioFields(data.audio);

      const ev = data.events || {};
      $("smartLineChk").checked = !!ev.line_enabled;
      $("smartFieldChk").checked = !!ev.field_enabled;
      renderChips($("smartCapsBox"), ev.smart_supported, ev.smart_unsupported);
      renderChips($("eventCapsBox"), ev.event_supported, ev.event_unsupported);

      const sys = data.system || {};
      $("sysCpu").textContent = sys.cpu_pct != null ? `${sys.cpu_pct}%` : "--";
      $("sysMem").textContent = sys.memory_usage_pct != null
        ? `${sys.memory_usage_pct}% (可用 ${sys.memory_available_kb ?? "--"} KB)`
        : "--";
      $("sysUptime").textContent = formatUptime(sys.uptime_sec);
      $("sysTime").textContent = sys.device_time || "--";
      const tm = data.time || {};
      $("sysTz").textContent = tm.mode ? `${tm.mode} / ${tm.time_zone || ""}` : "--";
      const st = data.storage || {};
      $("sysStorage").textContent = `HDD ${st.hdd_count ?? 0} / NAS ${st.nas_count ?? 0}`;

      const nets = data.network || [];
      $("sysNetBox").innerHTML = nets.length
        ? nets.map((n) => {
            const link = n.speed ? `${n.speed}Mbps/${n.duplex || "-"}` : "未连接";
            return `<div class="mono-line">NIC ${escapeHtml(n.id)}: ${escapeHtml(n.ip || "--")} · ${escapeHtml(link)} · ${escapeHtml(n.mac || "--")}</div>`;
          }).join("")
        : "无网络接口信息";

      const fbox = $("forbiddenBox");
      const flist = data.forbidden_endpoints || [];
      $("forbiddenSummary").textContent = `未开放 / 403 接口清单（${flist.length} 个）`;
      fbox.innerHTML = "";
      flist.forEach((p) => {
        const c = document.createElement("span");
        c.className = "cap-chip warn";
        c.textContent = p;
        fbox.appendChild(c);
      });
    } catch (err) {
      toast("读取官方能力失败: " + err.message, "err");
    }
  }

  // ------------------------------------------------------------------
  // Event Bindings
  // ------------------------------------------------------------------

  document.querySelectorAll("#ptzPad .ptz-btn[data-pan]").forEach((btn) => {
    bindHoldButton(btn, Number(btn.dataset.pan), Number(btn.dataset.tilt), 0);
  });
  bindHoldButton($("zoomOutBtn"), 0, 0, -1);
  bindHoldButton($("zoomInBtn"), 0, 0, 1);
  $("ptzStopBtn").addEventListener("click", stopMove);

  $("modeHold").addEventListener("click", () => {
    state.mode = "hold";
    $("modeHold").classList.add("active");
    $("modeStep").classList.remove("active");
  });
  $("modeStep").addEventListener("click", () => {
    state.mode = "step";
    $("modeStep").classList.add("active");
    $("modeHold").classList.remove("active");
  });

  $("speedRange").addEventListener("input", (e) => {
    state.speed = Number(e.target.value);
    $("speedVal").textContent = String(state.speed);
  });

  $("fillCurrentBtn").addEventListener("click", fillAbsoluteFromCurrent);
  $("absGoBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const payload = {
        azimuth_deg: Number($("absAz").value),
        elevation_deg: Number($("absEl").value),
        zoom_x: Number($("absZm").value),
      };
      await api("/api/ptz/absolute", { method: "POST", body: JSON.stringify(payload) });
      toast(`已下发定位: ${payload.azimuth_deg}° / ${payload.elevation_deg}° / ${payload.zoom_x}×`, "ok");
    } catch (err) {
      toast("定位失败: " + err.message, "err");
    }
  }));

  $("refreshPresetsBtn").addEventListener("click", loadPresets);
  $("savePresetBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    const id = Number($("presetIdInput").value);
    const maxNum = state.caps.max_preset_num || 300;
    const specials = new Set(state.caps.special_preset_ids || []);
    const name = $("presetNameInput").value.trim() || `预置位${id}`;
    if (!Number.isInteger(id) || id < 1 || id > maxNum) {
      toast(`请输入 1–${maxNum} 之间的预置位编号`, "err");
      return;
    }
    if (specials.has(id)) {
      toast(`编号 ${id} 是设备内置指令预置位，禁止覆盖`, "err");
      return;
    }
    try {
      await api("/api/ptz/preset/set", { method: "POST", body: JSON.stringify({ id, name }) });
      toast(`已保存预置位 #${id}「${name}」`, "ok");
      $("presetNameInput").value = "";
      loadPresets();
    } catch (err) {
      toast("保存预置位失败: " + err.message, "err");
    }
  }));

  $("streamSelect").addEventListener("change", async (e) => {
    const sid = e.target.value;
    try {
      const data = await api("/api/stream", { method: "POST", body: JSON.stringify({ stream_id: sid }) });
      applyWorkerUI(data.stream_worker);
      refreshMjpegImg();
      toast(`已切换至码流 ${sid}`, "ok");
    } catch (err) {
      toast("切换码流失败: " + err.message, "err");
    }
  });

  $("restartStreamBtn").addEventListener("click", async () => {
    try {
      await api("/api/stream/restart", { method: "POST", body: "{}" });
      refreshMjpegImg();
      toast("正在重连视频流...", "");
    } catch (err) {
      toast("重连失败: " + err.message, "err");
    }
  });

  $("toggleHudBtn").addEventListener("click", () => {
    const on = $("crosshair").classList.toggle("on");
    $("toggleHudBtn").classList.toggle("active-toggle", on);
  });

  $("toggle3dBtn").addEventListener("click", () => {
    state.box3dMode = !state.box3dMode;
    $("toggle3dBtn").classList.toggle("active-toggle", state.box3dMode);
    $("box3dLayer").classList.toggle("on", state.box3dMode);
    if ($("hud3dChip")) $("hud3dChip").style.display = state.box3dMode ? "inline-flex" : "none";
    toast(state.box3dMode ? "已开启 3D 框选：在画面拖拽框选即可定位放大" : "已关闭 3D 框选", "");
  });

  function toggleSidebar() {
    const shell = $("appShell");
    if (!shell) return;
    const collapsed = shell.classList.toggle("sidebar-collapsed");
    $("toggleSidebarBtn")?.classList.toggle("active-toggle", collapsed);
    setTimeout(renderZoneOverlay, 220);
  }
  $("toggleSidebarBtn")?.addEventListener("click", toggleSidebar);

  // 3D Box Drag-to-Zoom on viewport (accounts for object-fit: contain letterbox bars)
  (() => {
    const layer = $("box3dLayer");
    const rectEl = $("box3dRect");
    let startPt = null;
    let dragRect = null;

    layer.addEventListener("pointerdown", (e) => {
      if (!state.box3dMode) return;
      e.preventDefault();
      layer.setPointerCapture?.(e.pointerId);
      dragRect = layer.getBoundingClientRect();
      startPt = {
        x: Math.max(0, Math.min(dragRect.width, e.clientX - dragRect.left)),
        y: Math.max(0, Math.min(dragRect.height, e.clientY - dragRect.top)),
      };
      rectEl.style.left = `${startPt.x}px`;
      rectEl.style.top = `${startPt.y}px`;
      rectEl.style.width = "0px";
      rectEl.style.height = "0px";
      rectEl.style.display = "block";
    });
    layer.addEventListener("pointermove", (e) => {
      if (!startPt || !dragRect) return;
      const cx = Math.max(0, Math.min(dragRect.width, e.clientX - dragRect.left));
      const cy = Math.max(0, Math.min(dragRect.height, e.clientY - dragRect.top));
      const left = Math.min(startPt.x, cx);
      const top = Math.min(startPt.y, cy);
      rectEl.style.left = `${left}px`;
      rectEl.style.top = `${top}px`;
      rectEl.style.width = `${Math.abs(cx - startPt.x)}px`;
      rectEl.style.height = `${Math.abs(cy - startPt.y)}px`;
    });
    const finishDrag = async (e) => {
      if (!startPt) return;
      const s = startPt;
      const r = dragRect || layer.getBoundingClientRect();
      startPt = null;
      dragRect = null;
      rectEl.style.display = "none";
      const v = getRenderedVideoRect(r);
      if (v.width <= 0 || v.height <= 0) return;
      const ex = Math.max(0, Math.min(r.width, e.clientX - r.left));
      const ey = Math.max(0, Math.min(r.height, e.clientY - r.top));
      const clamp01 = (val) => Math.max(0, Math.min(1, val));
      const startX = Math.round(clamp01((s.x - v.left) / v.width) * 255);
      const startY = Math.round(clamp01(1 - (s.y - v.top) / v.height) * 255);
      const endX = Math.round(clamp01((ex - v.left) / v.width) * 255);
      const endY = Math.round(clamp01(1 - (ey - v.top) / v.height) * 255);
      try {
        await api("/api/ptz/3d", {
          method: "POST",
          body: JSON.stringify({
            start_x: startX,
            start_y: startY,
            end_x: endX,
            end_y: endY,
          }),
        });
        toast("已执行 3D 框选定位", "ok");
      } catch (err) {
        toast("3D 定位失败: " + err.message, "err");
      }
    };
    layer.addEventListener("pointerup", finishDrag);
    layer.addEventListener("pointercancel", () => {
      startPt = null;
      rectEl.style.display = "none";
    });
  })();

  $("overlayScanBtn").addEventListener("click", () => {
    switchTab("system");
    discoverCameras();
  });

  $("clearRecordingsBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    if (!confirm("确定清空所有已停止的本地录像文件吗？此操作不可撤销。")) return;
    try {
      const res = await api("/api/media/clear", {
        method: "POST",
        body: JSON.stringify({ kind: "recordings" }),
      });
      toast(`已清理 ${res.removed} 个录像文件`, "ok");
      loadMedia();
    } catch (err) {
      toast("清空失败: " + err.message, "err");
    }
  }));

  $("clearCapturesBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    if (!confirm("确定清空所有本地抓拍图片吗？此操作不可撤销。")) return;
    try {
      const res = await api("/api/media/clear", {
        method: "POST",
        body: JSON.stringify({ kind: "captures" }),
      });
      toast(`已清理 ${res.removed} 张抓拍图片`, "ok");
      loadMedia();
    } catch (err) {
      toast("清空失败: " + err.message, "err");
    }
  }));

  $("alertToggleBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const path = state.alertsRunning ? "/api/alerts/stop" : "/api/alerts/start";
      const payload = state.alertsRunning
        ? {}
        : {
            auto_snapshot: $("alertAutoSnapChk").checked,
            cooldown_sec: Number($("alertCooldownInput").value || 10),
          };
      const res = await api(path, { method: "POST", body: JSON.stringify(payload) });
      applyAlertsUI(res.alerts);
      toast(res.alerts.running ? "已开启实时告警监听" : "已停止实时告警监听", "ok");
    } catch (err) {
      toast("告警监听操作失败: " + err.message, "err");
    }
  }));

  const syncAlertConfig = async () => {
    try {
      const res = await api("/api/alerts/config", {
        method: "POST",
        body: JSON.stringify({
          auto_snapshot: $("alertAutoSnapChk").checked,
          cooldown_sec: Number($("alertCooldownInput").value || 10),
        }),
      });
      applyAlertsUI(res.alerts);
    } catch (_) {}
  };
  $("alertAutoSnapChk").addEventListener("change", syncAlertConfig);
  $("alertCooldownInput").addEventListener("change", syncAlertConfig);

  $("alertClearBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/alerts/clear", { method: "POST", body: "{}" });
      state.lastAlertId = 0;
      applyAlertsUI(res.alerts);
    } catch (_) {}
  });

  $("mediaDateFilter").addEventListener("change", applyMediaFilter);
  $("listenBtn").addEventListener("click", toggleListening);
  $("cardListenBtn").addEventListener("click", toggleListening);
  $("talkBtn").addEventListener("click", (e) => withBusy(e.currentTarget, toggleTalking));
  $("cardTalkBtn").addEventListener("click", (e) => withBusy(e.currentTarget, toggleTalking));
  $("listenVolRange").addEventListener("input", () => {
    const val = Number($("listenVolRange").value);
    $("listenVolVal").textContent = String(val);
    $("liveAudio").volume = Math.max(0, Math.min(1, val / 100));
  });
  $("liveAudio").addEventListener("error", () => {
    if (state.listening) {
      stopListening();
      toast("音频流连接失败（请确认已在「进阶 → 音频」开启主码流封装音频）", "err");
    }
  });

  // Smart Zone Editor Events
  $("showZonesChk").addEventListener("change", async () => {
    if ($("showZonesChk").checked && !state.zonesLoaded) {
      await loadSmartZones();
    }
    renderZoneOverlay();
  });
  $("loadZonesBtn").addEventListener("click", (e) => withBusy(e.currentTarget, () => loadSmartZones()));
  $("zoneModeSelect").addEventListener("change", () => {
    if (state.zoneDrawMode) exitZoneDrawMode({ keepDraft: false });
    syncZoneFormFromData();
  });
  $("zoneSlotSelect").addEventListener("change", () => {
    state.zoneClickPts = [];
    state.zoneDraftLine = null;
    state.zoneDraftField = null;
    syncZoneFormFromData();
  });
  $("startZoneDrawBtn").addEventListener("click", enterZoneDrawMode);
  $("drawDoneBtn").addEventListener("click", () => exitZoneDrawMode({ keepDraft: true }));
  $("drawCancelBtn").addEventListener("click", () => exitZoneDrawMode({ keepDraft: false }));
  $("motionSelectAllBtn").addEventListener("click", () => {
    state.zoneDraftMotion = Array.from({ length: 18 }, () => Array(22).fill(1));
    $("showZonesChk").checked = true;
    renderZoneOverlay();
    toast("已全选移动侦测网格，点击「保存到摄像头」生效", "");
  });
  $("clearZoneBtn").addEventListener("click", () => {
    const mode = $("zoneModeSelect").value;
    state.zoneClickPts = [];
    if (mode === "line") state.zoneDraftLine = [{ x: 0, y: 0 }, { x: 0, y: 0 }];
    else if (mode === "field") state.zoneDraftField = [];
    else state.zoneDraftMotion = Array.from({ length: 18 }, () => Array(22).fill(0));
    renderZoneOverlay();
    toast("已清空草稿区域，点击「保存到摄像头」生效", "");
  });
  $("saveZoneBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    const mode = $("zoneModeSelect").value;
    const slot = Number($("zoneSlotSelect").value || 1);
    const sens = Number($("zoneSensInput").value || 50);
    const ruleOn = $("zoneRuleEnabledChk").checked;
    try {
      if (mode === "line") {
        const body = {
          enabled: $("smartLineChk").checked || ruleOn,
          item_id: slot,
          item_enabled: ruleOn,
          sensitivity: sens,
          direction: $("zoneDirSelect").value,
        };
        if (state.zoneDraftLine) body.points = state.zoneDraftLine;
        const res = await api("/api/smart/line", { method: "POST", body: JSON.stringify(body) });
        state.zones.line = res.line;
        state.zoneDraftLine = null;
        if (res.line) $("smartLineChk").checked = !!res.line.enabled;
        toast(`已保存越界线 #${slot}`, "ok");
      } else if (mode === "field") {
        const body = {
          enabled: $("smartFieldChk").checked || ruleOn,
          region_id: slot,
          region_enabled: ruleOn,
          sensitivity: sens,
          time_threshold: Number($("zoneTimeInput").value || 5),
        };
        if (state.zoneDraftField) body.points = state.zoneDraftField;
        const res = await api("/api/smart/field", { method: "POST", body: JSON.stringify(body) });
        state.zones.field = res.field;
        state.zoneDraftField = null;
        if (res.field) $("smartFieldChk").checked = !!res.field.enabled;
        toast(`已保存入侵区域 #${slot}`, "ok");
      } else {
        const body = {
          enabled: ruleOn,
          sensitivity: sens,
        };
        if (state.zoneDraftMotion) body.cells = state.zoneDraftMotion;
        const res = await api("/api/events/motion", { method: "POST", body: JSON.stringify(body) });
        if (res.motion) state.zones.motion = res.motion;
        state.zoneDraftMotion = null;
        $("evMotion").checked = !!res.motion_enabled;
        toast("已保存移动侦测网格", "ok");
      }
      exitZoneDrawMode({ keepDraft: false });
    } catch (err) {
      toast("保存侦测区域失败: " + err.message, "err");
    }
  }));

  // SVG interactive drawing handlers
  (() => {
    const svg = $("zoneLayer");
    let dragStart = null;
    let paintVal = 1;

    function normPtFromEvent(e) {
      const r = svg.getBoundingClientRect();
      const v = getRenderedVideoRect(r);
      if (v.width <= 0 || v.height <= 0) return null;
      const nx = Math.max(0, Math.min(1, (e.clientX - r.left - v.left) / v.width));
      const ny = Math.max(0, Math.min(1, (e.clientY - r.top - v.top) / v.height));
      return { x: Math.round(nx * 1000), y: Math.round(ny * 1000) };
    }

    function toggleCell(pt, forceVal) {
      if (!state.zoneDraftMotion) {
        const existing = state.zones.motion && state.zones.motion.cells;
        state.zoneDraftMotion = existing
          ? existing.map((row) => row.slice())
          : Array.from({ length: 18 }, () => Array(22).fill(0));
      }
      const r = Math.max(0, Math.min(17, Math.floor((pt.y / 1000) * 18)));
      const c = Math.max(0, Math.min(21, Math.floor((pt.x / 1000) * 22)));
      if (state.zoneDraftMotion[r][c] === forceVal) return;
      state.zoneDraftMotion[r][c] = forceVal;
      scheduleZoneRender();
    }

    svg.addEventListener("pointerdown", (e) => {
      if (!state.zoneDrawMode) return;
      const pt = normPtFromEvent(e);
      if (!pt) return;
      e.preventDefault();
      svg.setPointerCapture?.(e.pointerId);
      const mode = $("zoneModeSelect").value;
      dragStart = pt;
      if (mode === "motion") {
        const existing = state.zoneDraftMotion;
        const ri = Math.max(0, Math.min(17, Math.floor((pt.y / 1000) * 18)));
        const ci = Math.max(0, Math.min(21, Math.floor((pt.x / 1000) * 22)));
        paintVal = existing && existing[ri] && existing[ri][ci] ? 0 : 1;
        toggleCell(pt, paintVal);
      }
    });

    svg.addEventListener("pointermove", (e) => {
      if (!state.zoneDrawMode || !dragStart) return;
      const pt = normPtFromEvent(e);
      if (!pt) return;
      const mode = $("zoneModeSelect").value;
      if (mode === "motion") {
        toggleCell(pt, paintVal);
      } else if (mode === "line") {
        state.zoneDraftLine = [dragStart, pt];
        scheduleZoneRender();
      } else if (mode === "field") {
        const dist = Math.hypot(pt.x - dragStart.x, pt.y - dragStart.y);
        if (dist > 25) {
          const x1 = Math.min(dragStart.x, pt.x);
          const x2 = Math.max(dragStart.x, pt.x);
          const y1 = Math.min(dragStart.y, pt.y);
          const y2 = Math.max(dragStart.y, pt.y);
          state.zoneDraftField = [
            { x: x1, y: y1 },
            { x: x2, y: y1 },
            { x: x2, y: y2 },
            { x: x1, y: y2 },
          ];
          scheduleZoneRender();
        }
      }
    });

    svg.addEventListener("pointerup", (e) => {
      if (!state.zoneDrawMode || !dragStart) return;
      const pt = normPtFromEvent(e) || dragStart;
      const start = dragStart;
      dragStart = null;
      const mode = $("zoneModeSelect").value;
      if (mode === "motion") return;
      const dist = Math.hypot(pt.x - start.x, pt.y - start.y);
      if (dist > 25) {
        if (mode === "line") {
          state.zoneDraftLine = [start, pt];
          state.zoneClickPts = [];
          toast("越界线已绘制，点击「保存到摄像头」生效", "");
        } else if (mode === "field") {
          const x1 = Math.min(start.x, pt.x);
          const x2 = Math.max(start.x, pt.x);
          const y1 = Math.min(start.y, pt.y);
          const y2 = Math.max(start.y, pt.y);
          state.zoneDraftField = [
            { x: x1, y: y1 },
            { x: x2, y: y1 },
            { x: x2, y: y2 },
            { x: x1, y: y2 },
          ];
          state.zoneClickPts = [];
          toast("入侵区域已绘制，点击「保存到摄像头」生效", "");
        }
        renderZoneOverlay();
        return;
      }
      // Click-to-place vertices fallback
      state.zoneClickPts.push(pt);
      if (mode === "line" && state.zoneClickPts.length === 2) {
        state.zoneDraftLine = state.zoneClickPts.slice(0, 2);
        state.zoneClickPts = [];
        toast("越界线已绘制，点击「保存到摄像头」生效", "");
      } else if (mode === "field" && state.zoneClickPts.length === 4) {
        state.zoneDraftField = state.zoneClickPts.slice(0, 4);
        state.zoneClickPts = [];
        toast("入侵区域已绘制，点击「保存到摄像头」生效", "");
      }
      renderZoneOverlay();
    });
  })();

  window.addEventListener("resize", renderZoneOverlay);
  $("liveImg").addEventListener("load", renderZoneOverlay);

  $("recordBtn").addEventListener("click", (e) => withBusy(e.currentTarget, toggleRecording));
  $("mediaRecBtn").addEventListener("click", (e) => withBusy(e.currentTarget, toggleRecording));
  $("refreshMediaBtn").addEventListener("click", loadMedia);
  $("mediaModalClose").addEventListener("click", closeMediaModal);
  $("mediaModal").addEventListener("click", (e) => {
    if (e.target === $("mediaModal")) closeMediaModal();
  });

  $("tlToggleBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      if (state.timelapseRunning) {
        const res = await api("/api/timelapse/stop", { method: "POST", body: "{}" });
        applyTimelapseUI(res.timelapse);
        toast("已停止定时抓拍", "ok");
      } else {
        const interval = Number($("tlIntervalInput").value || 30);
        const res = await api("/api/timelapse/start", {
          method: "POST",
          body: JSON.stringify({ interval_sec: interval }),
        });
        applyTimelapseUI(res.timelapse);
        toast(`已开启定时抓拍（每 ${res.timelapse.interval_sec} 秒）`, "ok");
      }
    } catch (err) {
      toast("定时抓拍操作失败: " + err.message, "err");
    }
  }));

  $("refreshPatrolsBtn").addEventListener("click", loadPatrols);
  $("savePatrolBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    const id = Number($("patrolIdInput").value);
    const name = $("patrolNameInput").value.trim() || `巡航${id}`;
    const speed = Number($("patrolSpeedInput").value || 15);
    const delay = Number($("patrolDelayInput").value || 15);
    const rawSeq = $("patrolPresetsInput").value.trim();
    const sequences = rawSeq
      .split(/[,，\s]+/)
      .filter(Boolean)
      .map((token) => {
        const m = token.match(/^(\d+)(?:@(\d+)\/(\d+))?$/);
        if (!m) return null;
        return {
          preset_id: Number(m[1]),
          speed: m[2] ? Number(m[2]) : speed,
          delay: m[3] ? Number(m[3]) : delay,
        };
      })
      .filter((s) => s && Number.isInteger(s.preset_id) && s.preset_id >= 1);
    if (!sequences.length) {
      toast("请输入至少一个有效的预置位编号（如 1,2,3 或 1@15/20,2@30/10）", "err");
      return;
    }
    try {
      await api("/api/ptz/patrol/save", {
        method: "POST",
        body: JSON.stringify({
          id,
          name,
          enabled: true,
          sequences,
        }),
      });
      toast(`已保存巡航路径 #${id}`, "ok");
      loadPatrols();
    } catch (err) {
      toast("保存巡航失败: " + err.message, "err");
    }
  }));

  $("applySmartBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const res = await api("/api/events/smart", {
        method: "POST",
        body: JSON.stringify({
          line_enabled: $("smartLineChk").checked,
          field_enabled: $("smartFieldChk").checked,
        }),
      });
      if (res.smart) {
        $("smartLineChk").checked = !!res.smart.line_enabled;
        $("smartFieldChk").checked = !!res.smart.field_enabled;
      }
      toast("智能侦测开关已应用", "ok");
    } catch (err) {
      toast("应用智能侦测失败: " + err.message, "err");
    }
  }));

  $("audVolRange").addEventListener("input", () => {
    $("audVolVal").textContent = $("audVolRange").value;
  });
  $("applyAudioBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const res = await api("/api/audio", {
        method: "POST",
        body: JSON.stringify({
          audio_enabled: $("audEnabledChk").checked,
          two_way_enabled: $("audTwoWayChk").checked,
          stream_audio_enabled: $("audStreamChk").checked,
          speaker_volume: Number($("audVolRange").value),
        }),
      });
      applyAudioFields(res.audio);
      toast("音频设置已应用", "ok");
    } catch (err) {
      toast("应用音频设置失败: " + err.message, "err");
    }
  }));

  $("syncTimeBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const res = await api("/api/system/time/sync", { method: "POST", body: "{}" });
      if (res.time && res.time.local_time) {
        $("sysTime").textContent = res.time.local_time;
        $("sysTz").textContent = `${res.time.mode || "manual"} / ${res.time.time_zone || ""}`;
      }
      toast("已同步本机时间到摄像头", "ok");
    } catch (err) {
      toast("同步时间失败: " + err.message, "err");
    }
  }));

  $("saveSnapBtn").addEventListener("click", saveSnapshot);
  $("downloadSnapBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const res = await fetch(`/api/snapshot?download=1&t=${Date.now()}`, { cache: "no-store" });
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(errData.error || `请求失败 (${res.status})`);
      }
      const blob = await res.blob();
      const disp = res.headers.get("Content-Disposition") || "";
      const match = disp.match(/filename="([^"]+)"/);
      const filename = match ? match[1] : `hik_snapshot_${Date.now()}.jpg`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      toast("下载抓拍失败: " + err.message, "err");
    }
  }));

  $("fullscreenBtn").addEventListener("click", toggleFullscreen);
  $("viewport").addEventListener("dblclick", toggleFullscreen);
  $("liveImg").addEventListener("error", () => scheduleMjpegReconnect(1500));

  window.addEventListener("keydown", (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const tag = (e.target && e.target.tagName) || "";
    if (["INPUT", "TEXTAREA", "SELECT"].includes(tag)) return;
    if (e.code === "Escape") {
      if (!$("mediaModal").classList.contains("hidden")) {
        closeMediaModal();
        return;
      }
      if (state.zoneDrawMode) {
        exitZoneDrawMode({ keepDraft: false });
        return;
      }
      if (state.box3dMode) {
        state.box3dMode = false;
        $("toggle3dBtn").classList.remove("active-toggle");
        $("box3dLayer").classList.remove("on");
        if ($("hud3dChip")) $("hud3dChip").style.display = "none";
        return;
      }
    }
    if (e.code === "KeyB") {
      e.preventDefault();
      toggleSidebar();
      return;
    }
    if (e.code === "Space") {
      e.preventDefault();
      stopMove();
      return;
    }
    if (e.code === "KeyP") {
      e.preventDefault();
      saveSnapshot();
      return;
    }
    const vec = KEY_MAP[e.code];
    if (!vec) return;
    e.preventDefault();
    if (e.repeat) return;
    state.activeKey = e.code;
    state.activeKeyMode = state.mode;
    if (state.mode === "step") {
      sendMove(vec[0], vec[1], vec[2], 350);
    } else {
      sendMove(vec[0], vec[1], vec[2]);
    }
  });

  window.addEventListener("keyup", (e) => {
    if (e.code === state.activeKey) {
      const startedMode = state.activeKeyMode;
      state.activeKey = null;
      state.activeKeyMode = null;
      if (startedMode === "hold" || state.moving) stopMove();
    }
  });

  // Safety stop when window loses focus or hides; resume polling & stream on return
  window.addEventListener("blur", () => {
    if (state.moving) stopMove();
    if (state.talking) stopTalking();
  });
  window.addEventListener("beforeunload", () => {
    if (state.talking) {
      navigator.sendBeacon?.("/api/talk/stop", "{}");
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (state.moving) stopMove();
      if (state.talking) stopTalking();
      if (state.pollTimer) {
        clearTimeout(state.pollTimer);
        state.pollTimer = null;
      }
    } else {
      pollStatus();
      if (state.configured && Date.now() - state.lastAutoReconnect > 3000) {
        state.lastAutoReconnect = Date.now();
        refreshMjpegImg();
      }
    }
  });

  // Tabs
  document.querySelectorAll(".side-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("discoverBtn").addEventListener("click", (e) => withBusy(e.currentTarget, discoverCameras));
  $("saveConfigBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const payload = {
        host: $("cfgHost").value.trim(),
        http_port: Number($("cfgHttpPort").value || 80),
        rtsp_port: Number($("cfgRtspPort").value || 554),
        username: $("cfgUser").value.trim() || "admin",
        channel: Number($("cfgChannel").value || 1),
        mac: $("cfgMac").value.trim(),
      };
      const pwd = $("cfgPass").value;
      if (pwd) payload.password = pwd;
      const res = await api("/api/config", { method: "POST", body: JSON.stringify(payload) });
      applyConfigForm(res.config);
      state.infoLoaded = false;
      state.presetsLoaded = false;
      state.capsLoaded = false;
      toast("连接配置已保存，正在重连摄像头...", "ok");
      refreshMjpegImg();
      await loadInfo();
      await loadPresets({ silent: true });
      pollStatus();
    } catch (err) {
      toast("保存配置失败: " + err.message, "err");
    }
  }));

  // Range readout bindings
  IMAGE_SLIDERS.forEach(([inpId, valId]) => {
    $(inpId).addEventListener("input", () => {
      $(valId).textContent = $(inpId).value;
    });
  });

  const QUALITY_PRESETS = {
    ultra1080: {
      label: "极限原画 1080P",
      width: 1920,
      height: 1080,
      codec: "H.265",
      max_fps: 25,
      bitrate_kbps: 8192,
      quality_control: "CBR",
      mjpeg_quality: 1,
    },
    fine1080_265: {
      label: "极清 1080P (H.265)",
      width: 1920,
      height: 1080,
      codec: "H.265",
      max_fps: 25,
      bitrate_kbps: 4096,
      quality_control: "CBR",
      mjpeg_quality: 2,
    },
    hd1080_264: {
      label: "超清 1080P (H.264)",
      width: 1920,
      height: 1080,
      codec: "H.264",
      h264_profile: "High",
      max_fps: 20,
      bitrate_kbps: 4096,
      quality_control: "CBR",
      mjpeg_quality: 2,
    },
    hd960: {
      label: "高清 960P (4:3)",
      width: 1280,
      height: 960,
      codec: "H.264",
      h264_profile: "Main",
      max_fps: 20,
      bitrate_kbps: 3072,
      quality_control: "CBR",
      mjpeg_quality: 3,
    },
    std720: {
      label: "标准 720P",
      width: 1280,
      height: 720,
      codec: "H.264",
      h264_profile: "Main",
      max_fps: 15,
      bitrate_kbps: 2048,
      quality_control: "CBR",
      mjpeg_quality: 4,
    },
    eco720: {
      label: "省流 720P",
      width: 1280,
      height: 720,
      codec: "H.264",
      h264_profile: "Main",
      max_fps: 10,
      bitrate_kbps: 1024,
      quality_control: "CBR",
      mjpeg_quality: 5,
    },
  };

  function updateStreamsUI(streams) {
    if (!Array.isArray(streams) || !streams.length) return;
    state.streamsById = {};
    streams.forEach((s) => { state.streamsById[s.id] = s; });

    const shortStreamLabel = (s) => `${String(s.label || s.id).replace(/\s*\([^)]*\)/g, "")} (${s.id})`;

    const sel = $("streamSelect");
    const cur = sel.value;
    sel.innerHTML = "";
    streams.forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s.id;
      opt.textContent = shortStreamLabel(s);
      sel.appendChild(opt);
    });
    if ([...sel.options].some((o) => o.value === cur)) sel.value = cur;

    const svSel = $("svStreamSelect");
    if (svSel) {
      const svCur = svSel.value;
      svSel.innerHTML = "";
      streams.forEach((s) => {
        const opt = document.createElement("option");
        opt.value = s.id;
        opt.textContent = shortStreamLabel(s);
        svSel.appendChild(opt);
      });
      if ([...svSel.options].some((o) => o.value === svCur)) svSel.value = svCur;
    }

    const sbox = $("sysStreamsBox");
    if (sbox) {
      sbox.innerHTML = streams
        .map((s) =>
          `<div class="mono-line"><b>${escapeHtml(s.id)}</b> ${escapeHtml(s.width)}×${escapeHtml(s.height)} ${escapeHtml(s.codec)} · ${s.max_fps}fps · ${escapeHtml(s.bitrate_kbps)}kbps</div>`
        )
        .join("");
    }
  }

  function highlightActiveQualityPreset(stream, mjpegQ) {
    const grid = $("qualityPresetGrid");
    let matchedKey = "";
    if (grid) {
      grid.querySelectorAll(".q-preset").forEach((btn) => {
        const key = btn.dataset.preset;
        const p = QUALITY_PRESETS[key];
        const matched = !!(
          p &&
          stream &&
          Number(stream.width) === p.width &&
          Number(stream.height) === p.height &&
          stream.codec === p.codec &&
          Math.round(Number(stream.max_fps || 0)) === p.max_fps &&
          Number(stream.bitrate_kbps || 0) === p.bitrate_kbps &&
          Number(mjpegQ || 0) === p.mjpeg_quality
        );
        if (matched) matchedKey = key;
        btn.classList.toggle("active", matched);
      });
    }
    const qSel = $("quickQualitySelect");
    if (qSel && document.activeElement !== qSel) {
      qSel.value = matchedKey;
    }
  }

  function applyStreamVideoFields(data) {
    if (!data) return;
    if (Array.isArray(data.streams) && data.streams.length) {
      updateStreamsUI(data.streams);
    }
    const caps = data.capabilities || {};
    const st = data.stream || {};
    const sid = data.stream_id || st.id || $("svStreamSelect").value;
    if ($("svStreamSelect") && sid) $("svStreamSelect").value = sid;

    const resList = caps.resolutions || [];
    const resSel = $("svResSelect");
    if (resSel && resList.length) {
      resSel.innerHTML = "";
      resList.forEach((r) => {
        const opt = document.createElement("option");
        opt.value = `${r.width}x${r.height}`;
        opt.textContent = r.label || `${r.width}×${r.height}`;
        resSel.appendChild(opt);
      });
      const curRes = `${st.width}x${st.height}`;
      if ([...resSel.options].some((o) => o.value === curRes)) resSel.value = curRes;
    }

    const codecSel = $("svCodecSelect");
    if (codecSel && Array.isArray(caps.codecs) && caps.codecs.length) {
      codecSel.innerHTML = "";
      caps.codecs.forEach((c) => {
        const opt = document.createElement("option");
        opt.value = c;
        opt.textContent = c;
        codecSel.appendChild(opt);
      });
      if (st.codec && [...codecSel.options].some((o) => o.value === st.codec)) {
        codecSel.value = st.codec;
      }
    }

    const fpsSel = $("svFpsSelect");
    if (fpsSel && Array.isArray(caps.fps_options) && caps.fps_options.length) {
      fpsSel.innerHTML = "";
      caps.fps_options.forEach((f) => {
        const opt = document.createElement("option");
        opt.value = String(f);
        opt.textContent = `${f} fps`;
        fpsSel.appendChild(opt);
      });
      const curFps = Number(st.max_fps || 0);
      if (curFps > 0) {
        const nearest = caps.fps_options.reduce((best, x) =>
          Math.abs(x - curFps) < Math.abs(best - curFps) ? x : best
        );
        fpsSel.value = String(nearest);
      }
    }

    const brInput = $("svBitrateInput");
    if (brInput) {
      if (caps.bitrate_min) brInput.min = String(caps.bitrate_min);
      if (caps.bitrate_max) brInput.max = String(caps.bitrate_max);
      if (st.bitrate_kbps) brInput.value = String(st.bitrate_kbps);
    }

    const qctSel = $("svQctSelect");
    if (qctSel && st.quality_control) {
      qctSel.value = st.quality_control;
    }

    const mq = Number(data.mjpeg_quality || 4);
    if ($("svMjpegQ")) {
      $("svMjpegQ").value = String(Math.min(10, Math.max(1, mq)));
      $("svMjpegQVal").textContent = String(mq);
    }

    const topRes = resList[0];
    const maxFps = (caps.fps_options && caps.fps_options[0]) || "--";
    const maxBr = caps.bitrate_max || "--";
    const codecsText = (caps.codecs || []).join("/");
    if ($("svCapsSummary")) {
      $("svCapsSummary").textContent = topRes
        ? `码流 ${sid} 硬件上限：${topRes.width}×${topRes.height} · ${maxFps} fps · ${maxBr} kbps · ${codecsText}`
        : `码流 ${sid}`;
    }

    highlightActiveQualityPreset(st, mq);
  }

  async function loadStreamVideo({ streamId = "", silent = false } = {}) {
    if (!state.configured) return;
    const sid = streamId || ($("svStreamSelect") && $("svStreamSelect").value) || "101";
    try {
      const data = await api(`/api/stream/video?stream_id=${encodeURIComponent(sid)}`);
      applyStreamVideoFields(data);
    } catch (err) {
      if (!silent) toast("读取画质配置失败: " + err.message, "err");
    }
  }

  async function submitStreamVideo(payload, successMsg = "画质设置已应用，画面正在重连") {
    const res = await api("/api/stream/video", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    applyStreamVideoFields(res);
    if (res.stream_worker) {
      applyWorkerUI(res.stream_worker, "", true);
    }
    setTimeout(refreshMjpegImg, 700);
    toast(successMsg, "ok");
  }

  $("refreshCapsBtn").addEventListener("click", loadCapabilitiesOverview);
  $("refreshSysBtn").addEventListener("click", loadCapabilitiesOverview);

  if ($("svMjpegQ")) {
    $("svMjpegQ").addEventListener("input", () => {
      $("svMjpegQVal").textContent = $("svMjpegQ").value;
    });
  }
  if ($("refreshStreamVideoBtn")) {
    $("refreshStreamVideoBtn").addEventListener("click", () => loadStreamVideo());
  }
  if ($("svStreamSelect")) {
    $("svStreamSelect").addEventListener("change", () => {
      loadStreamVideo({ streamId: $("svStreamSelect").value });
    });
  }
  async function applyQualityPresetByKey(key) {
    const preset = QUALITY_PRESETS[key];
    if (!preset) return;
    const mainSid = `${($("cfgChannel") && $("cfgChannel").value) || "1"}01`;
    if ($("streamSelect").value !== mainSid) {
      await api("/api/stream", { method: "POST", body: JSON.stringify({ stream_id: mainSid }) });
    }
    await submitStreamVideo(
      { stream_id: mainSid, ...preset },
      `已切换至「${preset.label}」，画面重连中...`
    );
  }

  if ($("qualityPresetGrid")) {
    $("qualityPresetGrid").querySelectorAll(".q-preset").forEach((btn) => {
      btn.addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
        try {
          await applyQualityPresetByKey(btn.dataset.preset);
        } catch (err) {
          toast("切换画质档位失败: " + err.message, "err");
        }
      }));
    });
  }

  if ($("quickQualitySelect")) {
    $("quickQualitySelect").addEventListener("change", async (e) => {
      const sel = e.currentTarget;
      const key = sel.value;
      if (!key) return;
      sel.disabled = true;
      try {
        await applyQualityPresetByKey(key);
      } catch (err) {
        toast("切换画质档位失败: " + err.message, "err");
        sel.value = "";
      } finally {
        sel.disabled = false;
      }
    });
  }
  if ($("applyStreamVideoBtn")) {
    $("applyStreamVideoBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
      try {
        const sid = $("svStreamSelect").value || "101";
        const [wStr, hStr] = ($("svResSelect").value || "").split("x");
        const payload = {
          stream_id: sid,
          codec: $("svCodecSelect").value,
          max_fps: Number($("svFpsSelect").value),
          bitrate_kbps: Number($("svBitrateInput").value),
          quality_control: $("svQctSelect").value,
          mjpeg_quality: Number($("svMjpegQ").value),
        };
        if (wStr && hStr) {
          payload.width = Number(wStr);
          payload.height = Number(hStr);
        }
        await submitStreamVideo(payload);
      } catch (err) {
        toast("应用画质设置失败: " + err.message, "err");
      }
    }));
  }

  $("applyImageBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const payload = {
        ircut_type: $("imgIrcut").value,
        white_balance: $("imgWb").value,
        focus_style: $("imgFocus").value,
        wdr_mode: $("imgWdr").value,
        flip_enabled: $("imgFlip").checked,
        hlc_enabled: $("imgHlc").checked,
      };
      IMAGE_SLIDERS.forEach(([inpId, _valId, key]) => {
        payload[key] = Number($(inpId).value);
      });
      const res = await api("/api/image", { method: "POST", body: JSON.stringify(payload) });
      applyImageFields(res.image);
      toast("图像设置已应用", "ok");
    } catch (err) {
      toast("应用图像设置失败: " + err.message, "err");
    }
  }));

  $("applyOverlayBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const ovRes = await api("/api/overlays", {
        method: "POST",
        body: JSON.stringify({
          date_time_enabled: $("ovDateTime").checked,
          display_week: $("ovWeek").checked,
          channel_name_enabled: $("ovChannelName").checked,
          privacy_mask_enabled: $("ovPrivacy").checked,
        }),
      });
      const mvRes = await api("/api/events/motion", {
        method: "POST",
        body: JSON.stringify({ enabled: $("evMotion").checked }),
      });
      applyOverlayFields(ovRes.overlays, mvRes);
      toast("叠加与侦测设置已应用", "ok");
    } catch (err) {
      toast("应用设置失败: " + err.message, "err");
    }
  }));

  $("applyParkBtn").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const res = await api("/api/ptz/parkaction", {
        method: "POST",
        body: JSON.stringify({
          enabled: $("parkEnabled").checked,
          parktime: Number($("parkTime").value),
          action_num: Number($("parkPresetNum").value),
        }),
      });
      applyParkFields(res.parkaction);
      toast("守望动作已保存", "ok");
    } catch (err) {
      toast("保存守望动作失败: " + err.message, "err");
    }
  }));

  // Initial load: avoid duplicate /api/status on first paint when loadInfo already fetches PTZ/worker
  loadConfig().then(() => {
    if (state.configured) {
      Promise.allSettled([
        loadInfo({ silent: true }),
        loadPresets({ silent: true }),
        loadStreamVideo({ silent: true }),
      ]).finally(() => schedulePoll(1500));
    } else {
      pollStatus();
    }
  });
})();
