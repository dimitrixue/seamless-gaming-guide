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
    listening: "正在听你说…",
    answering: "正在回答…",
    loading: "识别模型加载中",
    asr_unavailable: "离线识别未就绪",
    off: "语音已关闭",
  };

  const HOTKEY_LABELS = [
    ["progressive_guide", "逐层展开防剧透提示（L1→L2→L3）"],
    ["toggle_collectibles", "开关 3D 收集罗盘"],
    ["voice_assistant", "按住开口说话（全双工语音副驾）"],
    ["fade_hint", "丝滑淡出文字提示"],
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
    wikiStages: {},
    wikiScope: {},
    wikiQueues: {},
    wikiAskedRaw: {},
    wikiPending: {},
    wikiFreshChip: {},
    workshopTab: "community",
    workshopCat: "all",
    workshopQuery: "",
    installingIds: new Set(),
    feedbackCat: "功能建议",
    obStep: 0,
    ws: null,
    toastTimer: null,
  };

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

    $("sidebar-status-text").textContent = anyLive ? "实机陪伴中" : "随时待命";
    $("sidebar-game-name").textContent = game ? game.title : "等待游戏";
    $("sidebar-hz").textContent = `${(game ? game.hz : 0).toFixed(1)} Hz`;
    $("sidebar-shortcuts").textContent = hud.voice_enabled
      ? `${b.progressive_guide || "Alt+G"} 指引 · ${b.voice_assistant || "F1"} 说话`
      : `${b.progressive_guide || "Alt+G"} 指引 · 语音已关`;

    const hudPill = $("topbar-hud-pill");
    hudPill.textContent = hud.hud_connected ? "悬浮 HUD 已同步" : "桌面预览模式";
    hudPill.classList.toggle("online", !!hud.hud_connected);

    $("btn-tour").textContent = hud.tour_active ? "停止巡演" : "四游戏换肤巡演";
    for (const id of ["btn-tour", "btn-home-guide", "btn-home-compass", "toggle-always-on", "toggle-voice", "toggle-capture"]) {
      $(id).disabled = !hud.hud_connected;
    }
    $("toggle-always-on").checked = !!hud.always_on;
    $("toggle-capture").checked = !!hud.include_in_capture;
    $("toggle-voice").checked = !!hud.voice_enabled;
    $("label-voice-switch").textContent = `${b.voice_assistant || "F1"} 语音陪玩`;
    $("topbar-voice-state").textContent = hud.hud_connected ? (VOICE_LABELS[hud.voice_state] || "语音就绪") : "等待连接";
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

    if (game) {
      $("home-game-title").textContent = game.title;
      $("home-game-desc").textContent = game.description || game.engine;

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

      // Diary Card
      const p = game.progress || {};
      $("diary-stage").textContent = p.chapter != null ? `第 ${p.chapter} 阶段` : "自由探索";
      $("diary-zone").textContent = p.zone_name || "待机预览";
      $("diary-chapter-pct").textContent = p.chapter_pct ? `${p.chapter_pct}% 进度` : "已就绪";
      $("diary-chapter-bar").style.width = `${Math.max(8, p.chapter_pct || 12)}%`;
      $("diary-cards").textContent = String(game.cards_count || 0);
      $("diary-pois").textContent = String(game.pois_count || 0);
      $("diary-collected").textContent =
        p.collected != null && p.eligible ? `${p.collected}/${p.eligible}` : "待同步";
      $("diary-advice").textContent = game.daily_advice || "进入游戏后会自动同步你的实时目标与建议。";
    }

    // 4-Game Cards
    const grid = $("games-grid");
    grid.innerHTML = "";
    state.data.games.forEach((g) => {
      const isSelected = game && g.game_id === game.game_id;
      const pillText = g.connected
        ? `实机 ${g.hz.toFixed(0)}Hz`
        : g.running
        ? "运行中"
        : isSelected
        ? "陪伴中"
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

  /* ==================== RENDER: PAGE 2 WIKI ==================== */
  function stageFor(game) {
    const stages = game.chapters?.length ? game.chapters : [1];
    const current = game.progress?.chapter ?? stages[0];
    const choices = stages.filter(n => !game.has_frame || n <= current);
    if (!choices.length) choices.push(current);
    const selected = state.wikiStages[game.game_id];
    const chapter = choices.includes(selected) ? selected : (choices.filter(n => n <= current).pop() ?? choices[0]);
    return {choices, chapter};
  }

  function syncWikiStage(game) {
    if (!game) return;
    const gid = game.game_id;
    const {chapter, choices} = stageFor(game);
    const scope = JSON.stringify([state.wikiSpoilerFree, chapter, choices, game.has_frame]);
    if (state.wikiScope[gid] === scope) return;
    state.wikiScope[gid] = scope;
    for (const map of [state.wikiHistory, state.wikiQueues, state.wikiAskedRaw, state.wikiPending, state.wikiFreshChip]) {
      delete map[gid];
    }
    renderWiki();
    return true;
  }

  function renderWiki() {
    if (!state.data) return;
    if (!state.wikiGameId) state.wikiGameId = state.activeGameId || state.data.games[0].game_id;
    const game = currentGame(state.wikiGameId);

    if (syncWikiStage(game)) return;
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

    // Sync spoiler toggle label with detected save progress
    const {chapter, choices} = stageFor(game);
    const select = $("wiki-stage");
    select.replaceChildren(new Option("自动 · 第 " + (game.progress?.chapter ?? choices[0]) + " 阶段", ""));
    choices.forEach(n => select.add(new Option("第 " + n + " 阶段", String(n))));
    select.value = choices.includes(state.wikiStages[game.game_id]) ? String(chapter) : "";
    select.disabled = !state.wikiSpoilerFree;
    $("toggle-wiki-spoiler").checked = !!state.wikiSpoilerFree;
    $("wiki-spoiler-label").textContent = state.wikiSpoilerFree ? "防剧透" : "防剧透已关闭";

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
        ? `已按${game.has_frame ? "最近进度" : "样例资料"}限制到第 ${chapter} 阶段。`
        : `当前已关闭防剧透，可直接查阅全流程与任意后期内容。`;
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
  }

  async function askWikiQuestion(questionText, opts = {}) {
    const q = String(questionText || "").trim();
    if (!q || !state.data) return;
    const gid = state.wikiGameId || state.activeGameId;
    if (state.wikiPending[gid]) return;
    const game = currentGame(gid);
    const saveChapter = stageFor(game).chapter;
    const level = $("wiki-level").value;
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
        hint_level: level,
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
    const point = t.position ? ["x", "y", "z"].map(k => Number(t.position[k]).toFixed(1)).join(", ") : "未上报";
    const caps = Object.entries(active?.capabilities || {}).filter(([, on]) => on === true).map(([key]) => key);
    $("mon-summary").textContent = `${active?.connected ? "实时" : active?.has_frame ? "最近一帧" : "样例"} · ${active?.progress?.zone_name ?? "未知区域"} · 坐标 ${point} · 生命值 ${t.hp ?? "未上报"} · 装备 ${t.weapon || "未上报"}` +
      (caps.length ? " · 支持 " + caps.join("、") : "");
    const vm = hud.last_voice_metrics || {};
    if (vm.total_ms || vm.llm_first_ms || vm.asr_ms) {
      $("mon-voice-ms").textContent = `${vm.total_ms || vm.llm_first_ms || vm.asr_ms} ms`;
      $("mon-voice-sub").textContent = `ASR ${vm.asr_ms ?? "-"} / LLM ${vm.llm_first_ms ?? "-"} / TTS ${vm.tts_first_ms ?? "-"} ms`;
    } else {
      $("mon-voice-ms").textContent = "待触发";
      $("mon-voice-sub").textContent = "按下 F1 提问后自动统计";
    }
  }

  function renderHotkeysAndFeedback() {
    if (!state.data) return;
    const b = state.data.hud.bindings || {};
    const table = $("hotkey-table");
    table.innerHTML = "";
    HOTKEY_LABELS.forEach(([key, desc]) => {
      const row = document.createElement("div");
      row.className = "hk-row";
      row.innerHTML = html`<span>${desc}</span><kbd>${b[key] || "-"}</kbd>`;
      table.appendChild(row);
    });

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
          <div class="ob-key-card"><kbd>${b.fade_hint || "F2"}</kbd><strong>丝滑收起文字</strong><span class="muted-note">收起提示回复待命，不挡画面</span></div>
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
    try {
      const st = await api("/api/v1/desktop/status");

      if (st.games?.length) {
        state.data.games = st.games;
        if (state.page === "wiki") syncWikiStage(currentGame(state.wikiGameId));
      }
      state.data.health = st.health;
      state.data.hud = { ...state.data.hud, ...st.hud };
      if (st.hud && st.hud.active_game_id) state.activeGameId = st.hud.active_game_id;
      renderChrome();
      if (state.page === "home") renderHome();
      if (state.page === "settings") renderMonitor();
    } catch (_) {
      state.data.health.status = "offline";
      state.data.hud.hud_connected = false;
      renderChrome();
      if (state.page === "settings") renderMonitor();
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
    $("btn-tour").addEventListener("click", () => command("toggle_tour", {value: !state.data.hud.tour_active}));
    $("btn-home-guide").addEventListener("click", () => command("trigger_hotkey", {key:"progressive_guide"}));
    $("btn-home-compass").addEventListener("click", () => command("trigger_hotkey", {key:"toggle_collectibles"}));
    $("btn-goto-wiki").addEventListener("click", () => {
      state.wikiGameId = state.activeGameId;
      goPage("wiki");
    });
    $("btn-goto-persona").addEventListener("click", () => goPage("persona"));

    // Wiki
    $("wiki-stage").addEventListener("change", e => {
      state.wikiStages[state.wikiGameId] = Number(e.target.value) || null;
      renderWiki();
    });
    $("toggle-wiki-spoiler").addEventListener("change", (e) => {
      state.wikiSpoilerFree = e.target.checked;
      state.wikiScope = {};
      state.wikiQueues = {};
      renderWiki();
      showToast(state.wikiSpoilerFree ? "已开启防剧透保护（按当前存档进度）" : "已关闭防剧透，可自由查询全百科");
    });
    $("wiki-form").addEventListener("submit", (e) => {
      e.preventDefault();
      askWikiQuestion($("wiki-input").value);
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
      const box = $("selfcheck-list");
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
      }
    });

    $("btn-replay-onboarding").addEventListener("click", () => openOnboarding(0));

    $("btn-edit-hotkeys").addEventListener("click", () =>
      api("/api/v1/desktop/command", { action: "open_hotkey_settings" })
        .then(() => showToast("已唤起快捷键设置弹窗"))
        .catch(() => {})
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
