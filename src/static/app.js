(() => {
  const LS_SELECTED_KEY = "apply_selected_platforms";
  const LS_RESUME_KEY = "naukri_resume_parsed";
  const platformKey = (id, name) => `apply_${id}_${name}`;

  // Keys from the two-platform version, read once so existing preferences carry over.
  const LEGACY_MODE_KEY = "apply_run_mode";
  const LEGACY_KEYS = {
    apply_naukri_url: "naukri_apply_url",
    apply_naukri_recent: "naukri_recent_urls",
    apply_naukri_pacing: "naukri_pacing",
    apply_wellfound_pacing: "wellfound_pacing",
  };

  const MAX_RESUME_BYTES = 10 * 1024 * 1024; // Keep in sync with MAX_RESUME_BYTES in server.py

  const PRESETS = {
    instant: { label: "Instant (0s)", min: 0, max: 0 },
    fast: { label: "Fast (2–5s)", min: 2, max: 5 },
    safe: { label: "Safe (4–8s)", min: 4, max: 8 },
    custom: { label: "Custom" },
  };

  const SUGGESTED_QUESTIONS = [
    "Current salary (CTC)",
    "Expected salary (CTC)",
    "Notice period",
    "Current city",
    "Preferred work locations",
    "Willing to relocate",
    "Work authorization / need visa sponsorship",
    "LinkedIn profile URL",
    "GitHub or portfolio URL",
  ];

  const el = (id) => document.getElementById(id);

  const state = {
    platforms: [], // from /api/state, in run order
    views: {}, // platform id -> elements of its section
    presets: {},
    platformFilter: "ALL",
    statusFilter: "ALL",
    searchQuery: "",
    resume: null,
    serverData: null,
    maxWaitObserved: 0,
    logsOpen: false,
    savingHeadless: false,
    answersLoaded: false,
    pendingStart: null, // { payload, queue: [platform ids still to sign in] }
  };

  function showToast(msg, type = "info") {
    const banner = el("toastBanner");
    banner.textContent = msg;
    banner.className = `toast ${type === "error" ? "error" : type === "success" ? "success" : ""}`;
    banner.classList.remove("hidden");
    window.clearTimeout(showToast._timer);
    showToast._timer = window.setTimeout(() => {
      banner.classList.add("hidden");
    }, 5500);
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text == null ? "" : String(text);
    return div.innerHTML;
  }

  async function api(path, options = {}) {
    const resp = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const err = new Error(data.error || data.message || `Request failed (${resp.status})`);
      err.data = data;
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function readStored(key, fallback) {
    try {
      const raw = window.localStorage.getItem(key) ?? window.localStorage.getItem(LEGACY_KEYS[key] || "");
      return raw == null ? fallback : raw;
    } catch (_) {
      return fallback;
    }
  }

  function readStoredJson(key, fallback) {
    try {
      return JSON.parse(readStored(key, "null")) ?? fallback;
    } catch (_) {
      return fallback;
    }
  }

  function writeStored(key, value) {
    try {
      window.localStorage.setItem(key, typeof value === "string" ? value : JSON.stringify(value));
    } catch (_) {}
  }

  const platformById = (id) => state.platforms.find((p) => p.id === id);
  const nonNegative = (input) => Math.max(0, Number(input.value) || 0);

  // --- Platform sections, built from the server's platform registry ---
  function buildPlatforms(platforms) {
    state.platforms = platforms;
    el("platformSubtitle").textContent = platforms.map((p) => p.label).join(" · ");

    const list = el("platformList");
    list.innerHTML = "";
    for (const platform of platforms) list.appendChild(buildPlatformSection(platform));

    const pills = el("platformFilterPills");
    pills.innerHTML = "";
    for (const { id, label } of [{ id: "ALL", label: "All Sites" }, ...platforms]) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `pill${id === state.platformFilter ? " active" : ""}`;
      btn.dataset.platform = id;
      btn.textContent = label;
      pills.appendChild(btn);
    }

    const stored = readStoredJson(LS_SELECTED_KEY, null) || legacySelection();
    for (const { id } of platforms) setSelected(id, stored.includes(id));
  }

  function legacySelection() {
    const mode = readStored(LEGACY_MODE_KEY, "naukri");
    return mode === "both" ? ["naukri", "wellfound"] : [mode];
  }

  function buildPlatformSection(platform) {
    const { id } = platform;
    const label = escapeHtml(platform.label);
    const root = document.createElement("section");
    root.className = "platform-panel";
    root.style.setProperty("--accent", platform.accent);
    root.innerHTML = `
      <div class="platform-head">
        <label class="platform-pick">
          <input type="checkbox" data-ref="selected" />
          <span class="platform-name">${label}</span>
        </label>
        <div class="platform-session">
          <span class="dot" data-ref="dot"></span>
          <span class="session-text" data-ref="sessionText">Checking…</span>
          <button type="button" class="btn btn-secondary btn-sm" data-ref="login">Sign in</button>
          <button type="button" class="btn btn-accent btn-sm hidden" data-ref="save">Save Session</button>
          <button type="button" class="btn btn-ghost btn-sm hidden" data-ref="cancel">Cancel</button>
        </div>
      </div>
      <div class="platform-body hidden" data-ref="body">
        ${
          platform.needs_search_url
            ? `<input type="text" inputmode="url" data-ref="url" aria-label="${label} job search URL"
                placeholder="${escapeHtml(platform.url_placeholder || `Paste your ${platform.label} search link`)}" />
               <div class="recent-urls hidden" data-ref="recentWrap">
                 <span class="muted">Recent:</span>
                 <div class="recent-chips" data-ref="recentList"></div>
               </div>`
            : ""
        }
        ${platform.note ? `<p class="safety-note">${escapeHtml(platform.note)}</p>` : ""}
        <div class="pacing-bar">
          <div class="pacing-group">
            <span class="label-sm">Pacing</span>
            <div class="seg-group" data-ref="presets" role="group" aria-label="${label} pacing">
              ${Object.entries(PRESETS)
                .map(([key, p]) => `<button type="button" class="seg-btn" data-preset="${key}">${p.label}</button>`)
                .join("")}
            </div>
          </div>
          <div class="custom-delays hidden" data-ref="customDelays">
            <label class="mini-field"><span>Min (s)</span>
              <input type="number" min="0" step="1" value="0" data-ref="min" /></label>
            <label class="mini-field"><span>Max (s)</span>
              <input type="number" min="0" step="1" value="0" data-ref="max" /></label>
          </div>
          <label class="mini-field" title="Maximum ${label} applications in 24h (0 = unlimited)"><span>Daily Cap</span>
            <input type="number" min="0" step="1" value="0" data-ref="dailyCap" /></label>
          <label class="mini-field" title="0 = unlimited"><span>${escapeHtml(platform.pages_label)}</span>
            <input type="number" min="0" step="1" value="0" data-ref="maxPages" /></label>
          <label class="toggle-field" title="Hidden browsers are blocked more often. Keep this on Visible if you can.">
            <span class="label-sm">Browser</span>
            <span class="toggle-control">
              <input type="checkbox" data-ref="headless" aria-label="Run ${label} browser hidden" />
              <span class="toggle-track" aria-hidden="true"><span class="toggle-thumb"></span></span>
              <span class="toggle-text" data-ref="headlessText">Visible</span>
            </span>
          </label>
        </div>
        <p class="safety-note" data-ref="pacingText"></p>
      </div>`;

    const view = {};
    root.querySelectorAll("[data-ref]").forEach((node) => (view[node.dataset.ref] = node));
    state.views[id] = view;

    if (view.url) {
      view.url.value = readStored(platformKey(id, "url"), "");
      view.url.addEventListener("input", () => writeStored(platformKey(id, "url"), view.url.value.trim()));
      renderRecentUrls(id);
    }
    loadPacing(id);
    bindPlatformSection(id);
    return root;
  }

  function setSelected(id, selected) {
    const view = state.views[id];
    view.selected.checked = selected;
    view.body.classList.toggle("hidden", !selected);
  }

  const selectedIds = () => state.platforms.map((p) => p.id).filter((id) => state.views[id].selected.checked);

  function pushRecentUrl(id, url) {
    const key = platformKey(id, "recent");
    const list = [url, ...readStoredJson(key, []).filter((u) => u !== url)].slice(0, 4);
    writeStored(key, list);
    renderRecentUrls(id);
  }

  function renderRecentUrls(id) {
    const view = state.views[id];
    const urls = readStoredJson(platformKey(id, "recent"), []);
    view.recentWrap.classList.toggle("hidden", !urls.length);
    view.recentList.innerHTML = "";
    for (const url of urls) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "recent-chip";
      btn.title = url;
      btn.textContent = url.replace(/^https?:\/\/[^/]+\//, "");
      btn.addEventListener("click", () => {
        view.url.value = url;
        writeStored(platformKey(id, "url"), url);
      });
      view.recentList.appendChild(btn);
    }
  }

  // --- Pacing ---
  function applyPreset(id, preset) {
    const view = state.views[id];
    const values = PRESETS[preset] || PRESETS.instant;
    state.presets[id] = preset;
    view.presets.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.preset === preset);
    });
    view.customDelays.classList.toggle("hidden", preset !== "custom");
    if (values.max != null) {
      view.min.value = values.min;
      view.max.value = values.max;
    }
    renderPacingText(id);
  }

  function renderPacingText(id) {
    const view = state.views[id];
    const min = nonNegative(view.min);
    const max = Math.max(min, nonNegative(view.max));
    view.pacingText.textContent =
      max > 0
        ? `Waits ${min}–${max}s between jobs, after each page has fully loaded.`
        : "No extra wait between jobs. Each page, button and form still loads fully first.";
  }

  function savePacing(id) {
    const view = state.views[id];
    writeStored(platformKey(id, "pacing"), {
      preset: state.presets[id],
      min: nonNegative(view.min),
      max: nonNegative(view.max),
      dailyCap: nonNegative(view.dailyCap),
      maxPages: nonNegative(view.maxPages),
    });
  }

  function loadPacing(id) {
    const view = state.views[id];
    const saved = readStoredJson(platformKey(id, "pacing"), {});
    const preset = PRESETS[saved.preset] ? saved.preset : "instant";
    if (preset === "custom") {
      view.min.value = saved.min ?? 0;
      view.max.value = saved.max ?? 0;
    }
    applyPreset(id, preset);
    view.dailyCap.value = saved.dailyCap ?? 0;
    view.maxPages.value = saved.maxPages ?? 0;
  }

  function buildPlatformConfig(id) {
    const view = state.views[id];
    const min = nonNegative(view.min);
    return {
      search_url: view.url ? view.url.value.trim() : "",
      min_delay_seconds: min,
      max_delay_seconds: Math.max(min, nonNegative(view.max)),
      max_applications_per_day: nonNegative(view.dailyCap),
      max_pages: nonNegative(view.maxPages),
      headless: view.headless.checked,
    };
  }

  // --- Sign-in before start ---
  function renderPendingBanner() {
    const pending = state.pendingStart;
    el("pendingLoginBanner").classList.toggle("hidden", !pending);
    if (!pending) return;
    const { label } = platformById(pending.queue[0]);
    const button = pending.queue.length > 1 ? "Save Session & Next" : "Save Session & Start";
    el("pendingLoginText").textContent =
      `Sign in to ${label} in the browser window that opened, then click "${button}" above.`;
  }

  async function startLoginForPlatform(id) {
    const res = await api(`/api/${id}/login/start`, { method: "POST", body: "{}" });
    showToast(res.message, "info");
    await refreshState();
  }

  function clearPendingStart() {
    state.pendingStart = null;
    renderPendingBanner();
  }

  async function beginPendingLogin() {
    renderPendingBanner();
    try {
      await startLoginForPlatform(state.pendingStart.queue[0]);
    } catch (err) {
      clearPendingStart();
      showToast(err.message, "error");
    }
  }

  async function startRun(payload) {
    try {
      const res = await api("/api/run/start", { method: "POST", body: JSON.stringify(payload) });
      clearPendingStart();
      showToast(res.message, "success");
      await refreshState();
    } catch (err) {
      const missing = (err.data && err.data.missing_platforms) || [];
      if (!missing.length) {
        clearPendingStart();
        showToast(err.message, "error");
        return;
      }
      state.pendingStart = { payload, queue: missing.slice() };
      await beginPendingLogin();
    }
  }

  function bindPlatformSection(id) {
    const view = state.views[id];
    const run = (fn) => async () => {
      try {
        await fn();
      } catch (err) {
        showToast(err.message, "error");
      }
    };
    const isPending = () => state.pendingStart && state.pendingStart.queue[0] === id;

    view.selected.addEventListener("change", () => {
      setSelected(id, view.selected.checked);
      writeStored(LS_SELECTED_KEY, selectedIds());
    });
    view.presets.addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      applyPreset(id, btn.dataset.preset);
      savePacing(id);
    });
    for (const input of [view.min, view.max, view.dailyCap, view.maxPages]) {
      input.addEventListener("change", () => {
        renderPacingText(id);
        savePacing(id);
      });
    }
    view.headless.addEventListener("change", () => persistHeadless(id, view.headless.checked));
    view.login.addEventListener("click", run(() => startLoginForPlatform(id)));
    view.save.addEventListener(
      "click",
      run(async () => {
        const res = await api(`/api/${id}/login/save`, { method: "POST", body: "{}" });
        showToast(res.message, "success");
        if (!isPending()) return refreshState();
        state.pendingStart.queue.shift();
        if (state.pendingStart.queue.length) return beginPendingLogin();
        return startRun(state.pendingStart.payload);
      })
    );
    view.cancel.addEventListener(
      "click",
      run(async () => {
        const res = await api(`/api/${id}/login/cancel`, { method: "POST", body: "{}" });
        if (isPending()) clearPendingStart();
        showToast(res.message, "info");
        await refreshState();
      })
    );
  }

  // --- Rendering ---
  function renderPlatform(platform) {
    const view = state.views[platform.id];
    const { session } = platform;
    const signingIn = ["launching", "awaiting_login", "saving"].includes(session.login_status);
    view.login.classList.toggle("hidden", signingIn);
    view.save.classList.toggle("hidden", !signingIn);
    view.cancel.classList.toggle("hidden", !signingIn);

    if (signingIn) {
      const pending = state.pendingStart;
      view.dot.className = "dot amber";
      view.sessionText.textContent = "Waiting for sign-in";
      view.sessionText.title = session.login_message || "";
      view.save.textContent =
        pending && pending.queue[0] === platform.id
          ? pending.queue.length > 1
            ? "Save Session & Next"
            : "Save Session & Start"
          : "Save Session";
    } else {
      view.dot.className = session.auth_exists ? "dot green" : "dot red";
      view.sessionText.textContent = session.auth_exists ? "Session saved" : "Signed out";
      view.sessionText.title = session.updated_at ? `Saved ${session.updated_at}` : "";
      view.login.textContent = session.auth_exists ? "Sign in again" : "Sign in";
    }
    if (!state.savingHeadless) renderHeadless(platform.id, platform.headless);
  }

  function renderHeadless(id, enabled) {
    const view = state.views[id];
    view.headless.checked = enabled;
    view.headlessText.textContent = enabled ? "Hidden" : "Visible";
  }

  async function persistHeadless(id, enabled) {
    state.savingHeadless = true;
    renderHeadless(id, enabled);
    try {
      await api("/api/settings", { method: "PUT", body: JSON.stringify({ headless: { [id]: enabled } }) });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      state.savingHeadless = false;
    }
  }

  function platformBadge(id) {
    const platform = platformById(id);
    const accent = platform ? platform.accent : "#a1a1aa";
    return `<span class="badge badge-platform" style="--accent: ${escapeHtml(accent)}">${escapeHtml(
      platform ? platform.label : id
    )}</span>`;
  }

  const OUTCOME_BADGES = {
    completed: ["badge-green", "Finished"],
    session_expired: ["badge-amber", "Session expired, skipped"],
    blocked: ["badge-red", "Blocked, skipped"],
    error: ["badge-red", "Error"],
    stopped: ["badge-muted", "Stopped"],
    not_run: ["badge-muted", "Not run"],
  };

  function renderRunResults(results) {
    const listEl = el("runResults");
    listEl.classList.toggle("hidden", !results.length);
    listEl.innerHTML = results
      .map((r) => {
        const [cls, text] = OUTCOME_BADGES[r.outcome] || ["badge-muted", r.outcome];
        return `<li>${platformBadge(r.platform)}<span class="badge ${cls}">${escapeHtml(text)}</span>
          <strong>${Number(r.stats.applied) || 0} applied</strong>
          <span class="muted">${escapeHtml(r.reason)}</span></li>`;
      })
      .join("");
  }

  // --- Saved answers ---
  function addAnswerRow(question = "", answer = "") {
    const row = document.createElement("div");
    row.className = "answer-row";
    row.innerHTML = `
      <input type="text" class="answer-q" placeholder="Question or topic" aria-label="Question" />
      <input type="text" class="answer-a" placeholder="Your answer" aria-label="Answer" />
      <button type="button" class="btn btn-ghost btn-sm" aria-label="Remove question">Remove</button>`;
    row.querySelector(".answer-q").value = question;
    row.querySelector(".answer-a").value = answer;
    row.querySelector("button").addEventListener("click", () => row.remove());
    el("answersList").appendChild(row);
    return row;
  }

  function renderSavedAnswers(saved) {
    el("answersList").innerHTML = "";
    const known = new Set(saved.map((item) => item.question.toLowerCase()));
    for (const item of saved) addAnswerRow(item.question, item.answer);
    for (const question of SUGGESTED_QUESTIONS) {
      if (!known.has(question.toLowerCase())) addAnswerRow(question);
    }
  }

  async function saveAnswers() {
    const answers = Array.from(el("answersList").querySelectorAll(".answer-row")).map((row) => ({
      question: row.querySelector(".answer-q").value,
      answer: row.querySelector(".answer-a").value,
    }));
    const res = await api("/api/answers", { method: "PUT", body: JSON.stringify({ answers }) });
    renderSavedAnswers(res.saved_answers);
    showToast(res.message, "success");
  }

  // --- Guessed answers waiting for review ---
  const guessRows = new Map(); // guess key -> { node, question, answer } as last sent by the server

  function buildGuessRow(guess) {
    const node = document.createElement("div");
    node.className = "guess-row";
    node.innerHTML = `
      <input type="text" class="guess-q" aria-label="Question" />
      <input type="text" class="guess-a" aria-label="Answer" />
      <button type="button" class="btn btn-secondary btn-sm" data-action="save">Save</button>
      <button type="button" class="btn btn-ghost btn-sm" data-action="dismiss">Dismiss</button>
      <span class="guess-meta muted"></span>`;
    node.querySelector(".guess-q").value = guess.question;
    node.querySelector(".guess-a").value = guess.answer;
    node.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-action]");
      if (btn) reviewGuess(guess.key, node, btn.dataset.action);
    });
    return node;
  }

  function renderGuesses(guesses) {
    const listEl = el("guessesList");
    el("guessesCard").classList.toggle("hidden", !guesses.length);
    el("guessesCount").textContent = guesses.length;

    const currentKeys = new Set(guesses.map((g) => g.key));
    for (const [key, { node }] of guessRows) {
      if (currentKeys.has(key)) continue;
      node.remove();
      guessRows.delete(key);
    }

    // Existing rows are never moved or overwritten while edited. Going backwards
    // lets each new row be placed before the one that follows it.
    let next = null;
    for (const guess of guesses.slice().reverse()) {
      const existing = guessRows.get(guess.key);
      const node = existing ? existing.node : buildGuessRow(guess);
      if (existing) {
        for (const [cls, field] of [["guess-q", "question"], ["guess-a", "answer"]]) {
          const input = node.querySelector(`.${cls}`);
          if (input.value === existing[field] && input.value !== guess[field]) input.value = guess[field];
        }
      } else {
        listEl.insertBefore(node, next);
      }
      const platform = platformById(guess.platform);
      const times = guess.times_asked === 1 ? "Asked once" : `Asked ${guess.times_asked} times`;
      const meta = `${times} · last on ${platform ? platform.label : guess.platform}`;
      node.querySelector(".guess-q").title = guess.question;
      node.querySelector(".guess-a").title = guess.answer;
      const metaEl = node.querySelector(".guess-meta");
      if (metaEl.textContent !== meta) metaEl.textContent = meta;
      guessRows.set(guess.key, { node, question: guess.question, answer: guess.answer });
      next = node;
    }
  }

  async function reviewGuess(key, node, action) {
    const buttons = node.querySelectorAll("button");
    buttons.forEach((btn) => (btn.disabled = true));
    try {
      const res = await api(`/api/guesses/${action}`, {
        method: "POST",
        body: JSON.stringify({
          key,
          question: node.querySelector(".guess-q").value,
          answer: node.querySelector(".guess-a").value,
        }),
      });
      if (res.saved) showSavedAnswer(res.saved);
      showToast(res.message, "success");
      await refreshState();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      buttons.forEach((btn) => (btn.disabled = false));
    }
  }

  // Updates one row, so unsaved edits in the other rows are kept.
  function showSavedAnswer({ question, answer }) {
    const rows = Array.from(el("answersList").querySelectorAll(".answer-row"));
    const match = rows.find(
      (row) => row.querySelector(".answer-q").value.trim().toLowerCase() === question.toLowerCase()
    );
    if (match) match.querySelector(".answer-a").value = answer;
    else el("answersList").prepend(addAnswerRow(question, answer));
  }

  function renderResume(resumeObj) {
    const card = el("resumeSummaryCard");
    const clearBtn = el("btnClearResume");
    if (!resumeObj || !resumeObj.parsed) {
      card.classList.add("hidden");
      clearBtn.classList.add("hidden");
      return;
    }
    const p = resumeObj.parsed;
    card.classList.remove("hidden");
    clearBtn.classList.remove("hidden");

    const expLabel =
      typeof p.total_experience_years === "number" ? `${p.total_experience_years} yrs exp` : "";
    const parts = [p.current_role, expLabel, p.location].filter(Boolean);
    el("resName").textContent = p.full_name || "Parsed Resume";
    el("resRole").textContent = parts.length ? ` · ${parts.join(" · ")}` : "";
    el("resMeta").textContent = resumeObj.filename || "Parsed by Gemini";
    el("resSummary").textContent = p.summary || (p.raw_text || "").slice(0, 220);

    const skillsWrap = el("resSkills");
    skillsWrap.innerHTML = "";
    for (const sk of (p.skills || []).slice(0, 14)) {
      const chip = document.createElement("span");
      chip.className = "skill-chip";
      chip.textContent = sk;
      skillsWrap.appendChild(chip);
    }
  }

  function renderEnvStatus(env) {
    el("geminiDot").className = env.gemini_configured ? "dot green" : "dot red";
    el("geminiBtnText").textContent = env.gemini_configured ? "Gemini Ready" : "Set Gemini Key";
    el("geminiMaskedHint").textContent = env.gemini_masked ? `(${env.gemini_masked})` : "(missing)";
    if (!el("inputGeminiModel").matches(":focus")) {
      el("inputGeminiModel").value = env.gemini_model || "gemini-3.5-flash-lite";
    }
  }

  function renderRunState(run) {
    renderRunResults(run.results || []);
    const startBtn = el("btnStartRun");
    const stopBtn = el("btnStopRun");
    const strip = el("liveRunStrip");
    const spinner = el("liveSpinner");
    const badge = el("livePlatformBadge");
    const msg = el("liveMessage");
    const countdown = el("liveCountdown");
    const track = el("liveProgressTrack");
    const fill = el("liveProgressFill");

    if (run.running) {
      startBtn.classList.add("hidden");
      stopBtn.classList.remove("hidden");
      stopBtn.disabled = run.phase === "stopping";
      strip.classList.remove("hidden");
      spinner.classList.remove("hidden");
      const active = platformById(run.active_platform);
      badge.className = active ? "badge badge-platform" : "badge hidden";
      if (active) {
        badge.textContent = active.label;
        badge.style.setProperty("--accent", active.accent);
      }
      msg.textContent = run.message || "Running…";

      if (typeof run.countdown_seconds === "number" && run.countdown_seconds > 0) {
        if (run.countdown_seconds > state.maxWaitObserved) {
          state.maxWaitObserved = run.countdown_seconds;
        }
        countdown.textContent = `${run.countdown_seconds}s`;
        track.classList.remove("hidden");
        const pct = Math.max(
          5,
          Math.min(100, ((state.maxWaitObserved - run.countdown_seconds) / Math.max(1, state.maxWaitObserved)) * 100)
        );
        fill.style.width = `${pct}%`;
      } else {
        state.maxWaitObserved = 0;
        countdown.textContent = "";
        track.classList.add("hidden");
      }
    } else {
      state.maxWaitObserved = 0;
      startBtn.classList.remove("hidden");
      stopBtn.classList.add("hidden");
      badge.className = "badge hidden";
      if (run.phase && run.phase !== "idle" && run.message) {
        strip.classList.remove("hidden");
        spinner.classList.add("hidden");
        countdown.textContent = run.finished_at ? "Finished" : "";
        track.classList.add("hidden");
        msg.textContent = run.message;
      } else {
        strip.classList.add("hidden");
      }
    }
  }

  function statusBadge(status) {
    switch (status) {
      case "APPLIED":
        return '<span class="badge badge-green">APPLIED</span>';
      case "SKIPPED_EXTERNAL":
        return '<span class="badge badge-amber">EXTERNAL IGNORED</span>';
      case "ALREADY_APPLIED":
        return '<span class="badge badge-muted">ALREADY APPLIED</span>';
      case "SKIPPED_UNAVAILABLE":
        return '<span class="badge badge-muted">UNAVAILABLE</span>';
      case "FAILED":
        return '<span class="badge badge-red">FAILED</span>';
      default:
        return `<span class="badge badge-muted">${escapeHtml(status)}</span>`;
    }
  }

  function sourceBadge(source) {
    if (source === "saved") return '<span class="badge badge-green">Saved Answer</span>';
    if (source === "resume") return '<span class="badge badge-green">From Resume</span>';
    return '<span class="badge badge-amber">AI Guess</span>';
  }

  function renderJobs(data) {
    const counts = data.counts || {};
    el("platformStats").innerHTML =
      `<span class="stat-label">Applied in the last 24h</span>` +
      state.platforms.map((p) => `<span>${platformBadge(p.id)} <strong>${p.applied_24h}</strong></span>`).join("");
    el("statApplied").textContent = counts.APPLIED ?? 0;
    el("statExternal").textContent = counts.SKIPPED_EXTERNAL ?? 0;
    el("statAlready").textContent = counts.ALREADY_APPLIED ?? 0;
    el("statFailed").textContent = counts.FAILED ?? 0;

    renderJobRows(data.jobs || []);
  }

  function buildJobRow(job) {
    const metaParts = [job.company, job.location, job.salary].filter(Boolean).map(escapeHtml);
    const qaItems = Array.isArray(job.qa) ? job.qa : [];
    const qaHtml = qaItems.length
      ? `<details class="qa-details">
          <summary>Gemini answered ${qaItems.length} application question(s)</summary>
          <div class="qa-list">
            ${qaItems
              .map(
                (qa) => `
                <div class="qa-item">
                  <div class="qa-q">${escapeHtml(qa.question)}</div>
                  <div class="qa-a">
                    <span>${escapeHtml(qa.answer)}</span>
                    ${sourceBadge(qa.source)}
                  </div>
                </div>`
              )
              .join("")}
          </div>
        </details>`
      : "";

    const row = document.createElement("article");
    row.className = "job-row";
    row.innerHTML = `
      <div class="job-row-top">
        <div>
          <a class="job-title" href="${escapeHtml(job.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(job.title)}</a>
          <div class="job-meta">${metaParts.join(" · ")}</div>
        </div>
        <div class="job-badges">
          ${platformBadge(job.platform)}
          ${statusBadge(job.status)}
        </div>
      </div>
      ${job.detail ? `<div class="job-detail">${escapeHtml(job.detail)}</div>` : ""}
      ${qaHtml}`;
    return row;
  }

  // Rows whose job is unchanged keep their DOM node, so polling does not lose
  // text selection, focus or expanded answers.
  const jobRows = new Map(); // "platform:job_id" -> { node, signature }

  function renderJobRows(jobs) {
    const listEl = el("jobsList");
    if (!jobs.length) {
      jobRows.clear();
      listEl.innerHTML =
        '<div class="empty-state">No matching jobs recorded yet. Select platforms above and click Start Applying.</div>';
      return;
    }
    listEl.querySelector(".empty-state")?.remove();

    const jobKey = (job) => `${job.platform}:${job.job_id}`;
    const currentKeys = new Set(jobs.map(jobKey));
    for (const [key, { node }] of jobRows) {
      if (currentKeys.has(key)) continue;
      node.remove();
      jobRows.delete(key);
    }

    let next = listEl.firstElementChild;
    for (const job of jobs) {
      const key = jobKey(job);
      const signature = JSON.stringify(job);
      const existing = jobRows.get(key);
      let node = existing?.node;
      if (existing?.signature !== signature) {
        node = buildJobRow(job);
        if (existing) {
          const details = node.querySelector("details");
          if (details) details.open = Boolean(existing.node.querySelector("details")?.open);
          if (next === existing.node) next = node;
          existing.node.replaceWith(node);
        }
        jobRows.set(key, { node, signature });
      }
      if (node === next) next = next.nextElementSibling;
      else listEl.insertBefore(node, next);
    }
  }

  async function refreshState() {
    try {
      const qs = new URLSearchParams({
        status: state.statusFilter,
        platform: state.platformFilter,
        q: state.searchQuery,
      });
      const data = await api(`/api/state?${qs.toString()}`);
      state.serverData = data;
      if (!state.platforms.length) buildPlatforms(data.platforms);
      state.platforms = data.platforms;
      data.platforms.forEach(renderPlatform);
      if (!state.answersLoaded) {
        state.answersLoaded = true;
        renderSavedAnswers(data.saved_answers);
      }
      renderGuesses(data.guesses);
      renderPendingBanner();
      renderEnvStatus(data.env);
      renderRunState(data.run);
      renderJobs(data);

      if (data.resume && data.resume.parsed) {
        state.resume = data.resume;
        renderResume(data.resume);
        try {
          window.localStorage.setItem(LS_RESUME_KEY, JSON.stringify(data.resume));
        } catch (_) {}
      } else if (state.resume && state.resume.parsed) {
        fetch("/api/resume/save", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(state.resume),
        }).catch(() => {});
      }

      if (state.logsOpen) {
        el("logsOutput").textContent = (data.logs || []).join("\n") || "No logs yet.";
      }
    } catch (err) {
      console.error("Could not refresh state", err);
    }
  }

  // --- Resume Handling ---
  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || "");
        const comma = result.indexOf(",");
        resolve(comma >= 0 ? result.slice(comma + 1) : result);
      };
      reader.onerror = () => reject(new Error("Failed to read file."));
      reader.readAsDataURL(file);
    });
  }

  async function parseResumePayload(payload) {
    el("resumeParsingRow").classList.remove("hidden");
    try {
      const res = await api("/api/resume/parse", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.resume = res.resume;
      try {
        window.localStorage.setItem(LS_RESUME_KEY, JSON.stringify(res.resume));
      } catch (_) {}
      renderResume(res.resume);
      el("resumePasteBox").classList.add("hidden");
      showToast("Resume parsed with Gemini.", "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      el("resumeParsingRow").classList.add("hidden");
    }
  }

  async function handleResumeFile(file) {
    if (!file) return;
    if (file.size > MAX_RESUME_BYTES) {
      showToast("Resume file must be 10 MB or smaller.", "error");
      return;
    }
    const content_base64 = await fileToBase64(file);
    await parseResumePayload({
      filename: file.name,
      mime_type: file.type,
      content_base64,
    });
  }

  // --- Event Wiring ---
  function bindEvents() {
    el("launchForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const platforms = selectedIds();
      if (!platforms.length) {
        showToast("Select at least one platform.", "error");
        return;
      }
      const config = {};
      for (const id of platforms) {
        const view = state.views[id];
        config[id] = buildPlatformConfig(id);
        savePacing(id);
        if (view.url && !config[id].search_url) {
          showToast(`Enter your ${platformById(id).label} job search URL first.`, "error");
          view.url.focus();
          return;
        }
        if (view.url) pushRecentUrl(id, config[id].search_url);
      }
      await startRun({ platforms, config, resume: state.resume ? state.resume.parsed : null });
    });

    el("btnAddAnswer").addEventListener("click", () => {
      addAnswerRow().querySelector(".answer-q").focus();
    });
    el("answersForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await saveAnswers();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    el("btnStopRun").addEventListener("click", async () => {
      try {
        const res = await api("/api/run/stop", { method: "POST", body: "{}" });
        showToast(res.message, "info");
        await refreshState();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Settings drawer
    el("btnToggleSettings").addEventListener("click", () => {
      el("settingsDrawer").classList.toggle("hidden");
    });
    el("btnCloseSettings").addEventListener("click", () => {
      el("settingsDrawer").classList.add("hidden");
    });

    el("settingsForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/settings", {
          method: "PUT",
          body: JSON.stringify({
            gemini_api_key: el("inputGeminiKey").value,
            gemini_model: el("inputGeminiModel").value,
          }),
        });
        el("inputGeminiKey").value = "";
        showToast(res.message, "success");
        el("settingsDrawer").classList.add("hidden");
        await refreshState();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Resume upload & paste
    const dropzone = el("resumeUploadZone");
    const fileInput = el("inputResumeFile");

    el("btnBrowseResume").addEventListener("click", (e) => {
      e.stopPropagation();
      fileInput.click();
    });
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) handleResumeFile(file);
    });
    fileInput.addEventListener("change", () => {
      const file = fileInput.files && fileInput.files[0];
      if (file) handleResumeFile(file);
      fileInput.value = "";
    });

    el("btnTogglePaste").addEventListener("click", () => {
      el("resumePasteBox").classList.toggle("hidden");
    });

    el("btnParseText").addEventListener("click", async () => {
      const text = el("inputResumeText").value.trim();
      if (!text) {
        showToast("Paste your resume text first.", "error");
        return;
      }
      await parseResumePayload({ text, filename: "Pasted resume" });
    });

    el("btnClearResume").addEventListener("click", async () => {
      state.resume = null;
      try {
        window.localStorage.removeItem(LS_RESUME_KEY);
      } catch (_) {}
      renderResume(null);
      await api("/api/resume", { method: "DELETE" }).catch(() => {});
      showToast("Resume cleared.", "info");
    });

    // History platform & status filters
    el("platformFilterPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.platformFilter = btn.dataset.platform || "ALL";
      document.querySelectorAll("#platformFilterPills .pill").forEach((p) => {
        p.classList.toggle("active", p === btn);
      });
      refreshState();
    });

    el("filterPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.statusFilter = btn.dataset.status || "ALL";
      document.querySelectorAll("#filterPills .pill").forEach((p) => {
        p.classList.toggle("active", p === btn);
      });
      refreshState();
    });

    let searchDebounce = null;
    el("inputSearchJobs").addEventListener("input", (e) => {
      state.searchQuery = e.target.value;
      window.clearTimeout(searchDebounce);
      searchDebounce = window.setTimeout(refreshState, 200);
    });

    el("btnClearHistory").addEventListener("click", async () => {
      const qs = state.platformFilter !== "ALL" ? `?platform=${encodeURIComponent(state.platformFilter)}` : "";
      try {
        const res = await api(`/api/jobs${qs}`, { method: "DELETE" });
        showToast(res.message, "info");
        await refreshState();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    el("btnToggleLogs").addEventListener("click", () => {
      state.logsOpen = !state.logsOpen;
      el("logsOutput").classList.toggle("hidden", !state.logsOpen);
      el("logsChevron").textContent = state.logsOpen ? "Hide" : "Show";
      if (state.logsOpen && state.serverData) {
        el("logsOutput").textContent = (state.serverData.logs || []).join("\n") || "No logs yet.";
      }
    });
  }

  const savedResume = readStoredJson(LS_RESUME_KEY, null);
  if (savedResume && savedResume.parsed) {
    state.resume = savedResume;
    renderResume(savedResume);
  }
  bindEvents();
  refreshState();
  window.setInterval(refreshState, 1500);
})();
