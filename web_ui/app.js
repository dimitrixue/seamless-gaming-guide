/* 引路人 · Pudding-Inspired Desktop WebView2 Application Logic */
(function () {
  "use strict";

  const PAGE_TITLES = {
    home: "首页与今日建议",
    wiki: "随行百科问答",
    persona: "定制引路人",
    workshop: "创意工坊",
    settings: "设置中心",
  };

  const VOICE_LABELS = {
    ready: "语音就绪",
    local_fallback: "离线语音兜底",
    opening: "准备中",
    listening: "正在听",
    thinking: "生成中",
    playing: "播报中",
    answering: "生成中",
    loading: "识别模型加载中",
    asr_unavailable: "离线识别未就绪",
    off: "语音已关闭",
    offline: "等待连接",
  };

  const HOTKEY_LABELS = [
    ["progressive_guide", "逐层展开防剧透提示（L1→L2→L3）"],
    ["toggle_collectibles", "开关 3D 收集罗盘"],
    ["voice_assistant", "按住开口说话（全双工语音副驾）"],
    ["fade_hint", "渐隐主提示（取消当前播报）"],
    ["screen_analyze", "按需单帧看图分析（VLM）"],
    ["quick_ask", "文字快速提问与纠偏"],
    ["toggle_hud", "强制隐藏或显示悬浮窗"],
  ];

  const state = {
    page: "home",
    data: null,
    activeGameId: null,
    wikiGameId: null,
    wikiSpoilerFree: true,
    wikiHistory: {},
    wikiQueues: {},
    wikiPoolCursor: {},
    wikiAskedRaw: {},
    wikiPending: {},
    wikiFreshChip: {},
    wikiPendingDraft: null,
    diaryDetailsOpen: false,
    previewAccentKey: {},
    previewTier: {},
    liveStatusSig: "",
    pollOffline: false,
    lastGamesSig: "",
    lastShortcutsSig: "",
    workshopTab: "community",
    workshopCat: "all",
    workshopQuery: "",
    installingIds: new Set(),
    feedbackCat: "功能建议",
    obStep: 0,
    ws: null,
    toastTimer: null,
  };

  const GAME_CSS_PROP_MAP = [
    ["signal", "--game-signal"],
    ["accent", "--game-accent"],
    ["background", "--game-bg"],
    ["surface", "--game-surface"],
    ["border", "--game-border"],
    ["text_primary", "--game-text"],
    ["text_muted", "--game-muted"],
    ["on_accent", "--game-on-accent"],
    ["warning", "--game-warning"],
    ["danger", "--game-danger"],
    ["safe", "--game-safe"],
  ];

  function safeAccentColor(val) {
    const s = String(val || "").trim();
    return /^(?:#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})|rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:\d+(?:\.\d+)?|\.\d+))?\s*\))$/.test(s) ? s : "";
  }

  function applyGameCssVars(el, themeObj) {
    if (!el) return;
    const t = themeObj && typeof themeObj === "object" ? themeObj : null;
    for (const [key, cssVar] of GAME_CSS_PROP_MAP) {
      const val = t && typeof t[key] === "string" && t[key].trim() ? safeAccentColor(t[key].trim()) : "";
      if (val) {
        el.style.setProperty(cssVar, val);
      } else {
        el.style.removeProperty(cssVar);
      }
    }
  }

  function formatWeapon(weapon) {
    if (typeof weapon === "string") {
      const cleaned = weapon.trim();
      return cleaned || "未上报";
    }
    if (!weapon || typeof weapon !== "object" || Array.isArray(weapon)) {
      return "未上报";
    }
    const name = typeof weapon.name === "string" ? weapon.name.trim() : "";
    if (!name) return "未上报";
    const hasLoaded = typeof weapon.ammo_loaded === "number" && Number.isFinite(weapon.ammo_loaded);
    const hasTotal = typeof weapon.ammo_total === "number" && Number.isFinite(weapon.ammo_total);
    if (hasLoaded && hasTotal) return `${name} (${weapon.ammo_loaded}/${weapon.ammo_total})`;
    if (hasLoaded) return `${name} (弹匣 ${weapon.ammo_loaded})`;
    if (hasTotal) return `${name} (总计 ${weapon.ammo_total})`;
    return name;
  }

  function formatPosition(pos) {
    if (!pos || typeof pos !== "object") return "未上报";
    const vals = ["x", "y", "z"].map((k) => {
      const v = pos[k];
      return typeof v === "number" && Number.isFinite(v) ? v.toFixed(1) : null;
    });
    if (vals.every((v) => v === null)) return "未上报";
    return vals.map((v) => (v === null ? "—" : v)).join(", ");
  }

  function renderHotkeySpans(bindings) {
    const b = bindings || {};
    const defaults = {
      progressive_guide: "指引键",
      toggle_collectibles: "罗盘键",
      voice_assistant: "语音键",
      fade_hint: "收起键",
      toggle_hud: "显隐键",
    };
    document.querySelectorAll("[data-hotkey]").forEach((el) => {
      const key = el.dataset.hotkey;
      const bound = typeof b[key] === "string" && b[key].trim() ? b[key].trim() : "";
      el.textContent = bound || defaults[key] || "";
    });
  }

  function renderLiveStatusStrip(container, game) {
    if (!container) return;
    const ls = !state.pollOffline && game && game.connected ? game.live_status : null;
    const chips = ls && Array.isArray(ls.chips) ? ls.chips : [];
    const line = ls && typeof ls.line === "string" && ls.line.trim() ? ls.line.trim() : "";
    if (!chips.length && !line) {
      if (state.liveStatusSig !== "") {
        container.textContent = "";
        container.hidden = true;
        state.liveStatusSig = "";
      } else {
        container.hidden = true;
      }
      return;
    }
    const sig = JSON.stringify({ gid: game.game_id, chips, line });
    if (sig === state.liveStatusSig) {
      container.hidden = false;
      return;
    }
    state.liveStatusSig = sig;
    container.textContent = "";
    if (chips.length) {
      chips.forEach((chip) => {
        if (!chip || typeof chip.text !== "string" || !chip.text.trim()) return;
        const el = document.createElement("span");
        const tone = typeof chip.tone === "string" ? chip.tone : "normal";
        el.className = "live-chip tone-" + tone;
        if (chip.emphasis === true) el.classList.add("is-emphasis");
        if (chip.pulse === true) el.classList.add("is-pulse");
        const safeChipCol = typeof chip.color === "string" ? safeAccentColor(chip.color) : "";
        if (safeChipCol) {
          el.style.setProperty("--chip-color", safeChipCol);
          el.classList.add("has-color");
        }
        const m = chip.meter;
        if (
          m &&
          Number.isInteger(m.value) &&
          Number.isInteger(m.max) &&
          m.max >= 1 &&
          m.max <= 10 &&
          m.value >= 0 &&
          m.value <= m.max &&
          typeof m.filled === "string" &&
          m.filled.length === 1 &&
          typeof m.empty === "string" &&
          m.empty.length === 1
        ) {
          el.textContent = m.filled.repeat(m.value) + m.empty.repeat(m.max - m.value);
          el.setAttribute("aria-label", chip.text);
          el.title = chip.text;
          el.classList.add("is-meter");
        } else {
          el.textContent = chip.text;
        }
        container.appendChild(el);
      });
    } else {
      const el = document.createElement("span");
      el.className = "live-chip tone-muted";
      el.textContent = line;
      container.appendChild(el);
    }
    container.hidden = false;
  }

  function hotkeyRegBadge(actionKey, hud) {
    if (!hud || !hud.hud_connected) return { text: "未验证", cls: "unknown" };
    const statusMap = hud.hotkey_status;
    if (!statusMap || typeof statusMap !== "object" || !(actionKey in statusMap)) {
      return { text: "未验证", cls: "unknown" };
    }
    const val = statusMap[actionKey];
    if (val === null) return { text: "已注册", cls: "ok" };
    if (val === "raw_input") return { text: "物理键", cls: "ok" };
    if (val === "disabled") return { text: "已停用", cls: "muted" };
    if (val === "non_windows_platform" || val === "native_hotkeys_disabled") {
      return { text: "未验证", cls: "unknown" };
    }
    if (typeof val === "string" && val.startsWith("fallback_polling")) {
      return { text: "轮询兜底", cls: "warn" };
    }
    return { text: "注册异常", cls: "warn" };
  }

  // Interpolated values always represent text, including quoted attribute values.
  function html(parts, ...values) {
    const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
    return parts.reduce((out, part, i) => out + (i ? String(values[i - 1] ?? "")
      .replace(/[&<>"']/g, ch => entities[ch]) : "") + part, "");
  }

  function normQuestion(text) {
    return String(text || "")
      .replace(/[\s？?。！!，,、:：;；"'“”‘’《》【】\[\]()（）·…—\-]+/g, "")
      .toLowerCase();
  }

  function ensureWikiQueue(game) {
    const gid = game.game_id;
    if (!Array.isArray(state.wikiQueues[gid])) {
      state.wikiQueues[gid] = (game.quick_questions || []).slice(0, 3);
    }
    return state.wikiQueues[gid];
  }

  const $ = (id) => document.getElementById(id);

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
  }

  async function api(path, body = null) {
    const opts = body === null
      ? { method: "GET" }
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        };
    const res = await fetch(path, opts);
    const json = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(json.error || `HTTP ${res.status}`);
    }
    return json;
  }

  function currentGame(gid = null) {
    if (!state.data || !state.data.games.length) return null;
    const target = gid || state.activeGameId || state.data.games[0].game_id;
    return state.data.games.find((g) => g.game_id === target) || state.data.games[0];
  }

  function currentPersona(pid = null) {
    if (!state.data) return null;
    const id = pid || state.data.companion.persona_id;
    return state.data.personas.find((p) => p.id === id) || state.data.personas[0];
  }

  /* ==================== THEME (LIGHT / DARK) ==================== */
  function applyTheme(mode) {
    const target = mode === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = target;
    localStorage.setItem("yinluren-theme", target);
    $("icon-theme").innerHTML =
      target === "dark"
        ? '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>'
        : '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>';
  }

  /* ==================== NAVIGATION ==================== */
  function goPage(page) {
    state.page = page;
    $("topbar-title").textContent = PAGE_TITLES[page] || "引路人";
    document.querySelectorAll(".nav-item").forEach((b) => {
      b.classList.toggle("active", b.dataset.page === page);
    });
    document.querySelectorAll(".page").forEach((s) => {
      s.classList.toggle("active", s.dataset.page === page);
    });
    $("page-scroll").scrollTop = 0;
    if (page === "wiki") renderWiki();
    if (page === "workshop") renderWorkshop();
    if (page === "settings") renderMonitor();
  }

  /* ==================== AUDIO SPEAK / AUDITION ==================== */
  async function speakText(text, voiceId = null, buttonEl = null) {
    const audio = $("tts-audio");
    if (audio.busy) return showToast("正在朗读，请稍候");
    audio.busy = true;
    let url;
    const finish = () => {
      audio.busy = false;
      audio.onended = audio.onerror = null;
      if (url) URL.revokeObjectURL(url);
      if (buttonEl) { buttonEl.disabled = false; buttonEl.textContent = orig; }
    };
    const orig = buttonEl ? buttonEl.textContent : "";
    if (buttonEl) {
      buttonEl.disabled = true;
      buttonEl.textContent = "合成中…";
    }
    try {
      const res = await fetch("/api/v1/desktop/speak", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          voice_id: voiceId || (state.data && state.data.voice_settings.voice_id) || "local",
        }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.error || "语音服务暂不可用");
      }
      const blob = await res.blob();
      url = URL.createObjectURL(blob);
      audio.src = url;
      if (buttonEl) buttonEl.textContent = "正在播放…";
      audio.onended = audio.onerror = finish;
      await audio.play();
    } catch (err) {
      finish();
      showToast(err.message || "语音试听失败");
      if (buttonEl) {
        buttonEl.disabled = false;
        buttonEl.textContent = orig;
      }
    }
  }

  /* ==================== RENDER: SHELL & HEADER ==================== */
  function renderChrome() {
    if (!state.data) return;
    const { hud, health } = state.data;
    const game = currentGame();
    const b = hud.bindings || {};
    const anyLive = state.data.games.some((g) => g.connected);
    const activeLive = !!(game && game.connected);
    const guideKey = b.progressive_guide || "Alt+G";
    const voiceKey = b.voice_assistant || "F1";

    $("sidebar-status-text").textContent = anyLive ? "实机陪伴中" : "随时待命";
    $("sidebar-active-kicker").textContent = activeLive ? "正在陪伴" : "当前选中";
    $("sidebar-game-name").textContent = game ? game.title : "等待游戏";
    $("sidebar-hz").textContent = `${(game ? game.hz : 0).toFixed(1)} Hz`;
    $("sidebar-shortcuts").textContent = hud.voice_enabled
      ? `${guideKey} 指引 · ${voiceKey} 说话`
      : `${guideKey} 指引 · 语音已关`;

    const hudPill = $("topbar-hud-pill");
    hudPill.textContent = hud.hud_connected ? "悬浮 HUD 已同步" : "桌面预览模式";
    hudPill.classList.toggle("online", !!hud.hud_connected);

    for (const id of ["btn-home-guide", "btn-home-compass", "toggle-always-on", "toggle-voice", "toggle-capture"]) {
      $(id).disabled = !hud.hud_connected;
    }
    $("toggle-always-on").checked = !!hud.always_on;
    $("toggle-capture").checked = !!hud.include_in_capture;
    $("toggle-voice").checked = !!hud.voice_enabled;
    $("label-voice-switch").textContent = `${voiceKey} 语音陪玩`;
    const activeVoiceKey = hud.voice_stage && VOICE_LABELS[hud.voice_stage] ? hud.voice_stage : hud.voice_state;
    $("topbar-voice-state").textContent = hud.hud_connected
      ? (VOICE_LABELS[activeVoiceKey] || "语音就绪")
      : "等待连接";
    renderHotkeySpans(b);
    renderHotkeys();
  }

  /* ==================== RENDER: HUD MINI-PREVIEWER ==================== */
  function renderHudPreview(game) {
    const mock = $("hud-mock");
    if (!mock || !game) return;
    const tp = game.theme_preview || {};
    const gid = game.game_id;
    const dyn = tp.dynamic_accents && typeof tp.dynamic_accents === "object" ? tp.dynamic_accents : {};
    const labels = tp.accent_labels && typeof tp.accent_labels === "object" ? tp.accent_labels : {};
    const dynKeys = Object.keys(dyn);
    const chosenKey =
      state.previewAccentKey[gid] && dyn[state.previewAccentKey[gid]]
        ? state.previewAccentKey[gid]
        : dynKeys[0] || "__base__";
    const activeAccent =
      safeAccentColor(chosenKey === "__base__" ? tp.accent || game.accent : dyn[chosenKey]) || "#FA7924";
    const tier = state.previewTier[gid] || "direction";
    const flatPanel = !!tp.flat_panel;
    const railPx = Number.isInteger(tp.left_rail_px) ? tp.left_rail_px : 0;
    const topBarPx = Number.isInteger(tp.top_accent_bar_px) ? tp.top_accent_bar_px : (flatPanel ? 0 : 2);
    const radiusPx = Number.isInteger(tp.corner_radius_px) ? tp.corner_radius_px : (flatPanel ? 0 : 4);
    const badgeRadiusPx = Number.isInteger(tp.badge_radius_px) ? tp.badge_radius_px : (flatPanel ? 0 : 3);
    const selBg = safeAccentColor(tp.selection_bg);
    const selFg = safeAccentColor(tp.selection_fg);

    mock.className = "hud-mock" + (flatPanel ? " is-flat" : "") + (railPx > 0 ? " has-rail" : "");
    mock.style.setProperty("--mock-accent", activeAccent);
    mock.style.setProperty("--mock-bg", safeAccentColor(tp.surface) || safeAccentColor(tp.background) || "rgba(16, 18, 24, 0.90)");
    mock.style.setProperty("--mock-border", safeAccentColor(tp.border) || "rgba(104, 122, 148, 0.5)");
    mock.style.setProperty("--mock-text", safeAccentColor(tp.text_primary) || "#F5F7FA");
    mock.style.setProperty("--mock-muted", safeAccentColor(tp.text_muted) || "#9AA8BA");
    mock.style.setProperty("--mock-radius", `${radiusPx}px`);
    mock.style.setProperty("--mock-badge-radius", `${badgeRadiusPx}px`);
    mock.style.setProperty("--mock-rail-w", `${railPx}px`);
    mock.style.setProperty("--mock-topbar-h", `${topBarPx}px`);
    mock.style.setProperty("--mock-tier-bg", selBg || activeAccent);
    mock.style.setProperty("--mock-tier-fg", selFg || "#0B0F14");

    const chip = $("hpv-source-chip");
    if (chip) {
      chip.textContent = game.connected ? "实机已连接 · 皮肤预览" : "离线样例预览";
      chip.className = "meta-chip " + (game.connected ? "green" : "");
    }
    const swatches = $("hpv-accent-swatches");
    if (swatches) {
      swatches.innerHTML = "";
      const entries = dynKeys.length
        ? dynKeys.map((k) => [k, labels[k] || k, safeAccentColor(dyn[k]) || activeAccent])
        : [["__base__", "默认主色", safeAccentColor(tp.accent || game.accent) || "#FA7924"]];
      entries.forEach(([key, lbl, color]) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "hpv-swatch" + (key === chosenKey ? " active" : "");
        btn.style.setProperty("--swatch-color", color);
        const dot = document.createElement("i");
        const txt = document.createElement("span");
        txt.textContent = lbl;
        btn.appendChild(dot);
        btn.appendChild(txt);
        btn.addEventListener("click", () => {
          state.previewAccentKey[gid] = key;
          renderHudPreview(game);
        });
        swatches.appendChild(btn);
      });
    }
    document.querySelectorAll("#hpv-tier-seg .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tier === tier);
    });

    const tierLabels = tp.tier_labels || {};
    $("hud-mock-game").textContent = game.title;
    $("hud-mock-zone").textContent = (game.progress && game.progress.zone_name) || "区域预览";
    $("hud-mock-tier").textContent = tierLabels[tier] || (tier === "walkthrough" ? "L3 · 步骤" : tier === "approach" ? "L2 · 思路" : "L1 · 方向");
    const statusEl = $("hud-mock-status");
    if (statusEl) {
      const ls = !state.pollOffline && game.connected ? game.live_status : null;
      const liveChips = ls && Array.isArray(ls.chips) ? ls.chips : [];
      if (liveChips.length) {
        statusEl.textContent = liveChips.map((c) => c.text).join("  ·  ");
      } else {
        const swLbl = labels[chosenKey] || (chosenKey === "__base__" ? "默认" : chosenKey);
        const styleTag = railPx > 0 ? `${railPx}px 左信号轨` : `顶光 ${topBarPx}px`;
        statusEl.textContent = `● ${swLbl} · ${styleTag} · 圆角 ${radiusPx}px`;
      }
    }
    $("hud-mock-title").textContent = tp.sample_title || game.title;
    const sampleTiers = tp.sample_tiers || {};
    $("hud-mock-body").textContent = sampleTiers[tier] || game.description || "切换上方层数可体验零剧透渐进引导。";
    const foot = $("hud-mock-foot");
    if (foot) {
      const b = (state.data && state.data.hud && state.data.hud.bindings) || {};
      foot.innerHTML = "";
      [
        [b.progressive_guide || "Alt+G", "下一层"],
        [b.toggle_collectibles || "Alt+H", "辅助面板"],
        [b.fade_hint || "F2", "渐隐"],
      ].forEach(([k, lbl]) => {
        const wrap = document.createElement("span");
        wrap.textContent = `${k} ${lbl}`;
        foot.appendChild(wrap);
      });
    }
  }

  /* ==================== RENDER: PAGE 1 HOME ==================== */
  function renderHome() {
    if (!state.data) return;
    const game = currentGame();
    const persona = currentPersona();
    const comp = state.data.companion;
    const hud = state.data.hud;
    const b = hud.bindings || {};
    const modeLabel =
      (state.data.spoiler_modes.find((m) => m.id === comp.spoiler_mode) || {}).label || "严格防剧透";

    $("home-greeting").textContent = `嗨，我是${comp.partner_name}。${persona ? persona.greeting : ""}`;
    $("home-persona-meta").textContent = `${persona ? persona.name : "暖心老友"} · ${modeLabel}`;

    const homeSection = document.querySelector('section.page[data-page="home"]');
    const heroBlock = $("hero-game-block");
    if (game) {
      const gameTheme = !state.pollOffline ? (game.theme || { accent: game.accent, signal: game.accent }) : null;
      applyGameCssVars(homeSection, gameTheme);
      applyGameCssVars(heroBlock, gameTheme);
      $("home-game-title").textContent = game.title;
      $("home-game-desc").textContent = game.description || game.engine;

      const accentBar = $("home-game-accent-bar");
      if (accentBar) accentBar.hidden = true;

      renderLiveStatusStrip($("home-live-status"), game);

      const scWrap = $("home-wiki-shortcuts");
      if (scWrap) {
        const shortcuts = Array.isArray(game.wiki_shortcuts) ? game.wiki_shortcuts.slice(0, 3) : [];
        const scSig = `${game.game_id}:${shortcuts.map((sc) => `${sc.label}=${sc.question}`).join("|")}`;
        if (shortcuts.length) {
          if (scSig !== state.lastShortcutsSig) {
            state.lastShortcutsSig = scSig;
            scWrap.innerHTML = "";
            shortcuts.forEach((sc) => {
              const btn = document.createElement("button");
              btn.type = "button";
              btn.className = "wiki-shortcut-btn";
              btn.textContent = String(sc.label || "");
              btn.title = String(sc.question || "");
              btn.addEventListener("click", () => openWikiShortcut(game.game_id, sc));
              scWrap.appendChild(btn);
            });
          }
          scWrap.hidden = false;
        } else {
          state.lastShortcutsSig = "";
          scWrap.innerHTML = "";
          scWrap.hidden = true;
        }
      }

      const badge = $("home-game-badge");
      if (game.connected) {
        badge.textContent = `实机已连 · ${game.hz.toFixed(1)} Hz`;
        badge.className = "status-badge live";
      } else if (game.running) {
        badge.textContent = "游戏运行中 · 待接插件";
        badge.className = "status-badge running";
      } else {
        badge.textContent = `样例预览 · ${game.engine}`;
        badge.className = "status-badge";
      }

      $("lbl-btn-guide").textContent = `试试看指引 ${b.progressive_guide || "Alt+G"}`;
      $("lbl-btn-compass").textContent = `${hud.collectibles_visible ? "收起" : "打开"}收集罗盘 ${b.toggle_collectibles || "Alt+H"}`;
      const hintKbd = $("home-hint-kbd");
      if (hintKbd) {
        hintKbd.textContent = `${b.fade_hint || "F2"} 收起提示 · ${b.toggle_hud || "F10"} 显隐悬浮窗`;
      }

      // Diary Card (honest chapter progress: 0% shown as 0%, null hidden as 暂无章节进度)
      const p = game.progress || {};
      $("diary-stage").textContent = p.chapter != null ? `第 ${p.chapter} 阶段` : "自由探索";
      $("diary-zone").textContent = p.zone_name || "待机预览";
      const trackEl = $("diary-chapter-track");
      const hasChapterPct =
        Number.isInteger(p.chapter) &&
        Array.isArray(game.chapters) &&
        game.chapters.length > 0 &&
        p.chapter_pct != null &&
        Number.isFinite(Number(p.chapter_pct));
      if (hasChapterPct) {
        const pct = Math.max(0, Math.min(100, Math.round(Number(p.chapter_pct))));
        $("diary-chapter-pct").textContent = `${pct}% 进度`;
        $("diary-chapter-bar").style.width = `${pct}%`;
        if (trackEl) trackEl.hidden = false;
      } else {
        $("diary-chapter-pct").textContent = "暂无章节进度";
        $("diary-chapter-bar").style.width = "0%";
        if (trackEl) trackEl.hidden = true;
      }
      $("diary-cards").textContent = String(game.cards_count || 0);
      $("diary-pois").textContent = String(game.pois_count || 0);

      const detailsEl = $("diary-collection-details");
      const summaryEl = $("diary-collection-summary");
      const groupsEl = $("diary-collection-groups");
      const coll = p.collection;
      if (coll && typeof coll === "object") {
        const groups = Array.isArray(coll.groups) ? coll.groups : [];
        if (coll.state === "complete" && coll.done != null && coll.total != null) {
          $("diary-collected").textContent = `${coll.done}/${coll.total}`;
          summaryEl.textContent = `当前阶段已确认 ${coll.done}/${coll.total}（分类明细）`;
        } else if (coll.state === "partial") {
          $("diary-collected").textContent = "部分可核验";
          summaryEl.textContent = "部分可核验 · 缺失项不算零";
        } else if (coll.state === "replay") {
          $("diary-collected").textContent = "回放样例";
          summaryEl.textContent = "回放样例 · 不计入实时进度";
        } else if (coll.state === "offline") {
          $("diary-collected").textContent = "未连接";
          summaryEl.textContent = "未连接 · 无实时进度";
        } else {
          $("diary-collected").textContent = "待核验";
          summaryEl.textContent = "读取等待或阶段未知";
        }
        if (groups.length) {
          detailsEl.hidden = false;
          detailsEl.open = !!state.diaryDetailsOpen;
          groupsEl.innerHTML = groups.map((grp) => {
            const total = Number(grp.total) || 0;
            const hasDone = grp.done != null && Number.isFinite(Number(grp.done));
            const done = hasDone ? Math.max(0, Number(grp.done)) : 0;
            const pct = hasDone && total > 0 ? Math.max(0, Math.min(100, Math.round((100 * done) / total))) : 0;
            const valText = hasDone ? `${done}/${total}` : `未知/${total}`;
            const cls = hasDone ? "coll-group" : "coll-group is-unknown";
            return html`
              <div class="${cls}">
                <div class="coll-group-row">
                  <span class="coll-group-lbl">${grp.label}</span>
                  <span class="coll-group-val">${valText}</span>
                </div>
                <div class="coll-group-track"><div class="coll-group-fill" style="width:${pct}%"></div></div>
              </div>`;
          }).join("");
        } else {
          detailsEl.hidden = true;
          groupsEl.innerHTML = "";
        }
      } else {
        detailsEl.hidden = true;
        groupsEl.innerHTML = "";
        $("diary-collected").textContent =
          p.collected != null && p.eligible ? `${p.collected}/${p.eligible}` : "待同步";
      }
      $("diary-advice").textContent = game.daily_advice || "进入游戏后会自动同步你的实时目标与建议。";
      renderHudPreview(game);
    } else {
      applyGameCssVars(homeSection, null);
      applyGameCssVars(heroBlock, null);
      renderLiveStatusStrip($("home-live-status"), null);
    }

    // 4-Game Cards (skip DOM rebuild if visual state unchanged to preserve keyboard focus)
    const sig = state.data.games
      .map((g) => `${g.game_id}:${game && g.game_id === game.game_id ? 1 : 0}:${g.connected ? 1 : 0}:${g.running ? 1 : 0}:${g.hz.toFixed(0)}:${g.cards_count}:${g.pois_count}`)
      .join("|");
    if (sig === state.lastGamesSig) return;
    state.lastGamesSig = sig;
    const grid = $("games-grid");
    grid.innerHTML = "";
    state.data.games.forEach((g) => {
      const isSelected = game && g.game_id === game.game_id;
      const pillText = g.connected
        ? `实机 ${g.hz.toFixed(0)}Hz`
        : g.running
        ? "运行中"
        : isSelected
        ? "当前选中"
        : "点击切换";
      const pillCls = g.connected ? "live" : isSelected ? "selected" : "";
      const card = document.createElement("button");
      card.type = "button";
      card.className = "game-card" + (isSelected ? " selected" : "");
      card.innerHTML = html`
        <div class="game-cover-wrap">
          <img class="game-cover" src="${g.cover_url || "/app/assets/mascot.png"}" alt="${g.title}" />
          <span class="game-cover-pill ${pillCls}">${pillText}</span>
        </div>
        <div class="game-card-body">
          <div class="game-card-title">${g.title}</div>
          <div class="game-card-desc">${g.description || g.engine}</div>
          <div class="game-card-foot">
            <span>${g.cards_count} 张攻略卡 · ${g.pois_count} 点位</span>
            <span>${isSelected ? "✓" : "→"}</span>
          </div>
        </div>
      `;
      card.addEventListener("click", () => selectGame(g.game_id));
      grid.appendChild(card);
    });
  }

  async function selectGame(gid) {
    state.activeGameId = gid;
    state.wikiGameId = gid;
    if (state.data && state.data.hud) {
      state.data.hud.active_game_id = gid;
      state.data.hud.tour_active = false;
    }
    renderChrome();
    renderHome();
    try {
      const result = await api("/api/v1/desktop/command", { action: "select_game", game_id: gid, preview: true });
      const g = currentGame(gid);
      showToast(result.hud.hud_connected ? `已请求切换至「${g ? g.title : gid}」` : "已切换桌面预览");
    } catch (err) {
      showToast("切换游戏失败：" + err.message);
    }
  }

  function openWikiShortcut(gid, sc) {
    if (!sc || !sc.question) return;
    state.wikiGameId = gid;
    goPage("wiki");
    const inp = $("wiki-input");
    const existing = inp.value.trim();
    const banner = $("wiki-draft-banner");
    if (existing && existing !== sc.question) {
      state.wikiPendingDraft = { gameId: gid, label: sc.label, question: sc.question };
      $("wiki-draft-text").textContent = `输入框已有草稿，是否替换为「${sc.label}」快捷问题？`;
      banner.hidden = false;
    } else {
      state.wikiPendingDraft = null;
      banner.hidden = true;
      inp.value = sc.question;
    }
    inp.focus();
  }

  /* ==================== RENDER: PAGE 2 WIKI ==================== */
  function saveChapterFor(game) {
    const stages = game && game.chapters && game.chapters.length ? game.chapters : [1];
    const current = game && game.progress ? game.progress.chapter : null;
    return typeof current === "number" ? current : stages[0];
  }

  function renderWiki() {
    if (!state.data) return;
    if (!state.wikiGameId) state.wikiGameId = state.activeGameId || state.data.games[0].game_id;
    const game = currentGame(state.wikiGameId);

    const draftBanner = $("wiki-draft-banner");
    if (draftBanner && (!state.wikiPendingDraft || state.wikiPendingDraft.gameId !== game.game_id)) {
      state.wikiPendingDraft = null;
      draftBanner.hidden = true;
    }

    // Game pills
    const pills = $("wiki-game-pills");
    pills.innerHTML = "";
    state.data.games.forEach((g) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip-btn" + (g.game_id === game.game_id ? " active" : "");
      btn.textContent = g.title;
      btn.addEventListener("click", () => {
        state.wikiGameId = g.game_id;
        renderWiki();
      });
      pills.appendChild(btn);
    });

    // Sync spoiler toggle label with stage-based anti-spoiler policy
    $("toggle-wiki-spoiler").checked = !!state.wikiSpoilerFree;
    $("wiki-spoiler-label").textContent = state.wikiSpoilerFree ? "防剧透（按可用阶段）" : "防剧透已关闭";

    // Quick question FIFO queue chips
    renderWikiChips(game);

    const isPending = !!state.wikiPending[game.game_id];
    $("wiki-send-btn").disabled = isPending;

    // Messages
    const box = $("wiki-messages");
    const list = state.wikiHistory[game.game_id] || [];
    if (!list.length) {
      const p = currentPersona();
      const modeDesc = state.wikiSpoilerFree
        ? "已按可用阶段限制剧透，不会提前泄露后续剧情。"
        : "当前已关闭防剧透，可直接查阅全流程与任意后期内容。";
      box.innerHTML = html`
        <div class="wiki-empty">
          <img src="/app/assets/mascot.png" alt="小引" />
          <h3>${state.data.companion.partner_name} · ${game.title}随行百科</h3>
          <p>${modeDesc}</p>
          <span class="meta-chip accent">${p ? p.name : "暖心老友"} · 知识卡 ${game.cards_count} 张</span>
        </div>
      `;
      return;
    }

    box.innerHTML = "";
    list.forEach((m) => {
      const row = document.createElement("div");
      row.className = `msg-row ${m.role}`;
      const bubble = document.createElement("div");
      bubble.className = "msg-bubble";
      bubble.textContent = m.text;
      row.appendChild(bubble);

      if (m.role === "assistant") {
        const meta = document.createElement("div");
        meta.className = "msg-meta";
        const tag = document.createElement("span");
        tag.textContent = m.meta || "";
        meta.appendChild(tag);

        const readBtn = document.createElement("button");
        readBtn.type = "button";
        readBtn.className = "link-btn subtle";
        readBtn.textContent = "朗读这句";
        readBtn.addEventListener("click", () => speakText(m.text, null, readBtn));
        meta.appendChild(readBtn);
        row.appendChild(meta);
      }
      box.appendChild(row);
    });
    box.scrollTop = box.scrollHeight;
  }

  function renderWikiChips(game) {
    const chips = $("wiki-quick-chips");
    if (!chips || !game) return;
    const gid = game.game_id;
    const queue = ensureWikiQueue(game);
    const pending = state.wikiPending[gid] || null;
    const fresh = state.wikiFreshChip[gid] || null;
    chips.innerHTML = "";

    queue.forEach((q, idx) => {
      const b = document.createElement("button");
      b.type = "button";
      let cls = "chip-btn wiki-chip";
      if (fresh && q === fresh) cls += " chip-enter";
      if (pending && pending.mode === "manual" && idx === 0 && queue.length >= 3) {
        cls += " chip-outgoing";
      }
      b.className = cls;
      b.textContent = q;
      b.dataset.question = q;
      b.disabled = !!pending;
      b.addEventListener("click", () => askWikiQuestion(q, { fromChip: true, chipEl: b }));
      chips.appendChild(b);
    });

    if (pending && pending.mode === "chip") {
      const loader = document.createElement("span");
      loader.className = "wiki-chip-loading";
      loader.innerHTML = '<span class="chip-dot"></span>正在联想新问题…';
      chips.appendChild(loader);
    }

    const rotateBtn = $("btn-wiki-rotate");
    if (rotateBtn) {
      const pool = Array.isArray(game.question_pool) ? game.question_pool : [];
      rotateBtn.hidden = pool.length <= 3;
      rotateBtn.disabled = !!pending;
    }
  }

  function rotateWikiChips() {
    const gid = state.wikiGameId || state.activeGameId;
    if (!gid || state.wikiPending[gid]) return;
    const game = currentGame(gid);
    if (!game) return;
    const pool = Array.isArray(game.question_pool) ? game.question_pool.filter(Boolean) : [];
    if (pool.length <= 3) return;
    const cur = ((state.wikiPoolCursor[gid] || 0) + 3) % pool.length;
    state.wikiPoolCursor[gid] = cur;
    const next = [];
    for (let i = 0; i < 3; i += 1) {
      const q = pool[(cur + i) % pool.length];
      if (!next.includes(q)) next.push(q);
    }
    state.wikiQueues[gid] = next;
    state.wikiFreshChip[gid] = next[0] || null;
    renderWikiChips(game);
  }

  async function askWikiQuestion(questionText, opts = {}) {
    const q = String(questionText || "").trim();
    if (!q || !state.data) return;
    const gid = state.wikiGameId || state.activeGameId;
    if (state.wikiPending[gid]) return;
    const game = currentGame(gid);
    const saveChapter = saveChapterFor(game);
    const spoilerFree = !!state.wikiSpoilerFree;

    const queue = ensureWikiQueue(game);
    const askedRaw = (state.wikiAskedRaw[gid] = state.wikiAskedRaw[gid] || []);
    const nq = normQuestion(q);

    // Build exclusion list: currently visible chips first, then session asked history
    const excludeList = [];
    const seenExclude = new Set();
    const pushExclude = (item) => {
      const s = String(item || "").trim();
      const ns = normQuestion(s);
      if (!ns || seenExclude.has(ns)) return;
      seenExclude.add(ns);
      excludeList.push(s);
    };
    queue.forEach(pushExclude);
    askedRaw.forEach(pushExclude);
    pushExclude(q);

    if (!askedRaw.some((x) => normQuestion(x) === nq)) {
      askedRaw.push(q);
    }

    const matchIdx = queue.findIndex((item) => normQuestion(item) === nq);
    const fromChip = !!opts.fromChip || matchIdx !== -1;

    if (fromChip && matchIdx !== -1) {
      const removedText = queue[matchIdx];
      state.wikiPending[gid] = { mode: "chip", removedText, removedIdx: matchIdx };
      const allChipEls = Array.from($("wiki-quick-chips").querySelectorAll(".wiki-chip"));
      allChipEls.forEach((el) => {
        el.disabled = true;
      });
      const targetEl =
        opts.chipEl ||
        allChipEls.find((el) => normQuestion(el.dataset.question) === nq);
      if (targetEl) {
        targetEl.classList.add("chip-exit");
        await new Promise((resolve) => setTimeout(resolve, 160));
        if (state.wikiQueues[gid] !== queue) return;
      }
      const curIdx = queue.findIndex((item) => normQuestion(item) === nq);
      if (curIdx !== -1) {
        queue.splice(curIdx, 1);
      }
    } else {
      state.wikiPending[gid] = { mode: "manual" };
    }

    const hist = (state.wikiHistory[gid] = state.wikiHistory[gid] || []);
    hist.push({ role: "user", text: q });
    if (state.wikiGameId === gid) $("wiki-input").value = "";
    state.wikiFreshChip[gid] = null;
    renderWiki();

    try {
      const res = await api("/api/v1/guide/ask", {
        game_id: gid,
        question: q,
        hint_level: "approach",
        source: "desktop_wiki",
        chapter: saveChapter,
        spoiler_free: spoilerFree,
        exclude_questions: excludeList,
      });
      if (state.wikiQueues[gid] !== queue) return;
      const body = (res.hud_hint && res.hud_hint.body) || "暂时没有查到相关内容。";
      const src = (res.llm_metrics && res.llm_metrics.source) === "ai" ? "AI 伴侣实时回答" : "本地知识库";
      const ms = (res.llm_metrics && res.llm_metrics.latency_ms) || 0;
      const modeTag = spoilerFree ? "防剧透已开" : "全百科模式";
      hist.push({ role: "assistant", text: body, meta: `${src} · ${modeTag} · ${ms}ms` });

      const pending = state.wikiPending[gid];
      const followUp = String(
        (res.context_summary && res.context_summary.follow_up_question) || ""
      ).trim();
      if (followUp) {
        if (pending && pending.mode === "manual") {
          while (queue.length >= 3) queue.shift();
        }
        const nf = normQuestion(followUp);
        if (!queue.some((item) => normQuestion(item) === nf)) {
          queue.push(followUp);
          while (queue.length > 3) queue.shift();
          state.wikiFreshChip[gid] = followUp;
          setTimeout(() => {
            if (state.wikiFreshChip[gid] === followUp) {
              state.wikiFreshChip[gid] = null;
            }
          }, 500);
        }
      } else if (pending && pending.mode === "chip" && pending.removedText && queue.length < 3) {
        queue.splice(Math.min(pending.removedIdx, queue.length), 0, pending.removedText);
      }
    } catch (err) {
      if (state.wikiQueues[gid] !== queue) return;
      hist.push({ role: "assistant", text: `请求失败：${err.message}`, meta: "错误提示" });
      const pending = state.wikiPending[gid];
      if (pending && pending.mode === "chip" && pending.removedText && queue.length < 3) {
        queue.splice(Math.min(pending.removedIdx, queue.length), 0, pending.removedText);
      }
    } finally {
      if (state.wikiQueues[gid] === queue) {
        state.wikiPending[gid] = null;
        if (state.wikiGameId === gid) renderWiki();
      }
    }
  }

  /* ==================== RENDER: PAGE 3 PERSONA ==================== */
  function renderPersona() {
    if (!state.data) return;
    const comp = state.data.companion;
    const voice = state.data.voice_settings;
    const persona = currentPersona();

    $("pv-partner-name").textContent = comp.partner_name;
    $("pv-persona-name").textContent = persona ? persona.name : "";
    $("pv-spoiler-label").textContent =
      (state.data.spoiler_modes.find((m) => m.id === comp.spoiler_mode) || {}).label || "严格防剧透";
    $("pv-quote").textContent = `“${persona ? persona.greeting : ""}”`;

    $("input-partner-name").value = comp.partner_name;
    $("input-custom-prompt").value = comp.custom_persona_prompt || "";

    document.querySelectorAll("#spoiler-mode-seg .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === comp.spoiler_mode);
    });
    document.querySelectorAll("#voice-id-seg .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.voice === voice.voice_id);
    });
    $("range-duck").value = String(voice.duck_percent);
    $("lbl-duck-val").textContent = `${voice.duck_percent}%`;
    $("chk-auto-screen").checked = !!voice.auto_screen;
    $("chk-reminders").checked = !!voice.reminders;

    const grid = $("persona-grid");
    grid.innerHTML = "";
    state.data.personas.forEach((p) => {
      const card = document.createElement("button");
      card.type = "button";
      card.className = "persona-card" + (p.id === comp.persona_id ? " selected" : "");
      card.innerHTML = html`
        <div class="persona-card-top">
          <span class="persona-card-name">${p.name}</span>
          <span class="meta-chip ${p.id === comp.persona_id ? "accent" : ""}">${p.tag}</span>
        </div>
        <div class="persona-card-desc">${p.style_desc}</div>
        <div class="persona-card-quote">“${p.greeting}”</div>
      `;
      card.addEventListener("click", () => {
        comp.persona_id = p.id;
        if (!comp.partner_name || state.data.personas.some((x) => x.default_nick === comp.partner_name)) {
          comp.partner_name = p.default_nick;
        }
        renderPersona();
      });
      grid.appendChild(card);
    });
  }

  async function savePersonaAndVoice() {
    const comp = state.data.companion;
    const voice = state.data.voice_settings;
    comp.partner_name = $("input-partner-name").value.trim() || "小引";
    comp.custom_persona_prompt = $("input-custom-prompt").value.trim();
    voice.duck_percent = Number($("range-duck").value);
    voice.auto_screen = $("chk-auto-screen").checked;
    voice.reminders = $("chk-reminders").checked;

    try {
      const {partner_name, persona_id, custom_persona_prompt, spoiler_mode} = comp;
      await api("/api/v1/desktop/companion", {partner_name, persona_id, custom_persona_prompt, spoiler_mode});
      await api("/api/v1/desktop/voice", voice);
      renderHome();
      renderPersona();
      showToast(`已保存！${comp.partner_name}的新性格与语音设置已实时生效`);
    } catch (err) {
      showToast("保存失败：" + err.message);
    }
  }

  /* ==================== RENDER: PAGE 4 WORKSHOP ==================== */
  function renderWorkshop() {
    if (!state.data) return;
    $("installed-count").textContent = String(state.data.games.length);
    $("workshop-filters").style.display = state.workshopTab === "community" ? "flex" : "none";
    const grid = $("workshop-grid");
    grid.innerHTML = "";

    if (state.workshopTab === "installed") {
      state.data.games.forEach((g) => {
        const card = document.createElement("div");
        card.className = "ws-card";
        card.innerHTML = html`
          <div class="ws-head">
            <span class="ws-badge-icon" style="background:${g.accent}">${g.title.slice(0, 1)}</span>
            <div class="ws-title-wrap">
              <div class="ws-title">${g.title}</div>
              <div class="ws-author">${g.engine} · ${g.adapter_type || "只读插件"}</div>
            </div>
            <span class="meta-chip green">已安装</span>
          </div>
          <div class="ws-summary">${g.description || "已完整接入统一网关与防剧透知识引擎"}</div>
          <div class="ws-foot">
            <span class="ws-author">${g.cards_count} 攻略卡 · ${g.pois_count} 点位</span>
            <button class="btn small" data-open="${g.game_id}">打开目录</button>
          </div>
        `;
        card.querySelector("[data-open]").addEventListener("click", async () => {
          try {
            await api("/api/v1/desktop/command", { action: "open_plugin_folder", game_id: g.game_id });
          } catch (err) {
            showToast("打开目录失败：" + err.message);
          }
        });
        grid.appendChild(card);
      });
      return;
    }

    const q = state.workshopQuery.trim().toLowerCase();
    const previewSet = new Set(state.data.companion.workshop_preview_ids || []);
    const list = (state.data.community || []).filter((item) => {
      if (state.workshopCat !== "all" && item.category !== state.workshopCat) return false;
      if (q && !(item.title + item.summary + item.author).toLowerCase().includes(q)) return false;
      return true;
    });

    if (!list.length) {
      grid.innerHTML = html`<p class="muted-note">没有找到匹配的社区助手，换个关键词试试。</p>`;
      return;
    }

    list.forEach((item) => {
      const added = previewSet.has(item.id);
      const busy = state.installingIds.has(item.id);
      const card = document.createElement("div");
      card.className = "ws-card";
      card.innerHTML = html`
        <div class="ws-head">
          <span class="ws-badge-icon" style="background:${item.accent}">${item.title.slice(0, 1)}</span>
          <div class="ws-title-wrap">
            <div class="ws-title">${item.title}</div>
            <div class="ws-author">作者：${item.author} · ★ ${item.rating} · ${item.downloads}</div>
          </div>
          <span class="meta-chip">${item.category}</span>
        </div>
        <div class="ws-summary">${item.summary}</div>
        <div class="ws-foot">
          <span class="ws-author">社区预览概念</span>
          <button class="btn small ${added ? "" : "primary"}" ${busy ? "disabled" : ""}>
            ${busy ? "模拟安装中…" : added ? "已加入预览库 ✓" : "体验安装"}
          </button>
        </div>
      `;
      card.querySelector("button").addEventListener("click", () => toggleWorkshopPreview(item));
      grid.appendChild(card);
    });
  }

  let wishlistSave = Promise.resolve();
  async function toggleWorkshopPreview(item) {
    if (state.installingIds.has(item.id)) return;
    state.installingIds.add(item.id);
    renderWorkshop();
    if (!state.data.companion.workshop_preview_ids.includes(item.id)) {
      await new Promise(resolve => setTimeout(resolve, 1200));
    }
    // Serialize updates so concurrent previews cannot overwrite each other.
    wishlistSave = wishlistSave.then(async () => {
      const ids = new Set(state.data.companion.workshop_preview_ids);
      const remove = ids.delete(item.id);
      if (!remove) ids.add(item.id);
      const result = await api("/api/v1/desktop/companion", { workshop_preview_ids: [...ids] });
      state.data.companion.workshop_preview_ids = result.companion.workshop_preview_ids;
      showToast(remove ? `已从预览库移除「${item.title}」` : `「${item.title}」已加入预览库（概念演示）`);
    }).catch(err => showToast("保存失败：" + err.message)).finally(() => {
      state.installingIds.delete(item.id);
      renderWorkshop();
    });
  }

  /* ==================== RENDER: PAGE 5 SETTINGS ==================== */
  function renderSettings() {
    if (!state.data) return;
    const llm = state.data.llm;
    $("api-status-chip").textContent = llm.is_configured ? "已配置" : "未配 Key（本地模式）";
    $("api-status-chip").className = "meta-chip " + (llm.is_configured ? "green" : "");
    $("api-base-url").value = llm.base_url || "";
    $("api-model").value = llm.model || "";
    $("api-key").value = "";
    $("api-key").placeholder = llm.has_api_key
      ? `已保存密钥（${llm.api_key_preview}），留空即保持不变`
      : "粘贴你的 sk-... 密钥（Ollama 本地模型可留空）";
    $("api-effort").value = llm.reasoning_effort || "low";

    const pgrid = $("api-preset-grid");
    pgrid.innerHTML = "";
    (llm.presets || []).forEach((p) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const active = (llm.base_url || "").startsWith(p.base_url.replace(/\/v1$/, ""));
      btn.className = "preset-btn" + (active ? " active" : "");
      btn.innerHTML = html`<span class="preset-name">${p.name}</span><span class="preset-note">${p.note}</span>`;
      btn.addEventListener("click", () => {
        $("api-base-url").value = p.base_url;
        $("api-base-url").dispatchEvent(new Event("input"));
        $("api-model").value = p.model;
        $("api-effort").value = "off";
        document.querySelectorAll(".preset-btn").forEach((x) => x.classList.remove("active"));
        btn.classList.add("active");
        showToast(`已填入 ${p.name} 推荐地址与模型`);
      });
      pgrid.appendChild(btn);
    });

    renderMonitor();
    renderHotkeysAndFeedback();
  }

  function renderMonitor() {
    if (!state.data) return;
    const { health, hud, games } = state.data;
    const active = currentGame();
    const running = games.filter((g) => g.running);
    const connected = games.filter((g) => g.connected);

    $("mon-gateway").textContent = health.status === "ok" ? "运行正常" : "离线";
    $("mon-uptime").textContent = `127.0.0.1:17890 · 在线 ${health.uptime_sec || 0}s`;

    if (connected.length) {
      $("mon-process").textContent = `${connected.length} 款已连`;
      $("mon-process-sub").textContent = connected.map((g) => g.title).join("、");
    } else if (running.length) {
      $("mon-process").textContent = `${running.length} 款运行中`;
      $("mon-process-sub").textContent = running.map((g) => g.title).join("、") + "（待接插件）";
    } else {
      $("mon-process").textContent = "等待游戏";
      $("mon-process-sub").textContent = `已监测 ${games.length} 款游戏进程`;
    }

    $("mon-hz").textContent = `${(active ? active.hz : 0).toFixed(1)} Hz`;
    $("mon-hz-sub").textContent = active ? active.title : "无活跃游戏";

    const t = active?.telemetry_summary || {};
    const point = formatPosition(t.position);
    const hpText = typeof t.hp === "number" && Number.isFinite(t.hp) ? String(t.hp) : "未上报";
    const weaponText = formatWeapon(t.weapon);
    const caps = Object.entries(active?.capabilities || {}).filter(([, on]) => on === true).map(([key]) => key);
    const monSummary = $("mon-summary");
    if (monSummary) {
      const sourceLabel = active?.connected ? "实时" : active?.is_replay ? "回放样例" : active?.has_frame ? "最近一帧" : "样例";
      monSummary.textContent = `${sourceLabel} · ${active?.progress?.zone_name ?? "未知区域"} · 坐标 ${point} · 生命值 ${hpText} · 装备 ${weaponText}` +
        (caps.length ? " · 支持 " + caps.join("、") : "");
    }
    const strip = $("mon-status-strip");
    if (strip) {
      const ageRaw = active ? active.last_seen_age_sec : null;
      const hasAge = ageRaw != null && Number.isFinite(Number(ageRaw));
      const ageText = hasAge ? ` · ${Number(ageRaw).toFixed(1)}s` : "";
      const procBadge = active?.running
        ? { text: "运行中", cls: "ok" }
        : { text: "未启动", cls: "unknown" };
      let telBadge;
      if (active?.connected) {
        telBadge = { text: `实时${ageText}`, cls: "ok" };
      } else if (active?.is_replay) {
        telBadge = { text: "回放样例", cls: "warn" };
      } else if (active?.has_frame && hasAge) {
        telBadge = { text: `超时${ageText}`, cls: "warn" };
      } else if (active?.running) {
        telBadge = { text: "等待遥测，请检查插件是否启用", cls: "warn" };
      } else {
        telBadge = { text: "未连接", cls: "unknown" };
      }
      const hudBadge = hud.hud_connected
        ? { text: "在线", cls: "ok" }
        : { text: "未连接", cls: "warn" };
      const items = [
        { k: "进程", ...procBadge },
        { k: "遥测", ...telBadge },
        { k: "HUD", ...hudBadge },
      ];
      if (active?.has_loader_checks) {
        items.push({ k: "安装", text: "安装文件未检查", cls: "unknown" });
      }
      strip.innerHTML = items.map((it) => html`
        <span class="mon-pill ${it.cls}">
          <span class="mon-dot" aria-hidden="true"></span>
          <span>${it.k}：${it.text}</span>
        </span>
      `).join("");
    }
    const vm = hud.last_voice_metrics || {};
    const voiceKey = (hud.bindings || {}).voice_assistant || "F1";
    if (vm.total_ms || vm.llm_first_ms || vm.asr_ms) {
      $("mon-voice-ms").textContent = `${vm.total_ms || vm.llm_first_ms || vm.asr_ms} ms`;
      $("mon-voice-sub").textContent = `ASR ${vm.asr_ms ?? "-"} / LLM ${vm.llm_first_ms ?? "-"} / TTS ${vm.tts_first_ms ?? "-"} ms`;
    } else {
      $("mon-voice-ms").textContent = "待触发";
      $("mon-voice-sub").textContent = `按住 ${voiceKey} 提问后自动统计`;
    }
  }

  function renderHotkeys() {
    if (!state.data) return;
    const hud = state.data.hud || {};
    const b = hud.bindings || {};
    const aliases = hud.hotkey_aliases && typeof hud.hotkey_aliases === "object" ? hud.hotkey_aliases : {};
    const table = $("hotkey-table");
    if (table) {
      table.innerHTML = "";
      HOTKEY_LABELS.forEach(([key, desc]) => {
        const reg = hotkeyRegBadge(key, hud);
        const aliasSpec = typeof aliases[key] === "string" ? aliases[key].trim() : "";
        const aliasHtml = aliasSpec
          ? html`<kbd class="hk-alias">${aliasSpec}</kbd><span class="hk-status alias">配置别名</span>`
          : "";
        const row = document.createElement("div");
        row.className = "hk-row";
        row.innerHTML =
          html`
          <span class="hk-desc">${desc}</span>
          <span class="hk-keys">
            <kbd>${b[key] || "-"}</kbd>
            <span class="hk-status ${reg.cls}">${reg.text}</span>` +
          aliasHtml +
          `</span>`;
        table.appendChild(row);
      });
    }
    const guideKey = b.progressive_guide || "Alt+G";
    const voiceKey = b.voice_assistant || "F1";
    const fadeKey = b.fade_hint || "F2";
    const gTitle = $("tut-guide-title");
    const gDesc = $("tut-guide-desc");
    const vTitle = $("tut-voice-title");
    const vDesc = $("tut-voice-desc");
    if (gTitle) gTitle.textContent = `${guideKey} 三层防剧透`;
    if (gDesc) gDesc.innerHTML = html`卡关时连按 <code>${guideKey}</code>：第 1 次仅指方向，第 2 次给思路，第 3 次才给详细步骤，本地 0ms 响应不跳屏。`;
    if (vTitle) vTitle.textContent = `${voiceKey} 边玩边问，游戏自动压音`;
    if (vDesc) vDesc.innerHTML = html`按住 <code>${voiceKey}</code> 直接开口问（结合当前上下文实时回答），说完自动压低游戏音量语音回答，<code>${fadeKey}</code> 淡出并取消当前播报。`;
  }

  function renderHotkeysAndFeedback() {
    if (!state.data) return;
    renderHotkeys();

    const list = $("fb-recent");
    const items = state.data.feedback || [];
    if (!items.length) {
      list.innerHTML = html`<span class="muted-note">暂无本地反馈记录，提交后将显示在这里。</span>`;
      return;
    }
    list.innerHTML = items
      .slice(0, 4)
      .map(
        (it) => html`
        <div class="fb-item">
          <div class="fb-item-meta">${it.category || "玩家纠偏"} · ${it.game_id || "通用"} · ${(it.timestamp || "").slice(0, 16).replace("T", " ")}</div>
          <div>${it.content || it.player_correction || it.correction || ""}</div>
        </div>`
      )
      .join("");
  }

  /* ==================== 3-STEP ONBOARDING MODAL ==================== */
  function openOnboarding(step = 0) {
    state.obStep = step;
    $("onboarding-modal").hidden = false;
    renderOnboarding();
  }

  async function closeOnboarding(markDone = true) {
    if (markDone && state.data) {
      try {
        const result = await api("/api/v1/desktop/companion", {
          onboarding_completed: true,
          partner_name: state.data.companion.partner_name.trim() || "小引",
          persona_id: state.data.companion.persona_id,
        });
        state.data.companion = result.companion;
      } catch (err) {
        showToast("引导配置保存失败：" + err.message);
        return false;
      }
      renderHome();
      renderPersona();
    }
    $("onboarding-modal").hidden = true;
    return true;
  }

  function renderOnboarding() {
    const s = state.obStep;
    document.querySelectorAll("#ob-steps .ob-dot").forEach((d, idx) => {
      d.classList.toggle("active", idx <= s);
    });
    $("ob-prev").hidden = s === 0;
    $("ob-next").textContent = s === 2 ? "开始我的旅程" : "下一步";
    const body = $("ob-body");
    const comp = state.data.companion;

    if (s === 0) {
      body.innerHTML = html`
        <div class="ob-hero">
          <img src="/app/assets/mascot.png" alt="引路人" />
          <div>
            <h2>你好呀，我是你的游戏引路人</h2>
            <p>先挑一个你喜欢的陪伴性格，之后随时都能在「定制引路人」里修改。</p>
          </div>
        </div>
        <div class="persona-grid" style="grid-template-columns:repeat(2,1fr);" id="ob-persona-grid"></div>
        <div class="api-actions">
          <input type="text" id="ob-nick" value="${comp.partner_name}" maxlength="24" style="max-width:190px;border:1px solid var(--border-strong);border-radius:10px;padding:7px 11px;background:var(--surface);" placeholder="伙伴昵称" />
          <button class="btn" id="ob-hear">听听 TA 打招呼</button>
        </div>
      `;
      const g = $("ob-persona-grid");
      state.data.personas.forEach((p) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "persona-card" + (p.id === comp.persona_id ? " selected" : "");
        btn.innerHTML = html`
          <div class="persona-card-top">
            <span class="persona-card-name">${p.name}</span>
            <span class="meta-chip">${p.tag}</span>
          </div>
          <div class="persona-card-quote">“${p.greeting}”</div>
        `;
        btn.addEventListener("click", () => {
          comp.persona_id = p.id;
          comp.partner_name = p.default_nick;
          renderOnboarding();
        });
        g.appendChild(btn);
      });
      $("ob-nick").addEventListener("input", (e) => {
        comp.partner_name = e.target.value.trim() || "小引";
      });
      $("ob-hear").addEventListener("click", (e) => {
        const p = currentPersona();
        speakText(`你好，我是${comp.partner_name}。${p ? p.greeting : ""}`, null, e.currentTarget);
      });
    } else if (s === 1) {
      const llm = state.data.llm;
      body.innerHTML = html`
        <div class="ob-hero">
          <div>
            <h2>连接 AI 大脑（可选，不配也能本地用）</h2>
            <p>配置 OpenAI 兼容 API 可开启智能语音问答；现在也可以直接跳过，先体验 0ms 本地防剧透攻略。</p>
          </div>
        </div>
        <div class="two-col-inputs">
          <div class="field">
            <label>Base URL</label>
            <input type="text" id="ob-url" value="${llm.base_url || "https://api.deepseek.com"}" />
          </div>
          <div class="field">
            <label>Model</label>
            <input type="text" id="ob-model" value="${llm.model || "deepseek-chat"}" />
          </div>
        </div>
        <div class="field">
          <label>API Key（本机保存于 .env）</label>
          <input type="password" id="ob-key" placeholder="${llm.has_api_key ? "已检测到已保存密钥，可直接下一步" : "可先留空跳过，稍后在设置中心填"}" />
        </div>
        <div class="api-actions">
          <button class="btn" id="ob-save-api">保存并测试连接</button>
          <span class="test-result" id="ob-api-res">${llm.is_configured ? "当前已配置" : ""}</span>
        </div>
      `;
      $("ob-url").addEventListener("input", () => {
        $("ob-key").value = "";
        $("ob-key").placeholder = "请重新填写对应密钥";
      });
      $("ob-save-api").addEventListener("click", async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        const resEl = $("ob-api-res");
        resEl.textContent = "测试中…";
        resEl.className = "test-result";
        const config = {
          base_url: $("ob-url").value.trim(),
          model: $("ob-model").value.trim(),
          api_key: $("ob-key").value.trim() || "__KEEP__",
        };
        try {
          const t = await api("/api/v1/desktop/llm/test", config);
          if (!button.isConnected || config.base_url !== $("ob-url").value.trim() ||
              config.model !== $("ob-model").value.trim() ||
              config.api_key !== ($("ob-key").value.trim() || "__KEEP__")) return;
          if (t.ok) {
            const saved = await api("/api/v1/desktop/llm", config);
            Object.assign(state.data.llm, saved.llm);
            renderSettings();
            if (button.isConnected) $("ob-key").value = "";
            resEl.textContent = `连接成功 · ${t.latency_ms} ms`;
            resEl.className = "test-result ok";
          } else {
            resEl.textContent = `${t.message}`;
            resEl.className = "test-result err";
          }
        } catch (err) {
          resEl.textContent = err.message;
          resEl.className = "test-result err";
        } finally { button.disabled = false; }
      });
    } else {
      const b = state.data.hud.bindings || {};
      body.innerHTML = html`
        <div class="ob-hero">
          <div>
            <h2>30 秒记住 4 个最顺手的热键</h2>
            <p>顶栏「常伴悬浮窗」默认开启，进游戏时鼠标完全穿透，绝不打断你的操作。</p>
          </div>
        </div>
        <div class="ob-key-grid">
          <div class="ob-key-card"><kbd>${b.progressive_guide || "Alt+G"}</kbd><strong>三层防剧透指引</strong><span class="muted-note">连按 3 次从方向逐步展开到详步</span></div>
          <div class="ob-key-card"><kbd>${b.toggle_collectibles || "Alt+H"}</kbd><strong>3D 实时收集罗盘</strong><span class="muted-note">随视角实时旋转方向与距离</span></div>
          <div class="ob-key-card"><kbd>${b.voice_assistant || "F1"}</kbd><strong>按住语音提问</strong><span class="muted-note">结合手上武器与位置语音秒回</span></div>
          <div class="ob-key-card"><kbd>${b.fade_hint || "F2"}</kbd><strong>渐隐并取消播报</strong><span class="muted-note">收起提示并取消当前语音播报</span></div>
        </div>
      `;
    }
  }

  /* ==================== INFO MODAL ==================== */
  function openInfoModal(title, html) {
    $("info-modal-title").textContent = title;
    $("info-modal-body").innerHTML = html;
    $("info-modal").hidden = false;
  }

  /* ==================== REALTIME WEBSOCKET + POLLING ==================== */
  function connectWs() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/stream`);
    state.ws = ws;
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "desktop_hud_state" && state.data) {
          state.data.hud = { ...state.data.hud, ...msg.payload };
          if (msg.payload.active_game_id) state.activeGameId = msg.payload.active_game_id;
          renderChrome();
          if (state.page === "home") renderHome();
          if (state.page === "settings") renderMonitor();
        }
      } catch (_) {}
    };
    ws.onclose = () => setTimeout(connectWs, 2000);
  }

  async function pollStatus() {
    if (!state.data || state.polling) return;
    state.polling = true;
    let st;
    try {
      st = await api("/api/v1/desktop/status");
    } catch (_) {
      state.pollOffline = true;
      state.data.health.status = "offline";
      state.data.hud.hud_connected = false;
      state.data.hud.voice_stage = null;
      state.data.hud.hotkey_status = {};
      try {
        renderChrome();
        if (state.page === "home") renderHome();
        if (state.page === "settings") renderMonitor();
      } catch (renderErr) {
        console.error("desktop render error (offline):", renderErr);
      } finally {
        state.polling = false;
      }
      return;
    }
    try {
      state.pollOffline = false;
      if (st.games?.length) {
        state.data.games = st.games;
      }
      state.data.health = st.health;
      state.data.hud = { ...state.data.hud, ...st.hud };
      if (st.hud && st.hud.active_game_id) state.activeGameId = st.hud.active_game_id;
      renderChrome();
      if (state.page === "home") renderHome();
      if (state.page === "settings") renderMonitor();
    } catch (renderErr) {
      console.error("desktop render error:", renderErr);
    } finally {
      state.polling = false;
    }
  }

  /* ==================== EVENT BINDINGS ==================== */
  function bindEvents() {
    document.addEventListener("error", e => {
      if (e.target instanceof HTMLImageElement) e.target.hidden = true;
    }, true);
    $("api-base-url").addEventListener("input", () => {
      $("api-key").value = "";
      $("api-test-result").textContent = "";
      $("api-key").placeholder = "地址已修改，请重新填写对应密钥";
    });
    // Sidebar nav
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => goPage(btn.dataset.page));
    });

    // Theme toggle
    $("btn-theme-toggle").addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      applyTheme(next);
    });

    // Topbar toggles
    async function command(action, data = {}) {
      try {
        await api("/api/v1/desktop/command", { action, ...data });
      } catch (err) {
        renderChrome();
        showToast("操作失败：" + err.message);
      }
    }
    for (const [id, action] of [["toggle-always-on","set_always_on"], ["toggle-capture","set_capture"], ["toggle-voice","set_voice_enabled"]]) {
      $(id).addEventListener("change", e => command(action, { value: e.target.checked }));
    }
    $("btn-home-guide").addEventListener("click", () => command("trigger_hotkey", {key:"progressive_guide"}));
    $("btn-home-compass").addEventListener("click", () => command("trigger_hotkey", {key:"toggle_collectibles"}));
    $("btn-goto-wiki").addEventListener("click", () => {
      state.wikiGameId = state.activeGameId;
      goPage("wiki");
    });
    $("btn-goto-persona").addEventListener("click", () => goPage("persona"));

    const diaryDetails = $("diary-collection-details");
    if (diaryDetails) {
      diaryDetails.addEventListener("toggle", () => {
        state.diaryDetailsOpen = diaryDetails.open;
      });
    }
    const btnReplaceDraft = $("btn-wiki-replace-draft");
    if (btnReplaceDraft) {
      btnReplaceDraft.addEventListener("click", () => {
        if (state.wikiPendingDraft) {
          $("wiki-input").value = state.wikiPendingDraft.question;
        }
        state.wikiPendingDraft = null;
        $("wiki-draft-banner").hidden = true;
        $("wiki-input").focus();
      });
    }
    const btnKeepDraft = $("btn-wiki-keep-draft");
    if (btnKeepDraft) {
      btnKeepDraft.addEventListener("click", () => {
        state.wikiPendingDraft = null;
        $("wiki-draft-banner").hidden = true;
        $("wiki-input").focus();
      });
    }

    // Wiki
    $("toggle-wiki-spoiler").addEventListener("change", (e) => {
      state.wikiSpoilerFree = e.target.checked;
      renderWiki();
      showToast(state.wikiSpoilerFree ? "已开启防剧透保护（按可用阶段）" : "已关闭防剧透，可自由查询全百科");
    });
    $("wiki-form").addEventListener("submit", (e) => {
      e.preventDefault();
      askWikiQuestion($("wiki-input").value);
    });
    const rotateBtn = $("btn-wiki-rotate");
    if (rotateBtn) {
      rotateBtn.addEventListener("click", rotateWikiChips);
    }
    document.querySelectorAll("#hpv-tier-seg .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const g = currentGame();
        if (!g) return;
        state.previewTier[g.game_id] = btn.dataset.tier || "direction";
        renderHudPreview(g);
      });
    });

    // Persona
    $("input-partner-name").addEventListener("input", (e) => {
      state.data.companion.partner_name = e.target.value.trim() || "小引";
      $("pv-partner-name").textContent = state.data.companion.partner_name;
    });
    document.querySelectorAll("#spoiler-mode-seg .seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.data.companion.spoiler_mode = b.dataset.mode;
        renderPersona();
      });
    });
    document.querySelectorAll("#voice-id-seg .seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.data.voice_settings.voice_id = b.dataset.voice;
        renderPersona();
      });
    });
    $("input-custom-prompt").addEventListener("input", e => {
      state.data.companion.custom_persona_prompt = e.target.value;
    });
    $("chk-auto-screen").addEventListener("change", e => {
      state.data.voice_settings.auto_screen = e.target.checked;
    });
    $("chk-reminders").addEventListener("change", e => {
      state.data.voice_settings.reminders = e.target.checked;
    });
    $("range-duck").addEventListener("input", (e) => {
      state.data.voice_settings.duck_percent = Number(e.target.value);
      $("lbl-duck-val").textContent = `${e.target.value}%`;
    });
    $("btn-audition-voice").addEventListener("click", () => {
      const p = currentPersona();
      const nick = ($("input-partner-name").value || state.data.companion.partner_name || "小引").trim();
      speakText(`嗨，我是${nick}。${p ? p.greeting : ""}`, state.data.voice_settings.voice_id, $("btn-audition-voice"));
    });
    $("btn-save-persona").addEventListener("click", savePersonaAndVoice);

    // Workshop
    document.querySelectorAll("#workshop-tab-seg .seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.workshopTab = b.dataset.wtab;
        document.querySelectorAll("#workshop-tab-seg .seg-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        renderWorkshop();
      });
    });
    document.querySelectorAll("#workshop-cat-pills .chip-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.workshopCat = b.dataset.cat;
        document.querySelectorAll("#workshop-cat-pills .chip-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        renderWorkshop();
      });
    });
    $("workshop-search").addEventListener("input", (e) => {
      state.workshopQuery = e.target.value;
      renderWorkshop();
    });
    $("btn-import-plugin").addEventListener("click", () =>
      openInfoModal(
        "导入本地游戏助手插件包（.zip）",
        `<p>「引路人」采用零硬编码插件目录规范，任何符合协议的压缩包解压至 <code>games/&lt;game_id&gt;/</code> 即可被软件自动发现：</p>
         <p><code>manifest.json</code>（游戏元数据、坐标系与进程名）<br/><code>ui_theme.json</code>（悬浮窗配色与排版 Token）<br/><code>knowledge/</code>（防剧透剧情图、攻略卡与 3D 点位）</p>
         <p class="muted-note">提示：当前版本已内置 4 款实机适配游戏，社区自动分发与签名校验计划在后续版本开放。</p>`
      )
    );
    $("btn-submit-plugin").addEventListener("click", () =>
      openInfoModal(
        "投稿你的 AI 游戏助手到创意工坊",
        `<p>欢迎把你为喜爱的单机游戏制作的只读插件与防剧透攻略包分享给更多玩家！</p>
         <p><strong>投稿只需准备 3 份标准文件：</strong><br/>1. <code>games/&lt;game_id&gt;/manifest.json</code> 与 <code>ui_theme.json</code><br/>2. 通过防剧透审查的 <code>knowledge/*.json</code><br/>3. 至少 2 份通过 Schema 校验的脱敏样例帧</p>
         <p class="muted-note">在 GitHub 仓库提交 Pull Request 或 Issue 即可进入社区精选目录。</p>`
      )
    );

    // Settings sub-tabs
    document.querySelectorAll("#settings-sub-seg .seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        const stab = b.dataset.stab;
        document.querySelectorAll("#settings-sub-seg .seg-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        document.querySelectorAll(".settings-panel").forEach((p) => {
          p.classList.toggle("active", p.dataset.stab === stab);
        });
        if (stab === "monitor") renderMonitor();
      });
    });

    $("btn-toggle-key").addEventListener("click", () => {
      const inp = $("api-key");
      inp.type = inp.type === "password" ? "text" : "password";
    });

    $("btn-test-api").addEventListener("click", async () => {
      const resEl = $("api-test-result");
      resEl.textContent = "正在连通测试…";
      resEl.className = "test-result";
      try {
        const t = await api("/api/v1/desktop/llm/test", {
          base_url: $("api-base-url").value.trim(),
          model: $("api-model").value.trim(),
          api_key: $("api-key").value.trim() || "__KEEP__",
          reasoning_effort: $("api-effort").value,
        });
        resEl.textContent = t.ok ? `✓ ${t.message} · ${t.latency_ms} ms` : `✕ ${t.message}`;
        resEl.className = "test-result " + (t.ok ? "ok" : "err");
      } catch (err) {
        resEl.textContent = `✕ ${err.message}`;
        resEl.className = "test-result err";
      }
    });

    $("btn-save-api").addEventListener("click", async () => {
      try {
        const res = await api("/api/v1/desktop/llm", {
          base_url: $("api-base-url").value.trim(),
          model: $("api-model").value.trim(),
          api_key: $("api-key").value.trim() || "__KEEP__",
          reasoning_effort: $("api-effort").value,
        });
        state.data.llm = { ...state.data.llm, ...res.llm };
        renderSettings();
        showToast("模型配置已保存至本机 .env 并热生效");
      } catch (err) {
        showToast("保存失败：" + err.message);
      }
    });

    $("btn-run-selfcheck").addEventListener("click", async () => {
      const btn = $("btn-run-selfcheck");
      const box = $("selfcheck-list");
      btn.disabled = true;
      box.innerHTML = html`<p class="muted-note">正在执行全链路环境检测…</p>`;
      try {
        const res = await api("/api/v1/desktop/self-check", {});
        box.innerHTML = res.checks
          .map(
            (c) => html`
            <div class="check-item">
              <span><strong>${c.name}</strong></span>
              <span class="meta-chip ${c.ok ? "green" : ""}">${c.ok ? "✓ " : "△ "}${c.detail}</span>
            </div>`
          )
          .join("");
      } catch (err) {
        box.innerHTML = html`<p class="muted-note">自检失败：${err.message}</p>`;
      } finally {
        btn.disabled = false;
      }
    });

    $("btn-replay-onboarding").addEventListener("click", () => openOnboarding(0));

    $("btn-edit-hotkeys").addEventListener("click", () =>
      api("/api/v1/desktop/command", { action: "open_hotkey_settings" })
        .then(() => showToast("已唤起快捷键设置弹窗"))
        .catch((err) => showToast("打开快捷键设置失败：" + (err.message || "HUD 未连接")))
    );

    $("btn-open-github").addEventListener("click", () =>
      api("/api/v1/desktop/command", {
        action: "open_external",
        url: state.data.github_issues_url,
      }).catch(() => window.open(state.data.github_issues_url, "_blank"))
    );

    document.querySelectorAll("#fb-cat-pills .chip-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.feedbackCat = b.dataset.fb;
        document.querySelectorAll("#fb-cat-pills .chip-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
      });
    });

    $("btn-submit-fb").addEventListener("click", async () => {
      const txt = $("fb-text").value.trim();
      if (!txt) {
        showToast("请先输入反馈内容");
        return;
      }
      try {
        const res = await api("/api/v1/desktop/feedback", {
          category: state.feedbackCat,
          game_id: state.activeGameId,
          content: txt,
        });
        state.data.feedback = res.feedback || [];
        $("fb-text").value = "";
        renderHotkeysAndFeedback();
        showToast("感谢反馈！已记录到本机 feedback.jsonl");
      } catch (err) {
        showToast("提交失败：" + err.message);
      }
    });

    // Onboarding modal buttons
    $("ob-skip").addEventListener("click", () => closeOnboarding(true));
    $("ob-prev").addEventListener("click", () => {
      if (state.obStep > 0) {
        state.obStep -= 1;
        renderOnboarding();
      }
    });
    $("ob-next").addEventListener("click", async () => {
      if (state.obStep < 2) {
        state.obStep += 1;
        renderOnboarding();
      } else {
        if (!await closeOnboarding(true)) return;
        showToast("欢迎出发！点击任意游戏卡片即可切换主题");
      }
    });

    // Info modal close
    const closeInfo = () => ($("info-modal").hidden = true);
    $("info-modal-close").addEventListener("click", closeInfo);
    $("info-modal-ok").addEventListener("click", closeInfo);
    $("info-modal").addEventListener("click", (e) => {
      if (e.target === $("info-modal")) closeInfo();
    });
  }

  /* ==================== INIT ==================== */
  async function boot() {
    applyTheme(localStorage.getItem("yinluren-theme") || "light");
    bindEvents();
    try {
      state.data = await api("/api/v1/desktop/bootstrap");
      state.activeGameId =
        (state.data.hud && state.data.hud.active_game_id) ||
        (state.data.games[0] && state.data.games[0].game_id);
      state.wikiGameId = state.activeGameId;

      renderChrome();
      renderHome();
      renderPersona();
      renderWorkshop();
      renderSettings();
      connectWs();
      setInterval(pollStatus, 2500);

      const forceOb = new URLSearchParams(location.search).get("onboarding") === "1";
      if (forceOb || !state.data.companion.onboarding_completed) {
        openOnboarding(0);
      }
    } catch (err) {
      showToast("连接本地服务失败：" + err.message);
    }
  }

  boot();
})();
