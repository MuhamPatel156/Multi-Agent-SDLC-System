/* ==========================================================================
   AetherForge — Glassmorphism v3 Multi-Agent SDLC Platform SPA
   100% real backend data from PostgreSQL & isolated Docker sandbox.
   Zero hallucinated metrics, zero host path leaks.
   ========================================================================== */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const esc = (v) =>
    String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const STAGE_ART = {
    REQUIREMENTS: "/static/assets/hero-sdlc.jpg",
    PLANNING: "/static/assets/pipeline-loop.jpg",
    SYSTEM_DESIGN: "/static/assets/design-agents.jpg",
    DEVELOPMENT: "/static/assets/dev-agents.jpg",
    TESTING: "/static/assets/testing-agents.jpg",
    DEPLOYMENT: "/static/assets/deploy-agents.jpg",
  };

  const CHANNELS = [
    { id: "multi-agent-orchestrator", label: "# multi-agent-orchestrator" },
    { id: "requirements-gathering", label: "# requirements-gathering" },
    { id: "architecture-design", label: "# architecture-design" },
    { id: "development-logs", label: "# development-logs" },
    { id: "test-results", label: "# test-results" },
  ];

  const VIEW_TITLES = {
    dashboard: "SDLC Orchestrator",
    chat: "Agent Chat",
    artifacts: "Artifacts & Code",
    projects: "Previous Projects",
    billing: "Subscriptions & Billing",
    swarm: "Swarm Customization",
    observability: "Observability & Analytics",
    ide: "Sandbox IDE",
    handover: "Client Portal White-Label",
    profile: "My Profile & Account",
  };

  const state = {
    customer: null,
    projects: [],
    projectId: "",
    view: "dashboard",
    authMode: "register",
    channel: "multi-agent-orchestrator",
    chatMessages: [],
    chatFiles: [],
    chatDraft: "",
    archiveFilter: "all",
    billingCycle: "monthly",
    selectedBot: "devbot",
    swarmDraft: null,
    selectedArtifactId: "",
    selectedArtifactContent: null,
    artifactTab: "diagram",
    selectedIdePath: "",
    ideFileContent: null,
    ideViewport: "100%",
    overview: null,
    customerStatus: null,
    pollTimer: null,
    searchQuery: "",
  };

  function toast(msg, isErr = false) {
    const el = $("af-toast");
    el.textContent = msg;
    el.className = "af-toast" + (isErr ? " err" : "");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add("hidden"), 4200);
  }

  async function api(url, opts = {}) {
    const headers = Object.assign(
      opts.body && !(opts.body instanceof ArrayBuffer) && typeof opts.body === "string"
        ? { "Content-Type": "application/json" }
        : {},
      opts.headers || {}
    );
    const resp = await fetch(url, { credentials: "same-origin", ...opts, headers });
    if (resp.status === 204) return null;
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `Request failed (${resp.status})`);
    return data;
  }

  function fmtTime(iso) {
    if (!iso) return "";
    try {
      return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    } catch {
      return "";
    }
  }

  function fmtBytes(bytes) {
    const n = Number(bytes || 0);
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    if (n >= 1024) return `${Math.round(n / 1024)} KB`;
    return `${n} B`;
  }

  function badgeHtml(status) {
    const s = String(status || "NOT_STARTED").toUpperCase();
    if (["APPROVED", "PASS", "VERIFIED", "RELEASE_READY", "CLOSED", "INDEXED", "TRANSFERRED"].includes(s))
      return `<span class="af-badge ok">${esc(s)}</span>`;
    if (["ACTIVE", "IN_PROGRESS", "EXECUTING", "UNDER_REVIEW", "READY"].includes(s))
      return `<span class="af-badge active">${esc(s)}</span>`;
    if (["NEEDS_HUMAN_REVIEW", "WARNING", "PENDING", "PENDING_APPROVAL"].includes(s))
      return `<span class="af-badge warn">${esc(s)}</span>`;
    if (["FAIL", "FAILED", "SANDBOX_FAILED"].includes(s))
      return `<span class="af-badge err">${esc(s)}</span>`;
    return `<span class="af-badge violet">${esc(s)}</span>`;
  }

  /* =========================================================
     AUTH SCREEN
     ========================================================= */
  function setAuthMode(mode) {
    state.authMode = mode;
    const isReg = mode === "register";
    $("auth-tab-register").classList.toggle("active", isReg);
    $("auth-tab-login").classList.toggle("active", !isReg);
    $("auth-register-fields").classList.toggle("hidden", !isReg);
    $("auth-login-fields").classList.toggle("hidden", isReg);
    $("auth-heading").textContent = isReg ? "Get started with AetherForge" : "Welcome back";
    $("auth-sub").textContent = isReg
      ? "Build and deliver custom websites via our 6-stage autonomous AI agent swarm."
      : "Sign in to access your autonomous SDLC workspaces.";
    $("auth-submit").innerHTML = `<span>${isReg ? "Deploy Your Agent Swarm" : "Sign In to Workspace"}</span>`;
    $("auth-switch-hint").textContent = isReg ? "Already have an account?" : "New to AetherForge?";
    $("auth-switch-btn").textContent = isReg ? "Sign in" : "Create account";
    $("auth-error").classList.add("hidden");
  }

  function syncCustomerIdentity(customer) {
    state.customer = customer;
    const displayName = customer.full_name || (customer.email || "U").split("@")[0];
    const initial = (displayName[0] || "U").toUpperCase();
    $("top-avatar").textContent = initial;
    if ($("top-user-name")) $("top-user-name").textContent = displayName;
    if ($("pd-name")) $("pd-name").textContent = displayName;
    if ($("pd-email")) $("pd-email").textContent = customer.email || "";
    $("sf-avatar").textContent = initial;
    $("sf-name").textContent = displayName;
    $("sf-email").textContent = customer.email || "";
  }

  async function enterWorkspace(customer, autoProjectId = "") {
    $("auth-screen").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
    syncCustomerIdentity(customer);
    await loadProjects(autoProjectId);
    const hashView = (location.hash || "#dashboard").slice(1);
    const targetView = VIEW_TITLES[hashView] ? hashView : "dashboard";
    navigate(targetView);
    startPolling();
  }

  function clearProjectState() {
    state.overview = null;
    state.customerStatus = null;
    state.chatMessages = [];
    state.swarmDraft = null;
    state.selectedArtifactId = "";
    state.selectedArtifactContent = null;
    state.selectedIdePath = "";
    state.ideFileContent = null;
    if ($("crumb-project")) $("crumb-project").textContent = "Workspace";
    if ($("top-pipeline-text")) $("top-pipeline-text").textContent = "No active project";
    if ($("sf-status-sub")) $("sf-status-sub").textContent = "Ready";
  }

  async function loadProjects(preferId = "") {
    const data = await api("/api/v1/customer/projects");
    state.projects = data.projects || [];
    const sel = $("project-select");
    sel.innerHTML = state.projects.length
      ? state.projects
          .map((p) => `<option value="${esc(p.tracking_code)}">${esc(p.name)}</option>`)
          .join("")
      : `<option value="">No projects yet</option>`;
    const prevId = state.projectId;
    if (preferId && state.projects.some((p) => p.tracking_code === preferId)) {
      state.projectId = preferId;
    } else if (!state.projectId || !state.projects.some((p) => p.tracking_code === state.projectId)) {
      state.projectId = state.projects[0]?.tracking_code || "";
    }
    sel.value = state.projectId;
    if (!state.projectId || state.projectId !== prevId) {
      clearProjectState();
    }
    const activeProj = state.projects.find((p) => p.tracking_code === state.projectId);
    $("crumb-project").textContent = activeProj ? activeProj.name : "Workspace";
  }

  function startPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(async () => {
      if (!state.projectId) return;
      const focused = document.activeElement?.id || "";
      if (["af-chat-input", "af-review-note", "sw-prompt"].includes(focused)) return;
      if (["dashboard", "chat"].includes(state.view)) {
        await renderCurrentView(true);
      }
    }, 6000);
  }

  function navigate(view) {
    if (!VIEW_TITLES[view]) view = "dashboard";
    state.view = view;
    if (location.hash !== `#${view}`) history.replaceState(null, "", `#${view}`);
    document.querySelectorAll(".af-nav-item").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === view);
    });
    $("crumb-page").textContent = VIEW_TITLES[view];
    renderCurrentView(false);
  }

  async function renderCurrentView(silent = false) {
    const root = $("af-view-root");
    if (!state.projectId && !["projects", "billing", "profile"].includes(state.view)) {
      root.innerHTML = `
        <div class="glass" style="padding:36px;text-align:center">
          <h2>Welcome to AetherForge</h2>
          <p class="af-muted">Create your first project to launch the 6-stage autonomous SDLC swarm.</p>
          <button class="af-btn af-btn-gradient af-btn-lg" id="empty-new-proj" type="button">＋ New Project</button>
        </div>`;
      $("empty-new-proj")?.addEventListener("click", () => $("new-project-modal").showModal());
      return;
    }
    try {
      if (state.view === "dashboard") await renderDashboard(root);
      else if (state.view === "chat") await renderChat(root);
      else if (state.view === "artifacts") await renderArtifacts(root);
      else if (state.view === "projects") await renderArchive(root);
      else if (state.view === "billing") await renderBilling(root);
      else if (state.view === "swarm") await renderSwarm(root);
      else if (state.view === "observability") await renderObservability(root);
      else if (state.view === "ide") await renderIde(root);
      else if (state.view === "handover") await renderHandover(root);
      else if (state.view === "profile") await renderProfile(root);
    } catch (err) {
      if (!silent) toast(err.message, true);
      if (!silent) root.innerHTML = `<div class="glass" style="padding:24px"><div class="af-error">${esc(err.message)}</div></div>`;
    }
  }

  function syncTopStatus(ov) {
    if (!ov) return;
    $("crumb-project").textContent = ov.project.name;
    if ($("top-pipeline-text")) {
      $("top-pipeline-text").textContent =
        ov.project.status === "RELEASE_READY"
          ? "Pipeline Complete · Ready"
          : `Pipeline: ${ov.project.status === "ACTIVE" ? "Running" : ov.project.status}`;
    }
    if ($("sf-status-sub")) {
      $("sf-status-sub").textContent = `${ov.kpis.overall_progress}% · ${ov.kpis.llm_model}`;
    }
  }

  /* =========================================================
     VIEW 02: ORCHESTRATOR DASHBOARD
     ========================================================= */
  async function renderDashboard(root) {
    const [ov, status] = await Promise.all([
      api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/overview`),
      api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}`),
    ]);
    state.overview = ov;
    state.customerStatus = status;
    syncTopStatus(ov);

    const k = ov.kpis;
    const reviewHtml = status.pending_review
      ? `<section class="glass af-review-banner">
          <div class="af-page-head-row">
            <div>
              <strong>Human Review Required — ${esc(status.pending_review.stage)}</strong>
              <p class="af-muted" style="margin:4px 0 8px;font-size:12.5px">Review these semantic checks and approve to continue or request rework.</p>
            </div>
            ${badgeHtml("NEEDS_HUMAN_REVIEW")}
          </div>
          <div class="af-stack-sm" style="margin-bottom:10px">
            ${(status.pending_review.findings || [])
              .map(
                (f) => `<div class="af-stream-line" style="border-left-color:var(--amber)"><strong>${esc(f.check_id)}</strong> (${esc(f.severity)}): ${esc(f.description)}</div>`
              )
              .join("")}
          </div>
          <div class="af-row-gap af-wrap">
            <input id="af-review-note" type="text" placeholder="Optional review note…" style="flex:1;min-width:220px;padding:9px 12px;border-radius:10px;border:1px solid var(--line);background:rgba(4,8,18,.8);color:#fff" />
            <button id="af-rev-approve" class="af-btn af-btn-gradient" type="button">Approve &amp; Continue</button>
            <button id="af-rev-rework" class="af-btn af-btn-danger" type="button">Request Rework</button>
          </div>
        </section>`
      : "";

    root.innerHTML = `
      <div class="af-page-head-row">
        <div class="af-page-head">
          <h1>Multi-Agent SDLC Workflow Orchestrator</h1>
          <p>6 autonomous AI agents executing the software development lifecycle for <strong>${esc(ov.project.name)}</strong>.</p>
        </div>
        <button id="dash-remove-proj" class="af-btn af-btn-danger af-btn-sm" type="button">Remove Project</button>
      </div>
      <section class="glass af-kpi-strip">
        <div>
          <div class="af-kpi-label"><span>Overall Progress</span><strong style="color:#67e8f9">${k.overall_progress}%</strong></div>
          <div class="af-prog-track"><div class="af-prog-fill" style="width:${k.overall_progress}%"></div></div>
        </div>
        <div><div class="af-kpi-label">Execution Time</div><div class="af-kpi-val">${esc(k.execution_time_label)}</div></div>
        <div><div class="af-kpi-label">Tokens Used</div><div class="af-kpi-val">${esc(k.tokens_label)}</div></div>
        <div><div class="af-kpi-label">Artifacts Generated</div><div class="af-kpi-val">${k.artifacts_count}</div></div>
        <div><div class="af-kpi-label">Test Pass Rate</div><div class="af-kpi-val">${k.test_pass_rate === null ? "—" : k.test_pass_rate + "%"}</div></div>
      </section>
      ${reviewHtml}
      <section class="af-pipeline-grid">
        ${ov.stages
          .map((s) => {
            const cls = s.status === "APPROVED" ? "done" : s.status === "ACTIVE" ? "active" : "queued";
            const stateTxt =
              s.status === "APPROVED"
                ? `Completed (100%)`
                : s.status === "ACTIVE"
                ? `Active (${s.progress_percent}%)`
                : `Pending (${s.status})`;
            return `<article class="af-bot-card ${cls}" data-go-stage="${esc(s.department)}">
              <div class="af-bot-top-row">
                <span class="af-bot-head">${esc(s.stage_num)}. ${esc(s.stage_title)}</span>
                ${badgeHtml(s.validation_status || s.status)}
              </div>
              <div class="af-bot-art"><img src="${esc(STAGE_ART[s.department] || STAGE_ART.REQUIREMENTS)}" alt="${esc(s.bot_name)}" /></div>
              <div class="af-bot-top-row">
                <span class="af-bot-name">${esc(s.bot_name)}</span>
                <span class="af-muted" style="font-size:12px;font-weight:700">${esc(stateTxt)}</span>
              </div>
              <div class="af-bot-desc">${esc(s.active_task || s.description)}</div>
              ${
                s.total_tasks > 0
                  ? `<button class="af-btn af-btn-glass af-btn-sm" data-rework-stage="${esc(s.department)}" type="button" style="margin-top:auto">↺ Send for rework</button>`
                  : ""
              }
            </article>`;
          })
          .join("")}
      </section>
      <section class="af-dash-bottom">
        <div class="glass af-stream-box">
          <div class="af-page-head-row"><strong>Agent Activity Stream</strong><span class="af-muted" style="font-size:12px">Latest audit events</span></div>
          <div class="af-stream-list">
            ${
              ov.activity_stream.length
                ? ov.activity_stream
                    .map(
                      (e) => `<div class="af-stream-line"><span style="color:#67e8f9">[${esc(fmtTime(e.created_at))}]</span> ${esc(e.message)}</div>`
                    )
                    .join("")
                : `<div class="af-muted">No activity recorded yet.</div>`
            }
          </div>
        </div>
        <div class="glass af-build-card">
          <div class="af-stack-sm">
            <strong>Current Build</strong>
            <div class="af-muted" style="font-size:13px">${
              ov.latest_build
                ? `Build <code>${esc(ov.latest_build.build_id.slice(0, 8))}</code> · ${ov.latest_build.file_count} files · Sandbox: ${esc(ov.latest_build.sandbox_status || "PENDING")}`
                : "No materialized build yet. Builds are exported automatically after Development completes."
            }</div>
            ${
              ov.latest_build
                ? `<div class="af-row-gap af-wrap" style="margin-top:6px">
                    <a class="af-btn af-btn-gradient af-btn-sm" href="${esc(ov.latest_build.download_url)}" download>Download ZIP</a>
                    <button class="af-btn af-btn-glass af-btn-sm" id="dash-open-ide" type="button">Open Sandbox IDE</button>
                  </div>`
                : ""
            }
          </div>
        </div>
      </section>
    `;

    root.querySelectorAll(".af-bot-card").forEach((c) =>
      c.addEventListener("click", (e) => {
        if (e.target.closest("[data-rework-stage]")) return;
        navigate("artifacts");
      })
    );
    root.querySelectorAll("[data-rework-stage]").forEach((btn) =>
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const stage = btn.dataset.reworkStage;
        const instructions = window.prompt(
          `Send ${stage} back for another rework loop.\nDescribe what should be improved or fixed:`
        );
        if (!instructions || instructions.trim().length < 5) return;
        try {
          const res = await api(
            `/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/stages/${encodeURIComponent(stage)}/rework`,
            { method: "POST", body: JSON.stringify({ instructions: instructions.trim() }) }
          );
          toast(res.message || `${stage} queued for rework.`);
          await renderDashboard(root);
        } catch (err) {
          toast(err.message, true);
        }
      })
    );
    $("dash-open-ide")?.addEventListener("click", () => navigate("ide"));
    $("dash-remove-proj")?.addEventListener("click", async () => {
      if (!window.confirm(`Remove "${ov.project.name}" from your AetherForge workspace?`)) return;
      try {
        const res = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}`, { method: "DELETE" });
        toast(res.message || "Project removed.");
        state.projectId = "";
        await loadProjects();
        navigate(state.projectId ? "dashboard" : "projects");
      } catch (err) {
        toast(err.message, true);
      }
    });
    const submitRev = async (decision) => {
      const appBtn = $("af-rev-approve");
      const rewBtn = $("af-rev-rework");
      if (appBtn?.disabled || rewBtn?.disabled) return;
      if (appBtn) appBtn.disabled = true;
      if (rewBtn) {
        rewBtn.disabled = true;
        if (decision !== "APPROVE") rewBtn.textContent = "Authorizing rework…";
      }
      if (appBtn && decision === "APPROVE") appBtn.textContent = "Approving…";
      try {
        await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/review`, {
          method: "POST",
          body: JSON.stringify({ decision, comment: ($("af-review-note")?.value || "").trim() }),
        });
        toast(decision === "APPROVE" ? "Stage approved!" : "Rework plan authorized!");
        await renderDashboard(root);
      } catch (err) {
        toast(err.message, true);
        if (appBtn) {
          appBtn.disabled = false;
          appBtn.textContent = "Approve & Continue";
        }
        if (rewBtn) {
          rewBtn.disabled = false;
          rewBtn.textContent = "Request Rework";
        }
      }
    };
    $("af-rev-approve")?.addEventListener("click", () => submitRev("APPROVE"));
    $("af-rev-rework")?.addEventListener("click", () => submitRev("REQUEST_CHANGES"));
  }

  /* =========================================================
     VIEW 03: MULTI-AGENT CHAT
     ========================================================= */
  async function renderChat(root) {
    const [ov, chatData] = await Promise.all([
      api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/overview`),
      api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/chat`),
    ]);
    state.overview = ov;
    state.chatMessages = chatData.messages || [];
    syncTopStatus(ov);

    root.innerHTML = `
      <div class="af-chat-layout">
        <aside class="glass af-chat-side">
          <div class="af-nav-divider" style="padding-left:2px">SWARM CHANNELS</div>
          ${CHANNELS.map(
            (c) => `<button class="af-channel-btn ${state.channel === c.id ? "active" : ""}" data-ch="${esc(c.id)}" type="button">${esc(c.label)}</button>`
          ).join("")}
          <div class="af-nav-divider" style="padding-left:2px;margin-top:8px">SDLC AGENTS (6)</div>
          ${ov.stages
            .map(
              (s) => `<button class="af-agent-row" data-mention="@${esc(s.bot_name)}" type="button">
                <div><strong>${esc(s.bot_name)}</strong><br/><small class="af-muted">${esc(s.stage_title)}</small></div>
                ${s.status === "APPROVED" ? '<i class="af-dot-live"></i>' : ""}
              </button>`
            )
            .join("")}
        </aside>

        <section class="glass af-chat-center">
          <div class="af-page-head-row" style="padding-bottom:10px;border-bottom:1px solid var(--line-soft)">
            <div>
              <strong># ${esc(state.channel)}</strong>
              <div class="af-muted" style="font-size:12px">Unified discussion with all 6 SDLC agents on ${esc(ov.project.name)}</div>
            </div>
            ${badgeHtml(ov.project.current_stage)}
          </div>
          <div id="af-chat-stream" class="af-chat-stream">
            ${
              state.chatMessages.length
                ? state.chatMessages
                    .map(
                      (m, idx) =>
                        `${idx > 0 ? '<div class="af-node-conn"></div>' : ""}
                        <div class="af-node-msg ${m.role === "user" ? "user" : "bot"}">
                          <div class="af-node-meta"><strong>${m.role === "user" ? (m.kind === "change_request" ? "You · Change Request" : "You") : "Orchestrator Swarm"}</strong><span>${esc(fmtTime(m.created_at))}</span></div>
                          <div style="white-space:pre-wrap">${esc(m.text)}</div>
                        </div>`
                    )
                    .join("")
                : `<div class="af-muted" style="padding:28px;text-align:center">No messages yet. Ask a status question or describe changes for the AI team to implement.</div>`
            }
          </div>
          <div id="af-chat-attach-list" class="af-chip-bar">${state.chatFiles
            .map((f, i) => `<span class="af-mini-chip">${esc(f.filename)} <button data-rm-file="${i}" type="button" style="border:0;background:none;color:#f87171;cursor:pointer">×</button></span>`)
            .join("")}</div>
          <form id="af-chat-form" class="af-chat-composer" style="margin-top:8px">
            <button id="af-chat-attach" class="af-icon-btn" type="button" title="Attach file or image">📎</button>
            <input id="af-chat-file" type="file" multiple accept="image/*,.pdf,.txt,.md,.json,.csv" class="hidden" />
            <textarea id="af-chat-input" rows="1" maxlength="8000" placeholder="Message all agents or @mention specific bot (e.g. @DevBot)…">${esc(state.chatDraft)}</textarea>
            <button class="af-btn af-btn-glass af-btn-sm" type="submit">Send</button>
            <button id="af-chat-rework" class="af-btn af-btn-gradient af-btn-sm" type="button">Request Change</button>
          </form>
          <div class="af-chip-bar">
            <button class="af-mini-chip" id="qa-rerun" type="button">⚡ Re-run build tests</button>
            <button class="af-mini-chip" id="qa-web-search" type="button">🔎 Web Research (Tavily)</button>
            <button class="af-mini-chip" id="qa-artifacts" type="button">View PRD &amp; Artifacts</button>
            <button class="af-mini-chip" id="qa-code" type="button">Inspect code</button>
          </div>
          <div id="af-search-results" class="af-stack-sm hidden" style="margin-top:8px"></div>
        </section>

        <aside class="glass af-chat-rail">
          <div class="af-nav-divider" style="padding-left:2px">LIVE ARTIFACT PREVIEW</div>
          <div class="af-mini-preview">
            ${
              ov.latest_build
                ? `<iframe sandbox="allow-scripts" src="${esc(ov.latest_build.preview_url)}" title="Live artifact preview"></iframe>`
                : `<div style="height:100%;display:flex;align-items:center;justify-content:center;color:#64748b;font-size:12px">No build yet</div>`
            }
          </div>
          <div class="glass" style="padding:12px">
            <div class="af-kpi-label">ACTIVE STAGE</div>
            <strong>${esc(ov.project.current_stage)}</strong>
            <div class="af-muted" style="font-size:12px;margin-top:4px">${
              ov.stages.find((s) => s.department === ov.project.current_stage)?.active_task ||
              "All stage tasks synchronized"
            }</div>
          </div>
          <div class="glass" style="padding:12px">
            <div class="af-kpi-label">SWARM TELEMETRY</div>
            <div style="display:grid;gap:5px;font-size:12.5px;margin-top:6px">
              <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Tokens</span><strong>${esc(ov.kpis.tokens_label)}</strong></div>
              <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Cost</span><strong>$${ov.kpis.cost_usd.toFixed(4)}</strong></div>
              <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Runtime</span><strong>${esc(ov.kpis.execution_time_label)}</strong></div>
              <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Build</span><strong>${esc(ov.latest_build?.status || "Pending")}</strong></div>
            </div>
          </div>
        </aside>
      </div>
    `;

    root.querySelectorAll("[data-ch]").forEach((b) =>
      b.addEventListener("click", () => {
        state.channel = b.dataset.ch;
        renderChat(root);
      })
    );
    root.querySelectorAll("[data-mention]").forEach((b) =>
      b.addEventListener("click", () => {
        const inp = $("af-chat-input");
        inp.value = `${b.dataset.mention} ${inp.value}`;
        state.chatDraft = inp.value;
        inp.focus();
      })
    );
    $("af-chat-input").addEventListener("input", (e) => (state.chatDraft = e.target.value));
    $("af-chat-attach").addEventListener("click", () => $("af-chat-file").click());
    $("af-chat-file").addEventListener("change", async (e) => {
      for (const file of Array.from(e.target.files || [])) {
        try {
          const buf = await file.arrayBuffer();
          const up = await api(
            `/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/chat/upload?channel=${encodeURIComponent(state.channel)}`,
            {
              method: "POST",
              headers: { "Content-Type": file.type || "application/octet-stream", "X-Filename": file.name },
              body: buf,
            }
          );
          state.chatFiles.push(up);
          toast(`Uploaded ${up.filename}`);
        } catch (err) {
          toast(err.message, true);
        }
      }
      e.target.value = "";
      renderChat(root);
    });
    root.querySelectorAll("[data-rm-file]").forEach((b) =>
      b.addEventListener("click", () => {
        state.chatFiles.splice(Number(b.dataset.rmFile), 1);
        renderChat(root);
      })
    );
    const sendChat = async (requestRework) => {
      const text = ($("af-chat-input").value || "").trim();
      if (!text && !state.chatFiles.length) return toast("Enter a message or attach a file.", true);
      const att = state.chatFiles.length
        ? `\n\nAttachments: ${state.chatFiles.map((f) => `${f.filename} (${fmtBytes(f.size_bytes)})`).join(", ")}`
        : "";
      try {
        const res = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/chat`, {
          method: "POST",
          body: JSON.stringify({ message: (text || "Shared attachment(s).") + att, request_rework: requestRework }),
        });
        state.chatDraft = "";
        state.chatFiles = [];
        toast(res.status === "REWORK_AUTHORIZED" ? "Change request dispatched to AI team!" : "Reply received.");
        await renderChat(root);
        const st = $("af-chat-stream");
        if (st) st.scrollTop = st.scrollHeight;
      } catch (err) {
        toast(err.message, true);
      }
    };
    $("af-chat-form").addEventListener("submit", (e) => {
      e.preventDefault();
      sendChat(false);
    });
    $("af-chat-rework").addEventListener("click", () => sendChat(true));
    $("qa-artifacts").addEventListener("click", () => navigate("artifacts"));
    $("qa-code").addEventListener("click", () => navigate("ide"));
    $("qa-web-search")?.addEventListener("click", async () => {
      const q = ($("af-chat-input").value || "").trim() || window.prompt("Search the web via Tavily (1 credit):");
      if (!q) return;
      const box = $("af-search-results");
      box.classList.remove("hidden");
      box.innerHTML = `<div class="af-muted" style="font-size:12px">Searching "${esc(q)}"…</div>`;
      try {
        const res = await api("/api/v1/customer/search", {
          method: "POST",
          body: JSON.stringify({ query: q, max_results: 4 }),
        });
        if (!res.results || !res.results.length) {
          box.innerHTML = `<div class="af-stream-line">${esc(res.message || "No results found.")}</div>`;
          return;
        }
        box.innerHTML = `<div class="af-kpi-label"><span>Web results via ${esc(res.provider)} (untrusted external data)</span><button type="button" class="af-link" id="close-sr">Hide</button></div>` +
          res.results.map((r) => `<div class="af-stream-line"><a class="af-link" href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">${esc(r.title)}</a><br/><small class="af-muted">${esc(r.snippet)}</small></div>`).join("");
        $("close-sr")?.addEventListener("click", () => box.classList.add("hidden"));
      } catch (err) {
        box.innerHTML = `<div class="af-error">${esc(err.message)}</div>`;
      }
    });
    $("qa-rerun").addEventListener("click", async () => {
      try {
        toast("Running isolated Docker sandbox tests…");
        const r = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/ide/test`, { method: "POST" });
        toast(`Sandbox result: ${r.status}`);
        await renderChat(root);
      } catch (err) {
        toast(err.message, true);
      }
    });
    const st = $("af-chat-stream");
    if (st) st.scrollTop = st.scrollHeight;
  }

  /* =========================================================
     VIEW 04: ARTIFACTS & CODE EXPLORER
     ========================================================= */
  async function renderArtifacts(root) {
    const data = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/artifacts`);
    if (!state.selectedArtifactId) {
      const first = data.folders.flatMap((f) => f.items)[0];
      if (first) state.selectedArtifactId = first.id;
    }
    if (state.selectedArtifactId && (!state.selectedArtifactContent || state.selectedArtifactContent._id !== state.selectedArtifactId)) {
      try {
        const c = await api(
          `/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/artifacts/content?item_id=${encodeURIComponent(state.selectedArtifactId)}`
        );
        state.selectedArtifactContent = { ...c, _id: state.selectedArtifactId };
      } catch {
        state.selectedArtifactContent = { name: "Error", content: "Could not load content.", _id: state.selectedArtifactId };
      }
    }

    const m = data.metrics;
    root.innerHTML = `
      <div class="af-page-head">
        <h1>SDLC Artifacts &amp; Technical Explorer</h1>
        <p>Immutable versioned artifacts and materialized build files generated by the 6-stage swarm.</p>
      </div>
      <div class="af-artifacts-layout">
        <aside class="glass af-tree-panel" style="overflow-y:auto;max-height:660px">
          <strong>SDLC ARTIFACTS (${data.total_items})</strong>
          ${data.folders
            .map(
              (f) => `<div class="af-folder-title">▾ ${esc(f.name)}</div>
                ${
                  f.items.length
                    ? f.items
                        .map(
                          (it) => `<button class="af-tree-item ${state.selectedArtifactId === it.id ? "active" : ""}" data-art="${esc(it.id)}" type="button">${esc(it.name)}</button>`
                        )
                        .join("")
                    : `<div class="af-muted" style="font-size:11.5px;padding-left:10px">Empty</div>`
                }`
            )
            .join("")}
        </aside>

        <section class="glass" style="padding:16px;display:flex;flex-direction:column;gap:12px;min-width:0">
          <div class="af-page-head-row">
            <div>
              <strong>${esc(state.selectedArtifactContent?.name || "System Architecture & Data Explorer")}</strong>
              <div class="af-muted" style="font-size:12px">Version ${state.selectedArtifactContent?.version || 1} · ${esc(state.selectedArtifactContent?.status || "")}</div>
            </div>
            <div class="af-seg">
              <button class="af-seg-btn ${state.artifactTab === "diagram" ? "active" : ""}" data-atab="diagram" type="button">Visual Diagram</button>
              <button class="af-seg-btn ${state.artifactTab === "code" ? "active" : ""}" data-atab="code" type="button">Content / Code</button>
            </div>
          </div>
          ${
            state.artifactTab === "diagram"
              ? `<div class="glass" style="padding:18px;background:rgba(3,7,18,.78)">
                  <svg viewBox="0 0 760 220" style="width:100%;height:auto">
                    <defs>
                      <linearGradient id="edgeG" x1="0" y1="0" x2="1" y2="0"><stop offset="0%" stop-color="#22d3ee"/><stop offset="100%" stop-color="#a78bfa"/></linearGradient>
                    </defs>
                    <g stroke="url(#edgeG)" stroke-width="2.2" fill="none" opacity="0.85">
                      <line x1="125" y1="110" x2="175" y2="110"/>
                      <line x1="295" y1="110" x2="345" y2="110"/>
                      <line x1="475" y1="110" x2="525" y2="110"/>
                      <line x1="645" y1="110" x2="680" y2="110"/>
                    </g>
                    ${[
                      ["ReqBot", "PRD & Scope", 20, "#22d3ee"],
                      ["ArchBot", "Schema & APIs", 175, "#8b5cf6"],
                      ["DevBot", "App Codebase", 345, "#22d3ee"],
                      ["TestBot", "Docker Sandbox", 525, "#34d399"],
                    ]
                      .map(
                        ([title, sub, x, col]) => `<rect x="${x}" y="68" width="120" height="84" rx="14" fill="rgba(11,18,35,0.92)" stroke="${col}" stroke-width="1.6"/>
                        <text x="${x + 60}" y="106" text-anchor="middle" fill="#f8fafc" font-size="14" font-weight="700">${title}</text>
                        <text x="${x + 60}" y="128" text-anchor="middle" fill="#94a3b8" font-size="11">${sub}</text>`
                      )
                      .join("")}
                    <circle cx="712" cy="110" r="28" fill="rgba(52,211,153,0.16)" stroke="#34d399" stroke-width="1.8"/>
                    <text x="712" y="114" text-anchor="middle" fill="#a7f3d0" font-size="11" font-weight="800">ZIP</text>
                  </svg>
                </div>`
              : `<pre class="af-code-pre">${esc(state.selectedArtifactContent?.content || "Select an artifact or file on the left to inspect its contents.")}</pre>`
          }
          <div class="af-row-gap" style="justify-content:flex-end">
            <a class="af-btn af-btn-glass" href="/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/download" download>Export Code &amp; Schema (ZIP)</a>
            <button class="af-btn af-btn-gradient" id="art-to-handover" type="button">Open Handover Portal</button>
          </div>
        </section>

        <aside class="glass af-inspector-panel">
          <strong>METRICS &amp; COMPLIANCE</strong>
          <div class="glass" style="padding:12px;display:grid;gap:7px;font-size:12.5px">
            <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Design Gate</span>${badgeHtml(m.design_status)}</div>
            <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Build Files</span><strong>${m.build_files}</strong></div>
            <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Artifact Versions</span><strong>${m.artifact_versions}</strong></div>
            <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Deterministic Errors</span><strong>${m.deterministic_errors}</strong></div>
            <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Sandbox</span>${badgeHtml(m.sandbox_status || "PENDING")}</div>
          </div>
          <strong style="margin-top:8px">GENERATION HISTORY</strong>
          <div class="af-stack-sm" style="max-height:300px;overflow-y:auto">
            ${data.history
              .map(
                (h) => `<div class="af-stream-line"><strong>${esc(h.label)}</strong><br/><small class="af-muted">${esc(h.status)} · ${esc(fmtTime(h.created_at))}</small></div>`
              )
              .join("") || '<div class="af-muted">No versions yet.</div>'}
          </div>
        </aside>
      </div>
    `;

    root.querySelectorAll("[data-art]").forEach((b) =>
      b.addEventListener("click", () => {
        state.selectedArtifactId = b.dataset.art;
        state.artifactTab = "code";
        renderArtifacts(root);
      })
    );
    root.querySelectorAll("[data-atab]").forEach((b) =>
      b.addEventListener("click", () => {
        state.artifactTab = b.dataset.atab;
        renderArtifacts(root);
      })
    );
    $("art-to-handover").addEventListener("click", () => navigate("handover"));
  }

  /* =========================================================
     VIEW 05: PREVIOUS PROJECTS ARCHIVE
     ========================================================= */
  async function renderArchive(root) {
    const data = await api(`/api/v1/customer/archive?filter_status=${encodeURIComponent(state.archiveFilter)}`);
    const k = data.kpis;
    const q = state.searchQuery.toLowerCase();
    const list = q
      ? data.projects.filter((p) => p.name.toLowerCase().includes(q) || p.current_stage.toLowerCase().includes(q))
      : data.projects;

    root.innerHTML = `
      <div class="af-page-head-row">
        <div class="af-page-head">
          <h1>Previous Projects &amp; Client Delivery Archive</h1>
          <p>Real projects persisted in PostgreSQL with live handover and build statuses.</p>
        </div>
        <div class="af-seg">
          ${[
            ["all", "All Projects"],
            ["delivered", "Delivered"],
            ["in_development", "In Development"],
            ["archived", "Archived"],
          ]
            .map(
              ([id, lbl]) => `<button class="af-seg-btn ${state.archiveFilter === id ? "active" : ""}" data-afilt="${id}" type="button">${lbl}</button>`
            )
            .join("")}
        </div>
      </div>
      <div class="af-kpi-grid-4">
        <div class="glass af-kpi-card"><div class="af-kpi-label">Total Projects</div><div class="af-kpi-val">${k.total_projects}</div><div class="af-kpi-sub">Workspace total</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Client Deliveries</div><div class="af-kpi-val">${k.delivered}</div><div class="af-kpi-sub">Release ready / handed over</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Autonomous Runtime</div><div class="af-kpi-val">${esc(k.agent_runtime_label)}</div><div class="af-kpi-sub">${k.agent_hours} agent hrs</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Avg. Delivery Time</div><div class="af-kpi-val">${esc(k.avg_delivery_label)}</div><div class="af-kpi-sub">From real timestamps</div></div>
      </div>
      <div class="af-archive-grid">
        ${
          list.length
            ? list
                .map(
                  (p) => `<article class="glass af-proj-card">
                    <div class="af-proj-card-top">
                      <div class="af-proj-thumb"><img src="${esc(STAGE_ART[p.current_stage] || STAGE_ART.REQUIREMENTS)}" alt="${esc(p.name)}" /></div>
                      <div class="af-stack-sm" style="gap:4px">
                        <strong>${esc(p.name)}</strong>
                        <div>${badgeHtml(p.status === "RELEASE_READY" ? "RELEASE_READY" : p.current_stage)}</div>
                        <small class="af-muted">${p.approved_stages}/6 stages · ${p.progress_percent}%</small>
                      </div>
                    </div>
                    <div class="af-muted" style="font-size:12px">
                      Client: ${esc(p.client_email)}<br/>
                      Build: ${p.build_id ? `<code>${esc(p.build_id)}</code> (${esc(p.build_status)})` : "Pending"}
                    </div>
                    <div class="af-proj-actions">
                      ${p.download_url ? `<a class="af-btn af-btn-glass af-btn-sm" href="${esc(p.download_url)}" download>ZIP</a>` : ""}
                      <button class="af-btn af-btn-danger af-btn-sm" data-rm-proj="${esc(p.id)}" data-rm-name="${esc(p.name)}" type="button">Remove</button>
                      <button class="af-btn af-btn-gradient af-btn-sm" data-open-proj="${esc(p.id)}" type="button">Open Workspace</button>
                    </div>
                  </article>`
                )
                .join("")
            : `<div class="glass" style="padding:28px;grid-column:1/-1;text-align:center">No projects match this filter.</div>`
        }
      </div>
    `;

    root.querySelectorAll("[data-afilt]").forEach((b) =>
      b.addEventListener("click", () => {
        state.archiveFilter = b.dataset.afilt;
        renderArchive(root);
      })
    );
    root.querySelectorAll("[data-open-proj]").forEach((b) =>
      b.addEventListener("click", async () => {
        state.projectId = b.dataset.openProj;
        $("project-select").value = state.projectId;
        navigate("dashboard");
      })
    );
    root.querySelectorAll("[data-rm-proj]").forEach((b) =>
      b.addEventListener("click", async () => {
        const name = b.dataset.rmName || "this project";
        if (!window.confirm(`Remove "${name}" from your AetherForge workspace?`)) return;
        try {
          const res = await api(`/api/v1/customer/projects/${encodeURIComponent(b.dataset.rmProj)}`, { method: "DELETE" });
          toast(res.message || "Project removed.");
          if (state.projectId === b.dataset.rmProj) state.projectId = "";
          await loadProjects();
          await renderArchive(root);
        } catch (err) {
          toast(err.message, true);
        }
      })
    );
  }

  /* =========================================================
     VIEW 06: SUBSCRIPTIONS & BILLING
     ========================================================= */
  async function renderBilling(root) {
    const data = await api("/api/v1/customer/billing");
    const sub = data.subscription;
    const u = data.usage;
    const pct = (val, lim) => (lim ? Math.min(100, Math.round((val / lim) * 100)) : 0);

    root.innerHTML = `
      <div class="af-page-head-row">
        <div class="af-page-head">
          <h1>Subscriptions &amp; Autonomous Agent Resource Management</h1>
          <p>Real token and compute usage tracked in PostgreSQL. Stripe billing is <strong>not connected</strong> (Local Mode).</p>
        </div>
        <div class="af-seg">
          <button class="af-seg-btn ${state.billingCycle === "monthly" ? "active" : ""}" data-cycle="monthly" type="button">Monthly</button>
          <button class="af-seg-btn ${state.billingCycle === "annual" ? "active" : ""}" data-cycle="annual" type="button">Annual (Save 20%)</button>
        </div>
      </div>
      <div class="af-kpi-grid-4">
        <div class="glass af-kpi-card"><div class="af-kpi-label">Current Plan</div><div class="af-kpi-val" style="font-size:19px">${esc(sub.plan_name)}</div><div class="af-kpi-sub">$${sub.price_usd}/mo · Local Mode</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label"><span>Compute Hours</span><span>${pct(u.compute_hours_used, u.compute_hours_limit)}%</span></div><div class="af-kpi-val" style="font-size:20px">${u.compute_hours_used} / ${u.compute_hours_limit}</div><div class="af-prog-track"><div class="af-prog-fill" style="width:${pct(u.compute_hours_used, u.compute_hours_limit)}%"></div></div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label"><span>Deliveries</span><span>${pct(u.deliveries_used, u.deliveries_limit)}%</span></div><div class="af-kpi-val" style="font-size:20px">${u.deliveries_used} / ${u.deliveries_limit}</div><div class="af-prog-track"><div class="af-prog-fill" style="width:${pct(u.deliveries_used, u.deliveries_limit)}%"></div></div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label"><span>Token Usage</span><span>${pct(u.tokens_used, u.tokens_limit)}%</span></div><div class="af-kpi-val" style="font-size:20px">${u.tokens_used.toLocaleString()}</div><div class="af-prog-track"><div class="af-prog-fill" style="width:${pct(u.tokens_used, u.tokens_limit)}%"></div></div></div>
      </div>
      <div class="af-pricing-grid">
        ${data.plans
          .map((p) => {
            const isCur = p.code === sub.plan_code;
            const price = state.billingCycle === "annual" ? p.annual_price_usd : p.monthly_price_usd;
            return `<article class="glass af-plan-card ${p.popular ? "popular" : ""}">
              <div><strong>${esc(p.name)}</strong> ${p.popular ? '<span class="af-badge violet">POPULAR</span>' : ""} ${isCur ? '<span class="af-badge ok">CURRENT</span>' : ""}</div>
              <div class="af-muted" style="font-size:12.5px">${esc(p.subtitle)}</div>
              <div class="af-plan-price">$${price}<span> / month</span></div>
              <ul class="af-plan-feats">${p.features.map((f) => `<li>✓ ${esc(f)}</li>`).join("")}</ul>
              <button class="af-btn ${isCur ? "af-btn-gradient" : "af-btn-glass"} af-w-full" style="margin-top:auto" data-plan="${esc(p.code)}" type="button">${isCur ? "Active Local Plan" : `Switch to ${esc(p.name)}`}</button>
            </article>`;
          })
          .join("")}
      </div>
      <section class="glass" style="padding:18px">
        <strong style="display:block;margin-bottom:10px">Recent Local Quota Records</strong>
        <table class="af-table">
          <thead><tr><th>Record #</th><th>Date</th><th>Plan</th><th>Est. Value</th><th>Status</th></tr></thead>
          <tbody>${data.invoices
            .map(
              (inv) => `<tr><td><code>${esc(inv.id)}</code></td><td>${esc(inv.date)}</td><td>${esc(inv.plan)}</td><td>${esc(inv.amount)}</td><td>${badgeHtml(inv.status)}</td></tr>`
            )
            .join("")}</tbody>
        </table>
      </section>
    `;

    root.querySelectorAll("[data-cycle]").forEach((b) =>
      b.addEventListener("click", () => {
        state.billingCycle = b.dataset.cycle;
        renderBilling(root);
      })
    );
    root.querySelectorAll("[data-plan]").forEach((b) =>
      b.addEventListener("click", async () => {
        try {
          await api("/api/v1/customer/billing/plan", {
            method: "POST",
            body: JSON.stringify({ plan_code: b.dataset.plan, billing_cycle: state.billingCycle }),
          });
          toast("Local workspace plan updated (no payment charged).");
          await renderBilling(root);
        } catch (err) {
          toast(err.message, true);
        }
      })
    );
  }

  /* =========================================================
     VIEW 07: SWARM CONFIGURATION & PROMPT LAB
     ========================================================= */
  async function renderSwarm(root) {
    const data = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/swarm-config`);
    if (!state.swarmDraft) {
      state.swarmDraft = {};
      data.bots.forEach((b) => (state.swarmDraft[b.bot_code] = { ...b, permissions: { ...b.permissions } }));
    }
    const cur = state.swarmDraft[state.selectedBot] || data.bots[0];

    root.innerHTML = `
      <div class="af-page-head-row">
        <div class="af-page-head">
          <h1>Advanced Swarm Configuration &amp; Prompt Engineering Lab</h1>
          <p>Tune bot temperatures, autonomy, system prompts, HITL gates, and RAG documents (persisted per project).</p>
        </div>
        <button id="sw-save" class="af-btn af-btn-gradient" type="button">Save Configuration</button>
      </div>
      <div class="glass af-kpi-strip" style="grid-template-columns:repeat(4,1fr)">
        <div><div class="af-kpi-label">Total Agents</div><strong>6 Logical Bots</strong></div>
        <div><div class="af-kpi-label">Topology</div><strong>Hierarchical Orchestrator</strong></div>
        <div><div class="af-kpi-label">Active Model</div><strong>${esc(data.active_model)}</strong></div>
        <div><div class="af-kpi-label">RAG Knowledge Base</div><strong>${data.rag_documents.length} Documents</strong></div>
      </div>
      <div class="af-swarm-grid">
        <section class="glass" style="padding:18px">
          <div class="af-bot-tabs">
            ${data.bots
              .map(
                (b) => `<button class="af-bot-tab ${state.selectedBot === b.bot_code ? "active" : ""}" data-bot="${esc(b.bot_code)}" type="button">${esc(b.name)}</button>`
              )
              .join("")}
          </div>
          <div class="af-stack">
            <div><strong>${esc(cur.name)} Configuration</strong> · <span class="af-muted">${esc(cur.subtitle)}</span></div>
            <label class="af-field"><span>Model Name</span><input id="sw-model" type="text" value="${esc(cur.model_name)}" /></label>
            <label class="af-field"><span>Temperature: <strong id="sw-temp-val">${Number(cur.temperature).toFixed(2)}</strong></span><input id="sw-temp" class="af-slider" type="range" min="0" max="1.2" step="0.05" value="${cur.temperature}" /></label>
            <label class="af-field"><span>Autonomy Level: <strong id="sw-auto-val">${cur.autonomy_level}%</strong></span><input id="sw-auto" class="af-slider" type="range" min="0" max="100" step="5" value="${cur.autonomy_level}" /></label>
            <label class="af-field"><span>System Prompt Editor</span><textarea id="sw-prompt" rows="6">${esc(cur.system_prompt)}</textarea></label>
            <div class="af-form-grid" style="margin:0">
              ${[
                ["allow_file_mod", "Allow File Modification"],
                ["allow_db_migration", "Database Migration Execution"],
                ["allow_api_integration", "Third-Party API Integration"],
                ["allow_debugging", "Interactive Debugging"],
              ]
                .map(
                  ([k, lbl]) => `<label class="af-check"><input type="checkbox" data-perm="${k}" ${cur.permissions?.[k] ? "checked" : ""} /><span>${lbl}</span></label>`
                )
                .join("")}
            </div>
          </div>
        </section>

        <section class="af-stack">
          <div class="glass" style="padding:18px;display:flex;flex-direction:column;gap:10px">
            <strong>RAG Knowledge Base &amp; Brand Ingestion</strong>
            <div class="af-stack-sm" style="max-height:170px;overflow-y:auto">
              ${
                data.rag_documents.length
                  ? data.rag_documents
                      .map(
                        (d) => `<div class="af-toggle-row"><span><strong>${esc(d.filename)}</strong><br/><small class="af-muted">${fmtBytes(d.size_bytes)} · ${d.word_count} words</small></span>${badgeHtml(d.status)}</div>`
                      )
                      .join("")
                  : `<div class="af-muted" style="font-size:12.5px">No RAG documents uploaded yet.</div>`
              }
            </div>
            <button id="rag-upload-btn" class="af-btn af-btn-glass" type="button">＋ Ingest PDF / TXT / MD Document (OCR)</button>
            <input id="rag-file-input" type="file" accept=".pdf,.txt,.md,.json" class="hidden" />
          </div>
          <div class="glass" style="padding:18px;display:flex;flex-direction:column;gap:8px">
            <strong>Human-in-the-Loop Verification Gates</strong>
            ${data.bots
              .filter((b) => ["reqbot", "archbot", "devbot", "deliverbot"].includes(b.bot_code))
              .map(
                (b) => `<label class="af-toggle-row">
                  <span><strong>${esc(b.stage_num)}. ${esc(b.stage_title)}</strong><br/><small class="af-muted">${b.bot_code === "deliverbot" ? "Mandatory per security policy" : "Require manual sign-off"}</small></span>
                  <input type="checkbox" data-hitl="${esc(b.bot_code)}" ${b.bot_code === "deliverbot" ? "checked disabled" : state.swarmDraft[b.bot_code]?.hitl_gate_enabled ? "checked" : ""} />
                </label>`
              )
              .join("")}
          </div>
        </section>
      </div>
    `;

    root.querySelectorAll("[data-bot]").forEach((b) =>
      b.addEventListener("click", () => {
        state.selectedBot = b.dataset.bot;
        renderSwarm(root);
      })
    );
    $("sw-model").addEventListener("input", (e) => (state.swarmDraft[state.selectedBot].model_name = e.target.value));
    $("sw-temp").addEventListener("input", (e) => {
      state.swarmDraft[state.selectedBot].temperature = Number(e.target.value);
      $("sw-temp-val").textContent = Number(e.target.value).toFixed(2);
    });
    $("sw-auto").addEventListener("input", (e) => {
      state.swarmDraft[state.selectedBot].autonomy_level = Number(e.target.value);
      $("sw-auto-val").textContent = `${e.target.value}%`;
    });
    $("sw-prompt").addEventListener("input", (e) => (state.swarmDraft[state.selectedBot].system_prompt = e.target.value));
    root.querySelectorAll("[data-perm]").forEach((cb) =>
      cb.addEventListener("change", (e) => (state.swarmDraft[state.selectedBot].permissions[cb.dataset.perm] = e.target.checked))
    );
    root.querySelectorAll("[data-hitl]").forEach((cb) =>
      cb.addEventListener("change", (e) => (state.swarmDraft[cb.dataset.hitl].hitl_gate_enabled = e.target.checked))
    );
    $("sw-save").addEventListener("click", async () => {
      const bots = {};
      Object.entries(state.swarmDraft).forEach(([k, v]) => {
        bots[k] = {
          model_name: v.model_name,
          temperature: v.temperature,
          autonomy_level: v.autonomy_level,
          system_prompt: v.system_prompt,
          permissions: v.permissions,
          hitl_gate_enabled: v.hitl_gate_enabled,
        };
      });
      try {
        await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/swarm-config`, {
          method: "PUT",
          body: JSON.stringify({ bots }),
        });
        toast("Swarm configuration saved to PostgreSQL.");
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("rag-upload-btn").addEventListener("click", () => $("rag-file-input").click());
    $("rag-file-input").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        const buf = await file.arrayBuffer();
        const doc = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/rag`, {
          method: "POST",
          headers: { "Content-Type": file.type || "text/plain", "X-Filename": file.name },
          body: buf,
        });
        toast(`Ingested ${doc.filename} (${doc.word_count} words)`);
        await renderSwarm(root);
      } catch (err) {
        toast(err.message, true);
      }
      e.target.value = "";
    });
  }

  /* =========================================================
     VIEW 08: OBSERVABILITY & TELEMETRY
     ========================================================= */
  async function renderObservability(root) {
    const data = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/observability`);
    const k = data.kpis;
    const sc = data.scorecard;
    const maxSec = Math.max(1, ...data.stage_timeline.map((s) => s.duration_seconds || 0));

    root.innerHTML = `
      <div class="af-page-head">
        <h1>Swarm Observability &amp; Autonomous Telemetry Dashboard</h1>
        <p>Live agent execution metrics computed directly from PostgreSQL <code>agent_runs</code>, <code>task_attempts</code>, and <code>validation_runs</code>.</p>
      </div>
      <div class="af-kpi-grid-4">
        <div class="glass af-kpi-card"><div class="af-kpi-label">Swarm Efficiency</div><div class="af-kpi-val">${k.autonomy_rate}%</div><div class="af-kpi-sub">${k.total_runs} total runs</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Token Cost Analytics</div><div class="af-kpi-val">$${k.total_cost_usd.toFixed(4)}</div><div class="af-kpi-sub">${esc(k.tokens_label)} tokens · $${k.avg_cost_per_1k}/1k</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Rework / Self-Heal</div><div class="af-kpi-val">${k.rework_closed} / ${k.rework_total}</div><div class="af-kpi-sub">${k.dependencies_count} task dependencies</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Cumulative Latency</div><div class="af-kpi-val">${esc(k.mttd_label)}</div><div class="af-kpi-sub">Across 6 SDLC stages</div></div>
      </div>
      <div class="af-obs-grid">
        <section class="glass" style="padding:18px;display:flex;flex-direction:column;gap:12px">
          <strong>Agent Runtime Timeline &amp; Latency per SDLC Stage</strong>
          ${data.stage_timeline
            .map(
              (s) => `<div>
                <div class="af-kpi-label"><span>${esc(s.stage_num)}. ${esc(s.bot_name)} (${esc(s.status)})</span><strong>${esc(s.duration_label)} · ${s.runs_count} runs</strong></div>
                <div class="af-prog-track"><div class="af-prog-fill" style="width:${Math.max(4, Math.round((s.duration_seconds / maxSec) * 100))}%"></div></div>
              </div>`
            )
            .join("")}
        </section>
        <section class="glass" style="padding:18px;display:flex;flex-direction:column;gap:12px">
          <strong>Code Quality &amp; Security Scorecard</strong>
          <div class="af-row-gap" style="gap:18px">
            <div class="af-gauge" style="--pct:${sc.quality_score}"><strong>${sc.quality_score}</strong><span>Grade ${esc(sc.grade)}</span></div>
            <div class="af-stack-sm" style="flex:1;font-size:12.5px">
              <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Deterministic Fails</span><strong>${sc.deterministic_fails}</strong></div>
              <div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">Semantic Reviews</span><strong>${sc.semantic_reviews}</strong></div>
              ${sc.sandbox_checks.map((c) => `<div class="af-row-gap" style="justify-content:space-between"><span class="af-muted">${esc(c.name)}</span>${badgeHtml(c.status)}</div>`).join("")}
            </div>
          </div>
        </section>
      </div>
      <section class="glass" style="padding:18px">
        <strong style="display:block;margin-bottom:10px">Live Execution Traces &amp; Task Attempts</strong>
        <div class="af-stream-list" style="max-height:260px">
          ${data.traces.length ? data.traces.map((t) => `<div class="af-stream-line"><span style="color:#67e8f9">[${esc(fmtTime(t.time))}]</span> ${badgeHtml(t.status)} ${esc(t.message)}</div>`).join("") : '<div class="af-muted">No attempts yet.</div>'}
        </div>
      </section>
    `;
  }

  /* =========================================================
     VIEW 09: SANDBOX IDE (DevBot & TestBot)
     ========================================================= */
  async function renderIde(root) {
    const data = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/ide/files`);
    if (!data.build_id) {
      root.innerHTML = `<div class="glass" style="padding:32px;text-align:center"><h2>No Build Exported Yet</h2><p class="af-muted">Once Development completes, generated files and isolated Docker testing appear here.</p></div>`;
      return;
    }
    if (!state.selectedIdePath && data.files.length) {
      state.selectedIdePath = data.files[0].path;
    }
    if (state.selectedIdePath && (!state.ideFileContent || state.ideFileContent.path !== state.selectedIdePath)) {
      state.ideFileContent = await api(
        `/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/ide/file?path=${encodeURIComponent(state.selectedIdePath)}`
      );
    }

    const termOut = (data.checks || [])
      .map(
        (c) => `[${String(c.status).toUpperCase()}] ${c.name} (${c.duration_ms ?? 0}ms)\n${c.detail || ""}${c.stdout ? "\n" + c.stdout.trim() : ""}${c.stderr ? "\nstderr: " + c.stderr.trim() : ""}`
      )
      .join("\n\n");

    root.innerHTML = `
      <div class="af-page-head-row">
        <div class="af-page-head">
          <h1>Sandbox IDE · Build <code>${esc(data.build_id.slice(0, 8))}</code></h1>
          <p>Read-only code viewer. Tests execute strictly inside our networkless, read-only Docker sandbox.</p>
        </div>
        <div class="af-row-gap">
          <button id="ide-run-tests" class="af-btn af-btn-gradient" type="button">▷ Run Tests (TestBot)</button>
          <button id="ide-fullscreen" class="af-btn af-btn-glass" type="button">Full Screen Preview</button>
          <a class="af-btn af-btn-glass" href="${esc(data.download_url)}" download>Download ZIP</a>
        </div>
      </div>
      <div class="af-ide-layout">
        <aside class="glass af-tree-panel">
          <strong>FILE EXPLORER</strong>
          <div class="af-stack-sm" style="max-height:460px;overflow-y:auto">
            ${data.files
              .map(
                (f) => `<button class="af-tree-item ${state.selectedIdePath === f.path ? "active" : ""}" data-ide-file="${esc(f.path)}" type="button">${esc(f.path)} <small class="af-muted">(${fmtBytes(f.bytes)})</small></button>`
              )
              .join("")}
          </div>
        </aside>

        <section class="af-ide-center">
          <div class="glass" style="padding:12px">
            <div class="af-page-head-row" style="margin-bottom:8px">
              <strong>${esc(state.selectedIdePath)}</strong>
              ${badgeHtml(data.status)}
            </div>
            <pre class="af-code-pre">${esc(state.ideFileContent?.content || "")}</pre>
          </div>
          <div class="glass" style="padding:12px">
            <strong style="display:block;margin-bottom:6px">Terminal · Docker Sandbox Runner</strong>
            <pre class="af-terminal-pre">${esc(termOut || "No sandbox output recorded yet. Click 'Run Tests (TestBot)' above.")}</pre>
          </div>
        </section>

        <aside class="glass" style="padding:12px;display:flex;flex-direction:column;gap:10px">
          <div class="af-page-head-row">
            <strong>Live Preview (Sandboxed)</strong>
            <div class="af-seg">
              <button class="af-seg-btn ${state.ideViewport === "100%" ? "active" : ""}" data-ivp="100%" type="button">D</button>
              <button class="af-seg-btn ${state.ideViewport === "390px" ? "active" : ""}" data-ivp="390px" type="button">M</button>
            </div>
          </div>
          <div style="display:flex;justify-content:center;background:#02050c;border-radius:10px;overflow:hidden">
            <iframe class="af-ide-preview-frame" style="width:${esc(state.ideViewport)}" sandbox="allow-scripts" src="${esc(data.preview_url)}" title="IDE Live Preview"></iframe>
          </div>
          <div class="glass" style="padding:10px;display:grid;gap:6px;font-size:12px">
            <strong>QA &amp; Compliance Audit (TestBot)</strong>
            ${(data.checks || []).map((c) => `<div class="af-row-gap" style="justify-content:space-between"><span>${esc(c.name)}</span>${badgeHtml(c.status)}</div>`).join("")}
          </div>
        </aside>
      </div>
    `;

    root.querySelectorAll("[data-ide-file]").forEach((b) =>
      b.addEventListener("click", () => {
        state.selectedIdePath = b.dataset.ideFile;
        renderIde(root);
      })
    );
    root.querySelectorAll("[data-ivp]").forEach((b) =>
      b.addEventListener("click", () => {
        state.ideViewport = b.dataset.ivp;
        renderIde(root);
      })
    );
    $("ide-fullscreen").addEventListener("click", () => openPreviewModal(data));
    $("ide-run-tests").addEventListener("click", async () => {
      try {
        $("ide-run-tests").disabled = true;
        toast("Running tests inside isolated Docker sandbox…");
        const r = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/ide/test`, { method: "POST" });
        toast(`Sandbox finished: ${r.status} (${r.execution_mode})`);
        await renderIde(root);
      } catch (err) {
        toast(err.message, true);
      }
    });
  }

  /* =========================================================
     VIEW 10: WHITE-LABEL CLIENT HANDOVER PORTAL
     ========================================================= */
  async function renderHandover(root) {
    const h = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/handover`);
    const doneCnt = (h.checklist || []).filter((i) => i.done).length;
    const totalCnt = (h.checklist || []).length || 1;

    root.innerHTML = `
      <div class="af-page-head-row">
        <div class="af-page-head">
          <h1>White-Label Client Handover Portal</h1>
          <p>Brand and configure the client handover view. Ownership transfer enforces explicit human approval.</p>
        </div>
        <button id="ho-save" class="af-btn af-btn-gradient" type="button">Save Branding</button>
      </div>
      <div class="glass af-kpi-strip" style="grid-template-columns:repeat(4,1fr)">
        <div><div class="af-kpi-label">Handover Status</div>${badgeHtml(h.handover_status)}</div>
        <div><div class="af-kpi-label">Checklist</div><strong>${doneCnt} / ${totalCnt} Complete</strong></div>
        <div><div class="af-kpi-label">Project Status</div>${badgeHtml(h.project_status)}</div>
        <div><div class="af-kpi-label">Collaborators</div><strong>${h.invited_emails.length} Invited</strong></div>
      </div>
      <div class="af-handover-grid">
        <section class="glass" style="padding:18px;display:flex;flex-direction:column;gap:10px">
          <strong>Agency Branding &amp; Settings</strong>
          <label class="af-field"><span>Portal Title</span><input id="ho-title" type="text" value="${esc(h.portal_title)}" /></label>
          <label class="af-field"><span>Custom Domain (display only)</span><input id="ho-domain" type="text" value="${esc(h.custom_domain)}" placeholder="client.example.com" /></label>
          <div class="af-form-grid" style="margin:0">
            <label class="af-field"><span>Primary Color</span><input id="ho-c1" type="color" value="${esc(h.primary_color || "#22d3ee")}" /></label>
            <label class="af-field"><span>Accent Color</span><input id="ho-c2" type="color" value="${esc(h.accent_color || "#8b5cf6")}" /></label>
          </div>
          <label class="af-field"><span>Typography</span><input id="ho-font" type="text" value="${esc(h.typography)}" /></label>
          <label class="af-check"><input id="ho-cms" type="checkbox" ${h.allow_cms_edit ? "checked" : ""} /><span>Allow Client to edit text/CMS</span></label>
          <label class="af-check"><input id="ho-art" type="checkbox" ${h.allow_view_artifacts ? "checked" : ""} /><span>Allow Client to view SDLC artifacts</span></label>
          <label class="af-check"><input id="ho-fb" type="checkbox" ${h.allow_feedback ? "checked" : ""} /><span>Enable Client feedback annotations</span></label>
          <div class="af-row-gap">
            <input id="ho-inv-email" type="email" placeholder="client@company.com" style="flex:1;padding:8px 10px;border-radius:9px;border:1px solid var(--line);background:rgba(4,8,18,.8);color:#fff" />
            <button id="ho-inv-btn" class="af-btn af-btn-glass af-btn-sm" type="button">Invite</button>
          </div>
          <div class="af-chip-bar">${h.invited_emails.map((em) => `<span class="af-mini-chip">${esc(em)}</span>`).join("")}</div>
        </section>

        <section class="glass" style="padding:18px;display:flex;flex-direction:column;gap:12px">
          <strong>Interactive Client Portal Live Preview</strong>
          <div class="af-wl-preview" style="border-color:${esc(h.primary_color)}">
            <div style="padding:14px;border-radius:10px;background:linear-gradient(95deg,${esc(h.primary_color)}33,${esc(h.accent_color)}33);margin-bottom:12px">
              <strong style="font-size:17px">${esc(h.portal_title)}</strong>
              <div class="af-muted" style="font-size:12px">${esc(h.custom_domain || "Local Staging Preview")}</div>
            </div>
            <div class="af-form-grid" style="margin:0 0 12px">
              <a class="af-btn af-btn-glass af-btn-sm" href="${esc(h.portal_url)}" target="_blank" rel="noopener">Open Preview</a>
              <a class="af-btn af-btn-gradient af-btn-sm" href="/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/download" download>Download ZIP</a>
            </div>
            <div class="af-stack-sm">${(h.checklist || []).map((i) => `<div style="font-size:12.5px">${i.done ? "✓" : "○"} ${esc(i.label)}</div>`).join("")}</div>
          </div>
        </section>

        <section class="glass" style="padding:18px;display:flex;flex-direction:column;gap:10px">
          <strong>DeliverBot Handover Checklist</strong>
          ${(h.checklist || [])
            .map(
              (item, idx) => `<label class="af-toggle-row"><span>${esc(item.label)}</span><input type="checkbox" data-ho-chk="${idx}" ${item.done ? "checked" : ""} /></label>`
            )
            .join("")}
          <div class="glass" style="padding:14px;margin-top:8px;border-color:rgba(167,139,250,0.48)">
            <strong>Complete Handover Transfer</strong>
            <p class="af-muted" style="font-size:12px;margin:6px 0 10px">Queues a <code>PRODUCTION_DEPLOYMENT</code> approval gate requiring explicit human administrator sign-off.</p>
            <button id="ho-transfer" class="af-btn af-btn-gradient af-w-full" type="button">Request Ownership Transfer</button>
          </div>
        </section>
      </div>
    `;

    $("ho-save").addEventListener("click", async () => {
      const checklist = (h.checklist || []).map((it, idx) => ({
        ...it,
        done: Boolean(root.querySelector(`[data-ho-chk="${idx}"]`)?.checked),
      }));
      try {
        await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/handover`, {
          method: "PUT",
          body: JSON.stringify({
            portal_title: $("ho-title").value,
            custom_domain: $("ho-domain").value,
            primary_color: $("ho-c1").value,
            accent_color: $("ho-c2").value,
            typography: $("ho-font").value,
            logo_label: h.logo_label,
            allow_cms_edit: $("ho-cms").checked,
            allow_view_artifacts: $("ho-art").checked,
            allow_feedback: $("ho-fb").checked,
            allow_billing_transfer: h.allow_billing_transfer,
            checklist,
          }),
        });
        toast("Handover branding saved.");
        await renderHandover(root);
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("ho-inv-btn").addEventListener("click", async () => {
      const email = ($("ho-inv-email").value || "").trim();
      if (!email) return;
      try {
        await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/handover/invite`, {
          method: "POST",
          body: JSON.stringify({ email }),
        });
        toast(`Invited ${email}`);
        await renderHandover(root);
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("ho-transfer").addEventListener("click", async () => {
      try {
        const res = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/handover/transfer`, {
          method: "POST",
        });
        toast(res.message);
        await renderHandover(root);
      } catch (err) {
        toast(err.message, true);
      }
    });
  }

  /* =========================================================
     VIEW 11: MY PROFILE & ACCOUNT SETTINGS
     ========================================================= */
  async function renderProfile(root) {
    const data = await api("/api/v1/customer/profile");
    const p = data.profile;
    const st = data.stats;
    const name = p.full_name || p.email.split("@")[0];
    const initial = (name[0] || "U").toUpperCase();
    const joined = p.created_at ? new Date(p.created_at).toLocaleDateString() : "—";

    root.innerHTML = `
      <div class="af-page-head">
        <h1>My Profile &amp; Account Settings</h1>
        <p>Manage your workspace identity, email verification, and account security.</p>
      </div>
      <div class="af-kpi-grid-4">
        <div class="glass af-kpi-card"><div class="af-kpi-label">Total Projects</div><div class="af-kpi-val">${st.total_projects}</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Delivered</div><div class="af-kpi-val">${st.delivered_projects}</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Active Pipelines</div><div class="af-kpi-val">${st.active_projects}</div></div>
        <div class="glass af-kpi-card"><div class="af-kpi-label">Total Tokens Used</div><div class="af-kpi-val">${st.total_tokens.toLocaleString()}</div></div>
      </div>
      <div class="af-profile-layout">
        <aside class="glass af-profile-hero-card">
          <div class="af-avatar-xl">${esc(initial)}</div>
          <strong style="font-size:20px">${esc(name)}</strong>
          <span class="af-muted" style="font-size:13.5px">${esc(p.email)}</span>
          <div class="af-row-gap af-wrap" style="justify-content:center;margin-top:4px">
            ${p.email_verified ? '<span class="af-badge ok">Email Verified</span>' : '<span class="af-badge warn">Email Unverified</span>'}
            <span class="af-badge violet">${esc(p.plan_code.toUpperCase())} PLAN</span>
          </div>
          <div class="af-muted" style="font-size:12px;margin-top:8px">Member since ${esc(joined)}<br/>Company: ${esc(p.company_name || "Not set")}</div>
          <button id="prof-logout-btn" class="af-btn af-btn-danger af-w-full" style="margin-top:12px" type="button">Sign Out</button>
        </aside>

        <section class="glass af-profile-form-card">
          <strong style="font-size:16px">Personal &amp; Workspace Details</strong>
          <form id="prof-form" class="af-stack">
            <div class="af-form-grid" style="margin:0">
              <label class="af-field"><span>Full Name</span><input id="pf-name" type="text" maxlength="160" value="${esc(p.full_name)}" placeholder="Your full name" /></label>
              <label class="af-field"><span>Email Address</span><input type="email" value="${esc(p.email)}" disabled /></label>
              <label class="af-field"><span>Company / Workspace</span><input id="pf-company" type="text" maxlength="200" value="${esc(p.company_name)}" placeholder="Your company or brand" /></label>
              <label class="af-field"><span>Role</span><input id="pf-role" type="text" maxlength="80" value="${esc(p.role)}" placeholder="Founder / Product Owner" /></label>
            </div>
            <div><button id="pf-save" class="af-btn af-btn-gradient" type="submit">Save Profile Changes</button></div>
          </form>

          <strong style="font-size:16px;margin-top:8px">Security &amp; Verification</strong>
          <div class="af-security-row">
            <div>
              <strong>Email Verification</strong>
              <div class="af-muted" style="font-size:12.5px">${p.email_verified ? "Your email address is verified." : "Verify your email to confirm account ownership."}</div>
            </div>
            ${
              p.email_verified
                ? '<span class="af-badge ok">Verified</span>'
                : '<button id="pf-verify-btn" class="af-btn af-btn-glass af-btn-sm" type="button">Verify Email</button>'
            }
          </div>
          <div class="af-security-row">
            <div>
              <strong>Password &amp; Recovery</strong>
              <div class="af-muted" style="font-size:12.5px">Passwords are stored securely using salted hashes.</div>
            </div>
            <button id="pf-reset-btn" class="af-btn af-btn-glass af-btn-sm" type="button">Send Password Reset Token</button>
          </div>
          <div class="af-security-row">
            <div>
              <strong>Emergency Stop</strong>
              <div class="af-muted" style="font-size:12.5px">Pause all active pipeline runs immediately if needed.</div>
            </div>
            <button id="pf-stop-btn" class="af-btn af-btn-danger af-btn-sm" type="button">Stop Pipeline</button>
          </div>
        </section>
      </div>
    `;

    $("prof-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/v1/customer/profile", {
          method: "PUT",
          body: JSON.stringify({
            full_name: $("pf-name").value.trim(),
            company_name: $("pf-company").value.trim(),
            role: $("pf-role").value.trim(),
          }),
        });
        syncCustomerIdentity(res.customer);
        toast("Profile updated!");
        await renderProfile(root);
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("pf-verify-btn")?.addEventListener("click", async () => {
      try {
        await api("/api/v1/customer/auth/verify-email/request", { method: "POST" });
        const token = window.prompt("A verification token was sent to your email. Paste it here:");
        if (!token) return;
        await api("/api/v1/customer/auth/verify-email/confirm", {
          method: "POST",
          body: JSON.stringify({ token: token.trim() }),
        });
        toast("Email verified!");
        await renderProfile(root);
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("pf-reset-btn").addEventListener("click", async () => {
      try {
        await api("/api/v1/customer/auth/password-reset/request", {
          method: "POST",
          body: JSON.stringify({ email: p.email }),
        });
        toast("Password reset token requested (check server email/log).");
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("pf-stop-btn").addEventListener("click", async () => {
      if (!state.projectId) return toast("Select a project first.", true);
      try {
        await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/pipeline/stop`, {
          method: "POST",
        });
        toast("Emergency stop activated.");
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("prof-logout-btn").addEventListener("click", () => $("btn-logout").click());
  }

  /* =========================================================
     MODALS & GLOBAL CONTROLS
     ========================================================= */
  function openPreviewModal(build) {
    if (!build || !build.preview_url) return toast("No build available to preview yet.", true);
    $("preview-modal-iframe").src = build.preview_url;
    $("preview-modal-iframe").style.width = "100%";
    $("preview-dl-link").href = build.download_url || `/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/download`;
    $("preview-modal").showModal();
  }

  function wireGlobalEvents() {
    // Auth
    $("auth-tab-register").addEventListener("click", () => setAuthMode("register"));
    $("auth-tab-login").addEventListener("click", () => setAuthMode("login"));
    $("auth-switch-btn").addEventListener("click", () =>
      setAuthMode(state.authMode === "register" ? "login" : "register")
    );
    document.querySelectorAll(".af-pw-eye").forEach((b) =>
      b.addEventListener("click", () => {
        const inp = $(b.dataset.target);
        inp.type = inp.type === "password" ? "text" : "password";
      })
    );
    $("oauth-github").addEventListener("click", () => toast("GitHub OAuth requires external OAuth credentials.", true));
    $("oauth-google").addEventListener("click", () => toast("Google OAuth requires external OAuth credentials.", true));
    $("auth-reset-btn").addEventListener("click", () => $("auth-reset-box").classList.toggle("hidden"));
    $("reset-toggle-confirm").addEventListener("click", () => $("reset-confirm-fields").classList.toggle("hidden"));
    $("reset-send").addEventListener("click", async () => {
      try {
        await api("/api/v1/customer/auth/password-reset/request", {
          method: "POST",
          body: JSON.stringify({ email: $("reset-email").value.trim() }),
        });
        toast("If that email exists, a reset token was sent.");
        $("reset-confirm-fields").classList.remove("hidden");
      } catch (e) {
        toast(e.message, true);
      }
    });
    $("reset-apply").addEventListener("click", async () => {
      try {
        await api("/api/v1/customer/auth/password-reset/confirm", {
          method: "POST",
          body: JSON.stringify({ token: $("reset-token").value.trim(), new_password: $("reset-new-pw").value }),
        });
        toast("Password updated! Sign in now.");
        $("auth-reset-box").classList.add("hidden");
      } catch (e) {
        toast(e.message, true);
      }
    });
    $("auth-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("auth-error").classList.add("hidden");
      $("auth-submit").disabled = true;
      try {
        if (state.authMode === "register") {
          const res = await api("/api/v1/customer/auth/register", {
            method: "POST",
            body: JSON.stringify({
              email: $("auth-email-reg").value.trim(),
              password: $("auth-pw-reg").value,
              full_name: $("auth-name").value.trim(),
              company_name: $("auth-company").value.trim(),
              role: $("auth-role").value,
              objective: $("auth-objective").value.trim() || null,
            }),
          });
          await enterWorkspace(res.customer, res.project_id || "");
        } else {
          const res = await api("/api/v1/customer/auth/login", {
            method: "POST",
            body: JSON.stringify({
              email: $("auth-email-login").value.trim(),
              password: $("auth-pw-login").value,
            }),
          });
          await enterWorkspace(res.customer);
        }
      } catch (err) {
        $("auth-error").textContent = err.message;
        $("auth-error").classList.remove("hidden");
      } finally {
        $("auth-submit").disabled = false;
      }
    });

    // Shell nav
    $("sidebar-toggle").addEventListener("click", () => $("af-sidebar").classList.toggle("collapsed"));
    document.querySelectorAll(".af-nav-item").forEach((b) =>
      b.addEventListener("click", () => navigate(b.dataset.view))
    );
    $("project-select").addEventListener("change", (e) => {
      state.projectId = e.target.value;
      state.swarmDraft = null;
      state.selectedArtifactId = "";
      state.selectedArtifactContent = null;
      state.selectedIdePath = "";
      state.ideFileContent = null;
      renderCurrentView(false);
    });
    $("btn-logout").addEventListener("click", async () => {
      try {
        await api("/api/v1/customer/auth/logout", { method: "POST" });
      } catch {}
      clearInterval(state.pollTimer);
      state.customer = null;
      state.projectId = "";
      $("app-shell").classList.add("hidden");
      $("auth-screen").classList.remove("hidden");
    });
    $("btn-new-project").addEventListener("click", () => $("new-project-modal").showModal());
    $("np-close").addEventListener("click", () => $("new-project-modal").close());
    $("np-cancel").addEventListener("click", () => $("new-project-modal").close());
    $("np-reqs").addEventListener("input", () => {
      const words = ($("np-reqs").value.trim().match(/\S+/g) || []).length;
      $("np-word-count").textContent = `${words.toLocaleString()} / 40,000 words`;
    });
    $("np-attach").addEventListener("click", () => $("np-file").click());
    $("np-file").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      if (file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf")) {
        $("np-file-label").textContent = "Extracting PDF + OCR…";
        try {
          const resp = await fetch("/api/v1/customer/extract-pdf", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/pdf", "X-Filename": encodeURIComponent(file.name) },
            body: file,
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "PDF extraction failed");
          $("np-reqs").value = data.text || "";
          $("np-word-count").textContent = `${(data.word_count || 0).toLocaleString()} / 40,000 words`;
          $("np-file-label").textContent = `${file.name} (${data.page_count}p extracted)`;
        } catch (err) {
          toast(err.message, true);
          $("np-file-label").textContent = "";
        }
      } else {
        $("np-reqs").value = await file.text();
        $("np-file-label").textContent = file.name;
      }
      e.target.value = "";
    });
    $("new-project-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/v1/customer/projects", {
          method: "POST",
          body: JSON.stringify({ name: $("np-name").value.trim(), requirements: $("np-reqs").value.trim() }),
        });
        $("new-project-modal").close();
        $("np-name").value = "";
        $("np-reqs").value = "";
        $("np-file-label").textContent = "";
        toast("Project created! 6-agent swarm queued.");
        await loadProjects(res.tracking_code);
        navigate("dashboard");
      } catch (err) {
        toast(err.message, true);
      }
    });

    // Topbar actions
    $("btn-live-logs").addEventListener("click", async () => {
      if (!state.projectId) return;
      $("logs-modal").showModal();
      $("logs-body").textContent = "Loading…";
      try {
        const ov = await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/overview`);
        $("logs-body").textContent =
          (ov.activity_stream || [])
            .map((e) => `[${e.created_at || ""}] ${e.action} (${e.decision}): ${e.message}`)
            .join("\n") || "No audit events recorded yet.";
      } catch (err) {
        $("logs-body").textContent = err.message;
      }
    });
    $("logs-close").addEventListener("click", () => $("logs-modal").close());
    $("btn-stop-pipeline")?.addEventListener("click", async () => {
      if (!state.projectId) return;
      try {
        await api(`/api/v1/customer/projects/${encodeURIComponent(state.projectId)}/pipeline/stop`, { method: "POST" });
        toast("Emergency stop activated.");
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("btn-profile-menu")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const dd = $("profile-dropdown");
      const open = dd.classList.toggle("hidden") === false;
      $("btn-profile-menu").setAttribute("aria-expanded", open ? "true" : "false");
    });
    document.querySelectorAll("[data-pd-go]").forEach((b) =>
      b.addEventListener("click", () => {
        $("profile-dropdown").classList.add("hidden");
        navigate(b.dataset.pdGo);
      })
    );
    $("sf-profile-card")?.addEventListener("click", () => navigate("profile"));
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".af-profile-menu-wrap")) {
        $("profile-dropdown")?.classList.add("hidden");
      }
    });
    $("btn-preview-site")?.addEventListener("click", () => openPreviewModal(state.overview?.latest_build));
    $("btn-deliver-client").addEventListener("click", () => navigate("handover"));
    $("preview-close").addEventListener("click", () => {
      $("preview-modal").close();
      $("preview-modal-iframe").src = "about:blank";
    });
    document.querySelectorAll("#preview-modal .af-seg-btn").forEach((b) =>
      b.addEventListener("click", () => {
        document.querySelectorAll("#preview-modal .af-seg-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        $("preview-modal-iframe").style.width = b.dataset.vp;
      })
    );
    $("global-search").addEventListener("input", (e) => {
      state.searchQuery = e.target.value;
      if (state.view === "projects") renderArchive($("af-view-root"));
    });
    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        $("global-search").focus();
      }
    });
  }

  wireGlobalEvents();
  setAuthMode("register");
  api("/api/v1/customer/auth/me")
    .then((res) => enterWorkspace(res.customer))
    .catch(() => {
      $("auth-screen").classList.remove("hidden");
      $("app-shell").classList.add("hidden");
    });
})();
