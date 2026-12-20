(() => {
  const LS_URL_KEY = "naukri_apply_url";
  const LS_RECENT_URLS_KEY = "naukri_recent_urls";
  const LS_RESUME_KEY = "naukri_resume_parsed";
  const LS_PACING_KEY = "naukri_pacing";

  const el = (id) => document.getElementById(id);

  const state = {
    statusFilter: "ALL",
    searchQuery: "",
    preset: "instant",
    resume: null,
    serverData: null,
    maxWaitObserved: 0,
    logsOpen: false,
    savingHeadless: false,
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
      throw new Error(data.error || data.message || `Request failed (${resp.status})`);
    }
    return data;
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

  function savePacingToLocalStorage() {
    try {
      window.localStorage.setItem(
        LS_PACING_KEY,
        JSON.stringify({
          preset: state.preset,
          min: Math.max(0, Number(el("inputMinDelay").value) || 0),
          max: Math.max(0, Number(el("inputMaxDelay").value) || 0),
          dailyCap: Number(el("inputDailyCap").value) || 0,
          maxPages: Number(el("inputMaxPages").value) || 0,
        })
      );
    } catch (_) {}
  }

  function loadLocalPreferences() {
    try {
      const savedUrl = window.localStorage.getItem(LS_URL_KEY) || "";
      if (savedUrl) {
        el("inputNaukriUrl").value = savedUrl;
        el("urlSavedBadge").classList.remove("hidden");
      }
      const recent = JSON.parse(window.localStorage.getItem(LS_RECENT_URLS_KEY) || "[]");
      renderRecentUrls(recent);

      const pacing = JSON.parse(window.localStorage.getItem(LS_PACING_KEY) || "null");
      if (pacing) {
        const preset = pacing.preset || "instant";
        applyPreset(preset, false);
        if (preset === "custom") {
          if (pacing.min != null) el("inputMinDelay").value = Math.max(0, Number(pacing.min) || 0);
          if (pacing.max != null) el("inputMaxDelay").value = Math.max(0, Number(pacing.max) || 0);
          updatePacingDescription();
        }
        if (pacing.dailyCap != null) el("inputDailyCap").value = Math.max(0, Number(pacing.dailyCap) || 0);
        if (pacing.maxPages != null) el("inputMaxPages").value = Math.max(0, Number(pacing.maxPages) || 0);
      }

      const savedResume = JSON.parse(window.localStorage.getItem(LS_RESUME_KEY) || "null");
      if (savedResume && savedResume.parsed) {
        state.resume = savedResume;
        renderResume(savedResume);
      }
    } catch (_) {}
  }

  function updatePacingDescription() {
    const desc = el("pacingDescription");
    if (!desc) return;
    if (state.preset === "instant") {
      desc.textContent = "Instant (0s): opens each job one by one, waits for it to load, and applies with no extra delay between jobs.";
    } else if (state.preset === "fast") {
      desc.textContent = "Fast (2–5s): waits 2–5s randomly between jobs after each one finishes.";
    } else if (state.preset === "safe") {
      desc.textContent = "Safe (4–8s): waits 4–8s randomly between jobs after each one finishes.";
    } else {
      const minD = Math.max(0, Number(el("inputMinDelay").value) || 0);
      const maxD = Math.max(minD, Number(el("inputMaxDelay").value) || 0);
      desc.textContent = `Custom (${minD}–${maxD}s): waits ${minD}–${maxD}s randomly between jobs after each one finishes.`;
    }
  }

  function applyPreset(preset, persist = true) {
    state.preset = preset;
    document.querySelectorAll(".seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.preset === preset);
    });
    if (preset === "instant") {
      el("inputMinDelay").value = 0;
      el("inputMaxDelay").value = 0;
      el("customDelayInputs").classList.add("hidden");
    } else if (preset === "fast") {
      el("inputMinDelay").value = 2;
      el("inputMaxDelay").value = 5;
      el("customDelayInputs").classList.add("hidden");
    } else if (preset === "safe") {
      el("inputMinDelay").value = 4;
      el("inputMaxDelay").value = 8;
      el("customDelayInputs").classList.add("hidden");
    } else {
      el("customDelayInputs").classList.remove("hidden");
    }
    updatePacingDescription();
    if (persist) savePacingToLocalStorage();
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

  function renderNaukriStatus(naukri) {
    const dot = el("naukriDot");
    const txt = el("naukriChipText");
    const btnLogin = el("btnNaukriLogin");
    const btnSave = el("btnNaukriSave");
    const btnCancel = el("btnNaukriCancel");

    const activeLogin =
      naukri.login_status === "launching" ||
      naukri.login_status === "awaiting_login" ||
      naukri.login_status === "saving";

    if (activeLogin) {
      dot.className = "dot amber";
      txt.textContent = naukri.login_message || "Finish sign-in in Chromium…";
      btnLogin.classList.add("hidden");
      btnSave.classList.remove("hidden");
      btnCancel.classList.remove("hidden");
    } else if (naukri.auth_exists) {
      dot.className = "dot green";
      txt.textContent = `Naukri Connected (${naukri.cookie_count || 0} cookies)`;
      btnLogin.textContent = "Re-sign in";
      btnLogin.classList.remove("hidden");
      btnSave.classList.add("hidden");
      btnCancel.classList.add("hidden");
    } else {
      dot.className = "dot red";
      txt.textContent = "Naukri Not Signed In";
      btnLogin.textContent = "Sign in to Naukri";
      btnLogin.classList.remove("hidden");
      btnSave.classList.add("hidden");
      btnCancel.classList.add("hidden");
    }
  }

  function syncHeadlessUI(isHeadless) {
    const enabled = Boolean(isHeadless);
    const toggle = el("toggleHeadless");
    const settingsInput = el("inputHeadless");
    const label = el("toggleHeadlessLabel");
    if (toggle) toggle.checked = enabled;
    if (settingsInput) settingsInput.checked = enabled;
    if (label) label.textContent = enabled ? "Headless" : "Visible";
  }

  async function persistHeadlessSetting(isHeadless) {
    const enabled = Boolean(isHeadless);
    state.savingHeadless = true;
    syncHeadlessUI(enabled);
    try {
      await api("/api/settings", {
        method: "PUT",
        body: JSON.stringify({ headless: enabled }),
      });
      showToast(
        enabled
          ? "Headless mode enabled (browser runs hidden)."
          : "Visible browser mode enabled (safer against Naukri blocks).",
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
    if (!state.savingHeadless && !el("inputHeadless").matches(":focus") && !el("toggleHeadless").matches(":focus")) {
      syncHeadlessUI(env.headless);
    }
  }

  function renderRunState(run) {
    const startBtn = el("btnStartRun");
    const stopBtn = el("btnStopRun");
    const strip = el("liveRunStrip");
    const spinner = el("liveSpinner");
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

  function renderJobs(data) {
    const counts = data.counts || {};
    el("statApplied24h").textContent = data.applied_24h ?? 0;
    el("statApplied").textContent = counts.APPLIED ?? 0;
    el("statExternal").textContent = counts.SKIPPED_EXTERNAL ?? 0;
    el("statAlready").textContent = counts.ALREADY_APPLIED ?? 0;
    el("statFailed").textContent = counts.FAILED ?? 0;

    const listEl = el("jobsList");
    const jobs = data.jobs || [];
    if (!jobs.length) {
      listEl.innerHTML =
        '<div class="empty-state">No matching jobs recorded yet. Enter a Naukri URL above and click Start Applying.</div>';
      return;
    }

    const openQaIds = new Set(
      Array.from(listEl.querySelectorAll("details.qa-details[open]")).map(
        (node) => node.dataset.jobId
      )
    );

    listEl.innerHTML = jobs
      .map((job) => {
        const metaParts = [job.company, job.location, job.salary].filter(Boolean).map(escapeHtml);
        const qaItems = Array.isArray(job.qa) ? job.qa : [];
        const isOpen = openQaIds.has(String(job.job_id));
        const qaHtml = qaItems.length
          ? `<details class="qa-details" data-job-id="${escapeHtml(job.job_id)}"${isOpen ? " open" : ""}>
              <summary>Gemini answered ${qaItems.length} sidepanel question(s)</summary>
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
              ${statusBadge(job.status)}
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
        q: state.searchQuery,
      });
      const data = await api(`/api/state?${qs.toString()}`);
      state.serverData = data;
      renderNaukriStatus(data.naukri);
      renderEnvStatus(data.env);
      renderRunState(data.run);
      renderJobs(data);

      // Sync resume between localStorage and server seamlessly
      if (data.resume && data.resume.parsed) {
        state.resume = data.resume;
        renderResume(data.resume);
        try {
          window.localStorage.setItem(LS_RESUME_KEY, JSON.stringify(data.resume));
        } catch (_) {}
      } else if (state.resume && state.resume.parsed) {
        // Re-hydrate server from localStorage if server cache was cleared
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
      // Quietly avoid spamming toast during background polling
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
  function bindEvents() {
    const urlInput = el("inputNaukriUrl");
    urlInput.addEventListener("input", () => saveUrlToLocalStorage(urlInput.value));

    el("launchForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const naukriUrl = urlInput.value.trim();
      if (!naukriUrl) {
        showToast("Enter your Naukri job search URL first.", "error");
        return;
      }
      saveUrlToLocalStorage(naukriUrl);
      pushRecentUrl(naukriUrl);
      savePacingToLocalStorage();

      const minDelay = Math.max(0, Number(el("inputMinDelay").value) || 0);
      const maxDelay = Math.max(minDelay, Number(el("inputMaxDelay").value) || 0);
      el("inputMinDelay").value = minDelay;
      el("inputMaxDelay").value = maxDelay;

      try {
        const res = await api("/api/run/start", {
          method: "POST",
          body: JSON.stringify({
            naukri_url: naukriUrl,
            resume: state.resume ? state.resume.parsed : null,
            min_delay_seconds: minDelay,
            max_delay_seconds: maxDelay,
            max_applications_per_day: Math.max(0, Number(el("inputDailyCap").value) || 0),
            max_pages: Math.max(0, Number(el("inputMaxPages").value) || 0),
            headless: Boolean(el("toggleHeadless").checked),
          }),
        });
        showToast(res.message, "success");
        await refreshState();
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

    document.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => applyPreset(btn.dataset.preset));
    });

    ["inputMinDelay", "inputMaxDelay", "inputDailyCap", "inputMaxPages"].forEach((id) => {
      el(id).addEventListener("change", () => {
        updatePacingDescription();
        savePacingToLocalStorage();
      });
    });

    el("toggleHeadless").addEventListener("change", (e) => {
      persistHeadlessSetting(e.target.checked);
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
            headless: el("inputHeadless").checked,
          }),
        });
        el("inputGeminiKey").value = "";
        syncHeadlessUI(el("inputHeadless").checked);
        showToast(res.message, "success");
        el("settingsDrawer").classList.add("hidden");
        await refreshState();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Naukri login buttons
    el("btnNaukriLogin").addEventListener("click", async () => {
      try {
        const res = await api("/api/naukri/login/start", { method: "POST", body: "{}" });
        showToast(res.message, "info");
        await refreshState();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    el("btnNaukriSave").addEventListener("click", async () => {
      try {
        const res = await api("/api/naukri/login/save", { method: "POST", body: "{}" });
        showToast(res.message, "success");
        await refreshState();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    el("btnNaukriCancel").addEventListener("click", async () => {
      try {
        const res = await api("/api/naukri/login/cancel", { method: "POST", body: "{}" });
        showToast(res.message, "info");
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

    // History filter & search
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
      try {
        const res = await api("/api/jobs", { method: "DELETE" });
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
