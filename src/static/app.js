(() => {
  const LS_URL_KEY = "naukri_apply_url";
  const LS_RECENT_URLS_KEY = "naukri_recent_urls";
  const LS_RESUME_KEY = "naukri_resume_parsed";
  const LS_PACING_KEY = "naukri_pacing";
  const LS_WF_PACING_KEY = "wellfound_pacing";
  const LS_MODE_KEY = "apply_run_mode";

  const el = (id) => document.getElementById(id);

  const state = {
    mode: "naukri",
    platformFilter: "ALL",
    statusFilter: "ALL",
    searchQuery: "",
    presets: {
      naukri: "instant",
      wellfound: "instant",
    },
    resume: null,
    serverData: null,
    maxWaitObserved: 0,
    logsOpen: false,
    savingHeadless: false,
    pendingStart: null, // { payload, queue: ["naukri" | "wellfound"] }
  };

  const PLATFORM_CONFIG = {
    naukri: {
      label: "Naukri",
      lsKey: LS_PACING_KEY,
      groupId: "naukriPresetGroup",
      customWrapId: "customDelayInputs",
      minId: "inputMinDelay",
      maxId: "inputMaxDelay",
      dailyCapId: "inputDailyCap",
      maxPagesId: "inputMaxPages",
      descId: "pacingDescription",
      toggleId: "toggleHeadless",
      toggleLabelId: "toggleHeadlessLabel",
      settingsInputId: "inputHeadless",
      dotId: "naukriDot",
      chipTextId: "naukriChipText",
      loginBtnId: "btnNaukriLogin",
      saveBtnId: "btnNaukriSave",
      cancelBtnId: "btnNaukriCancel",
      instantDesc:
        "Instant (0s): opens each Naukri job one by one and applies with no extra delay between jobs.",
    },
    wellfound: {
      label: "Wellfound",
      lsKey: LS_WF_PACING_KEY,
      groupId: "wellfoundPresetGroup",
      customWrapId: "wfCustomDelayInputs",
      minId: "inputWfMinDelay",
      maxId: "inputWfMaxDelay",
      dailyCapId: "inputWfDailyCap",
      maxPagesId: "inputWfMaxPages",
      descId: "wfPacingDescription",
      toggleId: "toggleWfHeadless",
      toggleLabelId: "toggleWfHeadlessLabel",
      settingsInputId: "inputWellfoundHeadless",
      dotId: "wellfoundDot",
      chipTextId: "wellfoundChipText",
      loginBtnId: "btnWellfoundLogin",
      saveBtnId: "btnWellfoundSave",
      cancelBtnId: "btnWellfoundCancel",
      instantDesc:
        "Instant (0s): opens each Wellfound job one by one and applies with no extra delay. Optional hiring-manager notes are left blank.",
    },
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

  // --- Mode selection ---
  function applyMode(mode, persist = true) {
    const valid = mode === "wellfound" || mode === "both" ? mode : "naukri";
    state.mode = valid;
    document.querySelectorAll("#modeSelector .mode-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === valid);
    });
    const showNaukri = valid === "naukri" || valid === "both";
    const showWellfound = valid === "wellfound" || valid === "both";
    el("naukriUrlSection").classList.toggle("hidden", !showNaukri);
    el("naukriConfigPanel").classList.toggle("hidden", !showNaukri);
    el("wellfoundInfoBanner").classList.toggle("hidden", !showWellfound);
    el("wellfoundConfigPanel").classList.toggle("hidden", !showWellfound);

    if (persist) {
      try {
        window.localStorage.setItem(LS_MODE_KEY, valid);
      } catch (_) {}
    }
  }

  // --- localStorage helpers ---
  function saveUrlToLocalStorage(url) {
    const trimmed = (url || "").trim();
    try {
      if (trimmed) {
        window.localStorage.setItem(LS_URL_KEY, trimmed);
        el("urlSavedBadge").classList.remove("hidden");
      } else {
        window.localStorage.removeItem(LS_URL_KEY);
        el("urlSavedBadge").classList.add("hidden");
      }
    } catch (_) {}
  }

  function pushRecentUrl(url) {
    const trimmed = (url || "").trim();
    if (!trimmed) return;
    try {
      const existing = JSON.parse(window.localStorage.getItem(LS_RECENT_URLS_KEY) || "[]");
      const list = [trimmed, ...existing.filter((u) => u !== trimmed)].slice(0, 4);
      window.localStorage.setItem(LS_RECENT_URLS_KEY, JSON.stringify(list));
      renderRecentUrls(list);
    } catch (_) {}
  }

  function renderRecentUrls(urls) {
    const wrap = el("recentUrlsWrap");
    const listEl = el("recentUrlsList");
    if (!urls || !urls.length) {
      wrap.classList.add("hidden");
      return;
    }
    wrap.classList.remove("hidden");
    listEl.innerHTML = "";
    for (const url of urls) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "recent-chip";
      btn.title = url;
      btn.textContent = url.replace(/^https?:\/\/(www\.)?naukri\.com\//, "");
      btn.addEventListener("click", () => {
        el("inputNaukriUrl").value = url;
        saveUrlToLocalStorage(url);
      });
      listEl.appendChild(btn);
    }
  }

  function savePacingToLocalStorage(platform) {
    const cfg = PLATFORM_CONFIG[platform];
    try {
      window.localStorage.setItem(
        cfg.lsKey,
        JSON.stringify({
          preset: state.presets[platform],
          min: Math.max(0, Number(el(cfg.minId).value) || 0),
          max: Math.max(0, Number(el(cfg.maxId).value) || 0),
          dailyCap: Math.max(0, Number(el(cfg.dailyCapId).value) || 0),
          maxPages: Math.max(0, Number(el(cfg.maxPagesId).value) || 0),
        })
      );
    } catch (_) {}
  }

  function updatePacingDescription(platform) {
    const cfg = PLATFORM_CONFIG[platform];
    const desc = el(cfg.descId);
    if (!desc) return;
    const preset = state.presets[platform];
    if (preset === "instant") {
      desc.textContent = cfg.instantDesc;
    } else if (preset === "fast") {
      desc.textContent = `Fast (2–5s): waits 2–5s randomly between ${cfg.label} jobs.`;
    } else if (preset === "safe") {
      desc.textContent = `Safe (4–8s): waits 4–8s randomly between ${cfg.label} jobs.`;
    } else {
      const minD = Math.max(0, Number(el(cfg.minId).value) || 0);
      const maxD = Math.max(minD, Number(el(cfg.maxId).value) || 0);
      desc.textContent = `Custom (${minD}–${maxD}s): waits ${minD}–${maxD}s randomly between ${cfg.label} jobs.`;
    }
  }

  function applyPreset(platform, preset, persist = true) {
    const cfg = PLATFORM_CONFIG[platform];
    state.presets[platform] = preset;
    el(cfg.groupId)
      .querySelectorAll(".seg-btn")
      .forEach((b) => {
        b.classList.toggle("active", b.dataset.preset === preset);
      });

    if (preset === "instant") {
      el(cfg.minId).value = 0;
      el(cfg.maxId).value = 0;
      el(cfg.customWrapId).classList.add("hidden");
    } else if (preset === "fast") {
      el(cfg.minId).value = 2;
      el(cfg.maxId).value = 5;
      el(cfg.customWrapId).classList.add("hidden");
    } else if (preset === "safe") {
      el(cfg.minId).value = 4;
      el(cfg.maxId).value = 8;
      el(cfg.customWrapId).classList.add("hidden");
    } else {
      el(cfg.customWrapId).classList.remove("hidden");
    }
    updatePacingDescription(platform);
    if (persist) savePacingToLocalStorage(platform);
  }

  function loadPlatformPacing(platform) {
    const cfg = PLATFORM_CONFIG[platform];
    try {
      const pacing = JSON.parse(window.localStorage.getItem(cfg.lsKey) || "null");
      if (!pacing) return;
      const preset = pacing.preset || "instant";
      applyPreset(platform, preset, false);
      if (preset === "custom") {
        if (pacing.min != null) el(cfg.minId).value = Math.max(0, Number(pacing.min) || 0);
        if (pacing.max != null) el(cfg.maxId).value = Math.max(0, Number(pacing.max) || 0);
        updatePacingDescription(platform);
      }
      if (pacing.dailyCap != null) el(cfg.dailyCapId).value = Math.max(0, Number(pacing.dailyCap) || 0);
      if (pacing.maxPages != null) el(cfg.maxPagesId).value = Math.max(0, Number(pacing.maxPages) || 0);
    } catch (_) {}
  }

  function loadLocalPreferences() {
    try {
      const savedMode = window.localStorage.getItem(LS_MODE_KEY) || "naukri";
      applyMode(savedMode, false);

      const savedUrl = window.localStorage.getItem(LS_URL_KEY) || "";
      if (savedUrl) {
        el("inputNaukriUrl").value = savedUrl;
        el("urlSavedBadge").classList.remove("hidden");
      }
      const recent = JSON.parse(window.localStorage.getItem(LS_RECENT_URLS_KEY) || "[]");
      renderRecentUrls(recent);

      loadPlatformPacing("naukri");
      loadPlatformPacing("wellfound");

      const savedResume = JSON.parse(window.localStorage.getItem(LS_RESUME_KEY) || "null");
      if (savedResume && savedResume.parsed) {
        state.resume = savedResume;
        renderResume(savedResume);
      }
    } catch (_) {}
  }

  function buildPlatformPayload(platform) {
    const cfg = PLATFORM_CONFIG[platform];
    const minDelay = Math.max(0, Number(el(cfg.minId).value) || 0);
    const maxDelay = Math.max(minDelay, Number(el(cfg.maxId).value) || 0);
    el(cfg.minId).value = minDelay;
    el(cfg.maxId).value = maxDelay;
    return {
      min_delay_seconds: minDelay,
      max_delay_seconds: maxDelay,
      max_applications_per_day: Math.max(0, Number(el(cfg.dailyCapId).value) || 0),
      max_pages: Math.max(0, Number(el(cfg.maxPagesId).value) || 0),
      headless: Boolean(el(cfg.toggleId).checked),
    };
  }

  // --- Pending auto-start UX ---
  function renderPendingBanner() {
    const banner = el("pendingLoginBanner");
    const txt = el("pendingLoginText");
    if (!state.pendingStart || !state.pendingStart.queue.length) {
      banner.classList.add("hidden");
      return;
    }
    const nextPlatform = state.pendingStart.queue[0];
    const label = PLATFORM_CONFIG[nextPlatform].label;
    const more = state.pendingStart.queue.length > 1;
    txt.textContent = more
      ? `First-time login required: sign in to ${label} in the Chromium window, then click "Save Session & Next".`
      : `First-time login required: sign in to ${label} in the Chromium window, then click "Save Session & Start".`;
    banner.classList.remove("hidden");
  }

  async function startLoginForPlatform(platform) {
    const res = await api(`/api/${platform}/login/start`, { method: "POST", body: "{}" });
    showToast(res.message, "info");
    await refreshState();
  }

  async function executeStartPayload(payload) {
    const res = await api("/api/run/start", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    state.pendingStart = null;
    renderPendingBanner();
    showToast(res.message, "success");
    await refreshState();
  }

  // --- Rendering ---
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

  function renderPlatformStatus(platform, statusObj) {
    if (!statusObj) return;
    const cfg = PLATFORM_CONFIG[platform];
    const dot = el(cfg.dotId);
    const txt = el(cfg.chipTextId);
    const btnLogin = el(cfg.loginBtnId);
    const btnSave = el(cfg.saveBtnId);
    const btnCancel = el(cfg.cancelBtnId);

    const activeLogin =
      statusObj.login_status === "launching" ||
      statusObj.login_status === "awaiting_login" ||
      statusObj.login_status === "saving";

    const isPending =
      state.pendingStart &&
      state.pendingStart.queue.length > 0 &&
      state.pendingStart.queue[0] === platform;

    if (activeLogin) {
      dot.className = "dot amber";
      txt.textContent = statusObj.login_message || `Finish ${cfg.label} sign-in…`;
      btnLogin.classList.add("hidden");
      btnSave.textContent = isPending
        ? state.pendingStart.queue.length > 1
          ? "Save Session & Next"
          : "Save Session & Start"
        : "Save Session";
      btnSave.classList.remove("hidden");
      btnCancel.classList.remove("hidden");
    } else if (statusObj.auth_exists) {
      dot.className = "dot green";
      txt.textContent = `${cfg.label} Connected (${statusObj.cookie_count || 0})`;
      btnLogin.textContent = `Re-sign in`;
      btnLogin.classList.remove("hidden");
      btnSave.classList.add("hidden");
      btnCancel.classList.add("hidden");
    } else {
      dot.className = "dot red";
      txt.textContent = `${cfg.label} Signed Out`;
      btnLogin.textContent = `Sign in to ${cfg.label}`;
      btnLogin.classList.remove("hidden");
      btnSave.classList.add("hidden");
      btnCancel.classList.add("hidden");
    }
  }

  function syncHeadlessUI(platform, isHeadless) {
    const cfg = PLATFORM_CONFIG[platform];
    const enabled = Boolean(isHeadless);
    const toggle = el(cfg.toggleId);
    const settingsInput = el(cfg.settingsInputId);
    const label = el(cfg.toggleLabelId);
    if (toggle) toggle.checked = enabled;
    if (settingsInput) settingsInput.checked = enabled;
    if (label) label.textContent = enabled ? "Headless" : "Visible";
  }

  async function persistHeadlessSetting(platform, isHeadless) {
    const cfg = PLATFORM_CONFIG[platform];
    const enabled = Boolean(isHeadless);
    state.savingHeadless = true;
    syncHeadlessUI(platform, enabled);
    const body =
      platform === "wellfound"
        ? { wellfound_headless: enabled }
        : { naukri_headless: enabled, headless: enabled };
    try {
      await api("/api/settings", {
        method: "PUT",
        body: JSON.stringify(body),
      });
      showToast(
        enabled
          ? `${cfg.label} headless mode enabled (browser runs hidden).`
          : `${cfg.label} visible browser mode enabled (safer against blocks).`,
        "info"
      );
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      state.savingHeadless = false;
    }
  }

  function renderEnvStatus(env) {
    el("geminiDot").className = env.gemini_configured ? "dot green" : "dot red";
    el("geminiBtnText").textContent = env.gemini_configured ? "Gemini Ready" : "Set Gemini Key";
    el("geminiMaskedHint").textContent = env.gemini_masked ? `(${env.gemini_masked})` : "(missing)";
    if (!el("inputGeminiModel").matches(":focus")) {
      el("inputGeminiModel").value = env.gemini_model || "gemini-3.5-flash-lite";
    }
    if (!state.savingHeadless) {
      if (!el("inputHeadless").matches(":focus") && !el("toggleHeadless").matches(":focus")) {
        syncHeadlessUI("naukri", env.naukri_headless ?? env.headless);
      }
      if (!el("inputWellfoundHeadless").matches(":focus") && !el("toggleWfHeadless").matches(":focus")) {
        syncHeadlessUI("wellfound", env.wellfound_headless ?? false);
      }
    }
  }

  function renderRunState(run) {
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
      if (run.active_platform === "naukri" || run.active_platform === "wellfound") {
        badge.textContent = run.active_platform.toUpperCase();
        badge.className = `badge ${run.active_platform === "wellfound" ? "badge-wellfound" : "badge-naukri"}`;
      } else {
        badge.className = "badge hidden";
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

  function platformBadge(platform) {
    const norm = (platform || "naukri").toLowerCase();
    if (norm === "wellfound") {
      return '<span class="badge badge-wellfound">WELLFOUND</span>';
    }
    return '<span class="badge badge-naukri">NAUKRI</span>';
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

  function renderJobs(data) {
    const counts = data.counts || {};
    const byPlatform = data.applied_24h_by_platform || {};
    el("statNaukri24h").textContent = byPlatform.naukri ?? 0;
    el("statWellfound24h").textContent = byPlatform.wellfound ?? 0;
    el("statApplied").textContent = counts.APPLIED ?? 0;
    el("statExternal").textContent = counts.SKIPPED_EXTERNAL ?? 0;
    el("statAlready").textContent = counts.ALREADY_APPLIED ?? 0;
    el("statFailed").textContent = counts.FAILED ?? 0;

    const listEl = el("jobsList");
    const jobs = data.jobs || [];
    if (!jobs.length) {
      listEl.innerHTML =
        '<div class="empty-state">No matching jobs recorded yet. Select a platform above and click Start Applying.</div>';
      return;
    }

    const openQaIds = new Set(
      Array.from(listEl.querySelectorAll("details.qa-details[open]")).map(
        (node) => node.dataset.jobKey
      )
    );

    listEl.innerHTML = jobs
      .map((job) => {
        const jobKey = `${job.platform || "naukri"}:${job.job_id}`;
        const metaParts = [job.company, job.location, job.salary].filter(Boolean).map(escapeHtml);
        const qaItems = Array.isArray(job.qa) ? job.qa : [];
        const isOpen = openQaIds.has(jobKey);
        const qaHtml = qaItems.length
          ? `<details class="qa-details" data-job-key="${escapeHtml(jobKey)}"${isOpen ? " open" : ""}>
              <summary>Gemini answered ${qaItems.length} application question(s)</summary>
              <div class="qa-list">
                ${qaItems
                  .map(
                    (qa) => `
                    <div class="qa-item">
                      <div class="qa-q">${escapeHtml(qa.question)}</div>
                      <div class="qa-a">
                        <span>${escapeHtml(qa.answer)}</span>
                        <span class="badge ${qa.source === "resume" ? "badge-green" : "badge-amber"}">
                          ${qa.source === "resume" ? "From Resume" : "AI Guess"}
                        </span>
                      </div>
                    </div>`
                  )
                  .join("")}
              </div>
            </details>`
          : "";

        return `
          <article class="job-row">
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
            ${qaHtml}
          </article>
        `;
      })
      .join("");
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
      renderPlatformStatus("naukri", data.naukri);
      renderPlatformStatus("wellfound", data.wellfound);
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
    } catch (_) {}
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
    if (file.size > 8 * 1024 * 1024) {
      showToast("Resume file must be under 8 MB.", "error");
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
  function bindPlatformControls(platform) {
    const cfg = PLATFORM_CONFIG[platform];

    el(cfg.groupId)
      .querySelectorAll(".seg-btn")
      .forEach((btn) => {
        btn.addEventListener("click", () => applyPreset(platform, btn.dataset.preset));
      });

    [cfg.minId, cfg.maxId, cfg.dailyCapId, cfg.maxPagesId].forEach((id) => {
      el(id).addEventListener("change", () => {
        updatePacingDescription(platform);
        savePacingToLocalStorage(platform);
      });
    });

    el(cfg.toggleId).addEventListener("change", (e) => {
      persistHeadlessSetting(platform, e.target.checked);
    });

    el(cfg.loginBtnId).addEventListener("click", async () => {
      try {
        await startLoginForPlatform(platform);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    el(cfg.saveBtnId).addEventListener("click", async () => {
      try {
        const res = await api(`/api/${platform}/login/save`, { method: "POST", body: "{}" });
        showToast(res.message, "success");

        if (state.pendingStart && state.pendingStart.queue[0] === platform) {
          state.pendingStart.queue.shift();
          renderPendingBanner();
          if (state.pendingStart.queue.length > 0) {
            const nextPlatform = state.pendingStart.queue[0];
            await startLoginForPlatform(nextPlatform);
          } else {
            const queuedPayload = state.pendingStart.payload;
            await executeStartPayload(queuedPayload);
          }
          return;
        }
        await refreshState();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    el(cfg.cancelBtnId).addEventListener("click", async () => {
      try {
        const res = await api(`/api/${platform}/login/cancel`, { method: "POST", body: "{}" });
        if (state.pendingStart && state.pendingStart.queue[0] === platform) {
          state.pendingStart = null;
          renderPendingBanner();
        }
        showToast(res.message, "info");
        await refreshState();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  function bindEvents() {
    document.querySelectorAll("#modeSelector .mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => applyMode(btn.dataset.mode));
    });

    const urlInput = el("inputNaukriUrl");
    urlInput.addEventListener("input", () => saveUrlToLocalStorage(urlInput.value));

    bindPlatformControls("naukri");
    bindPlatformControls("wellfound");

    el("launchForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const mode = state.mode;
      const includeNaukri = mode === "naukri" || mode === "both";
      const naukriUrl = urlInput.value.trim();

      if (includeNaukri && !naukriUrl) {
        showToast("Enter your Naukri job search URL first.", "error");
        return;
      }

      if (includeNaukri) {
        saveUrlToLocalStorage(naukriUrl);
        pushRecentUrl(naukriUrl);
      }
      savePacingToLocalStorage("naukri");
      savePacingToLocalStorage("wellfound");

      const naukriPayload = buildPlatformPayload("naukri");
      const wellfoundPayload = buildPlatformPayload("wellfound");

      const payload = {
        mode,
        naukri_url: includeNaukri ? naukriUrl : "",
        resume: state.resume ? state.resume.parsed : null,
        naukri: naukriPayload,
        wellfound: wellfoundPayload,
      };

      try {
        await executeStartPayload(payload);
      } catch (err) {
        const missing = err.data && Array.isArray(err.data.missing_platforms) ? err.data.missing_platforms : [];
        if (missing.length > 0) {
          state.pendingStart = { payload, queue: missing.slice() };
          renderPendingBanner();
          try {
            await startLoginForPlatform(missing[0]);
          } catch (loginErr) {
            state.pendingStart = null;
            renderPendingBanner();
            showToast(loginErr.message, "error");
          }
          return;
        }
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
      const nkHeadless = el("inputHeadless").checked;
      const wfHeadless = el("inputWellfoundHeadless").checked;
      try {
        const res = await api("/api/settings", {
          method: "PUT",
          body: JSON.stringify({
            gemini_api_key: el("inputGeminiKey").value,
            gemini_model: el("inputGeminiModel").value,
            naukri_headless: nkHeadless,
            wellfound_headless: wfHeadless,
          }),
        });
        el("inputGeminiKey").value = "";
        syncHeadlessUI("naukri", nkHeadless);
        syncHeadlessUI("wellfound", wfHeadless);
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

  loadLocalPreferences();
  bindEvents();
  refreshState();
  window.setInterval(refreshState, 1500);
})();
