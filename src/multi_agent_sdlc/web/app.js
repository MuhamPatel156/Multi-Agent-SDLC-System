"use strict";

const DEPT_ORDER = [
  "REQUIREMENTS",
  "PLANNING",
  "SYSTEM_DESIGN",
  "DEVELOPMENT",
  "TESTING",
  "DEPLOYMENT",
];

const DEPT_META = {
  REQUIREMENTS: { num: 1, title: "Requirement Gathering", team: "1 Manager · 2 Workers" },
  PLANNING: { num: 2, title: "Planning", team: "1 Manager · 2 Workers" },
  SYSTEM_DESIGN: { num: 3, title: "System Design", team: "1 Manager · 3 Workers" },
  DEVELOPMENT: { num: 4, title: "Development", team: "1 Manager · 5 Workers" },
  TESTING: { num: 5, title: "Testing", team: "1 Manager · 4 Workers" },
  DEPLOYMENT: { num: 6, title: "Deployment", team: "1 Manager · 2 Workers" },
};

const DEPT_START_PATH = {
  PLANNING: "planning",
  SYSTEM_DESIGN: "system-design",
  DEVELOPMENT: "development",
  TESTING: "testing",
  DEPLOYMENT: "deployment",
};

const state = {
  projects: [],
  projectId: "",
  actors: [],
  actorId: "",
  health: null,
  statusData: null,
  selectedDept: "",
  tasks: [],
  validations: [],
  reworks: [],
  builds: [],
  auditEvents: [],
  runtimeErrors: [],
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function showToast(msg, isError = false) {
  const bar = document.getElementById("toast-bar");
  bar.textContent = msg;
  bar.className = `toast ${isError ? "err" : "ok"}`;
}

function badgeClass(status) {
  const s = String(status || "").toUpperCase();
  if (["APPROVED", "PASS", "ALLOW", "VERIFIED", "CLOSED", "RELEASE_READY", "MANAGER_ACCEPTED"].includes(s)) {
    return "pill pill-ok";
  }
  if (["FAIL", "DENY", "REJECTED", "SANDBOX_FAILED", "FAILED", "CRITICAL", "BLOCKED"].includes(s)) {
    return "pill pill-danger";
  }
  if (["ACTIVE", "EXECUTING", "PENDING", "HUMAN_REVIEW_REQUIRED", "NEEDS_HUMAN_REVIEW", "WARNING", "REVISION_REQUIRED"].includes(s)) {
    return "pill pill-warn";
  }
  return "pill pill-neutral";
}

async function apiFetch(path, { method = "GET", body = null, requireActor = true, extraHeaders = {} } = {}) {
  const headers = { ...extraHeaders };
  if (requireActor) {
    if (!state.actorId && !state.operatorAuthenticated) {
      throw new Error("Select/paste an X-Actor-Id or sign in via Operator Access first.");
    }
    if (state.actorId && state.appEnv !== "production") {
      headers["X-Actor-Id"] = state.actorId;
    }
  }
  if (body !== null) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(path, {
    method,
    headers,
    body: body !== null ? JSON.stringify(body) : undefined,
  });
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!resp.ok) {
    const detail = data && typeof data === "object" && data.detail ? data.detail : text || resp.statusText;
    throw new Error(`HTTP ${resp.status}: ${detail}`);
  }
  return data;
}

function saveIdentities(projectId, identities) {
  try {
    localStorage.setItem(`sdlc_identities_${projectId}`, JSON.stringify(identities));
  } catch {
    // Ignore storage quota errors.
  }
}

function loadIdentities(projectId) {
  try {
    const raw = localStorage.getItem(`sdlc_identities_${projectId}`);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function populateActorSelect() {
  const select = document.getElementById("actor-select");
  clear(select);
  if (!state.actors.length && state.projectId) {
    const cached = loadIdentities(state.projectId);
    if (cached) {
      const items = [];
      for (const [key, val] of Object.entries(cached)) {
        if (typeof val === "string") items.push({ id: val, role: key });
        else if (Array.isArray(val)) val.forEach((id, idx) => items.push({ id, role: `${key}[${idx}]` }));
      }
      state.actors = items;
    }
  }
  if (!state.actors.length) {
    select.appendChild(el("option", "", "Paste actor ID or order product"));
    return;
  }
  state.actors.forEach((a) => {
    const opt = el("option", "", `${a.role} (${a.id.slice(0, 8)})`);
    opt.value = a.id;
    if (a.id === state.actorId) opt.selected = true;
    select.appendChild(opt);
  });
  if (!state.actorId && state.actors.length) {
    const preferred = state.actors.find((a) => a.role === "human_admin") || state.actors[0];
    setActorId(preferred.id);
  }
}

function setActorId(id) {
  state.actorId = (id || "").trim();
  document.getElementById("actor-input").value = state.actorId;
  const select = document.getElementById("actor-select");
  if ([...select.options].some((o) => o.value === state.actorId)) {
    select.value = state.actorId;
  }
}

async function refreshHealth() {
  const health = await apiFetch("/health", { requireActor: false });
  state.health = health;
  document.getElementById("pill-provider").textContent = `provider: ${health.llm_provider}`;
  const estopPill = document.getElementById("pill-estop");
  estopPill.textContent = health.emergency_stop ? "EMERGENCY STOP" : "running";
  estopPill.className = health.emergency_stop ? "pill pill-danger" : "pill pill-ok";
}

async function refreshProjects() {
  state.projects = await apiFetch("/api/v1/projects", { requireActor: false });
  const select = document.getElementById("project-select");
  clear(select);
  if (!state.projects.length) {
    select.appendChild(el("option", "", "No ordered products yet"));
    state.projectId = "";
    return;
  }
  state.projects.forEach((p) => {
    const opt = el("option", "", `${p.name} [${p.current_stage}]`);
    opt.value = p.id;
    if (p.id === state.projectId) opt.selected = true;
    select.appendChild(opt);
  });
  if (!state.projectId || !state.projects.some((p) => p.id === state.projectId)) {
    state.projectId = state.projects[0].id;
    select.value = state.projectId;
  }
}

function buildFallbackDepartments(proj) {
  if (!proj) return [];
  const currentIdx = DEPT_ORDER.indexOf(proj.current_stage);
  return DEPT_ORDER.map((code, idx) => {
    let status = "NOT_STARTED";
    if (proj.status === "RELEASE_READY") {
      status = "APPROVED";
    } else if (idx < currentIdx) {
      status = "APPROVED";
    } else if (idx === currentIdx) {
      status = proj.status === "DRAFT" ? "READY" : "ACTIVE";
    }
    return { code, status, sequence: idx + 1 };
  });
}

async function refreshAll() {
  state.runtimeErrors = [];
  try {
    await refreshHealth();
    await refreshProjects();
    const fallbackProj = state.projects.find((p) => p.id === state.projectId) || null;
    if (!state.projectId) {
      renderProjectHeader(null, null, "");
      renderDepartmentDetails(null, null);
      renderErrorsSection();
      return;
    }

    populateActorSelect();
    if (!state.actorId) {
      const fallbackStatus = { departments: buildFallbackDepartments(fallbackProj) };
      state.statusData = fallbackStatus;
      state.tasks = [];
      state.validations = [];
      state.reworks = [];
      state.builds = [];
      state.auditEvents = [];
      if (!state.selectedDept && fallbackProj) state.selectedDept = fallbackProj.current_stage;
      renderProjectHeader(fallbackProj, fallbackStatus, "");
      renderDepartmentDetails(fallbackProj, fallbackStatus);
      renderErrorsSection();
      return;
    }

    try {
      state.actors = await apiFetch(`/api/v1/projects/${state.projectId}/actors`);
      populateActorSelect();
    } catch {
      // Non-blocking if pasted actor cannot read project.
    }

    const [
      projRes,
      statusRes,
      tasksRes,
      artifactsRes,
      validationsRes,
      reworksRes,
      buildsRes,
      messagesRes,
      auditRes,
    ] = await Promise.allSettled([
      apiFetch(`/api/v1/projects/${state.projectId}`),
      apiFetch(`/api/v1/projects/${state.projectId}/status`),
      apiFetch(`/api/v1/projects/${state.projectId}/tasks${taskQuery()}`),
      apiFetch(`/api/v1/projects/${state.projectId}/artifacts`),
      apiFetch(`/api/v1/projects/${state.projectId}/validations`),
      apiFetch(`/api/v1/projects/${state.projectId}/rework-plans`),
      apiFetch(`/api/v1/projects/${state.projectId}/builds`),
      apiFetch(`/api/v1/projects/${state.projectId}/messages`),
      apiFetch(`/api/v1/projects/${state.projectId}/audit${auditQuery()}`),
    ]);

    const proj = projRes.status === "fulfilled" ? projRes.value : fallbackProj;
    const status =
      statusRes.status === "fulfilled"
        ? statusRes.value
        : { departments: buildFallbackDepartments(proj) };
    const statusErr = statusRes.status === "rejected" ? statusRes.reason.message : "";
    state.statusData = status;

    if (!state.selectedDept || !DEPT_ORDER.includes(state.selectedDept)) {
      state.selectedDept = (proj && proj.current_stage) || "REQUIREMENTS";
    }

    if (tasksRes.status === "fulfilled") {
      state.tasks = tasksRes.value;
      renderTasks(tasksRes.value);
    } else {
      state.tasks = [];
      state.runtimeErrors.push({ source: "Tasks API", severity: "MAJOR", message: tasksRes.reason.message });
      clear(document.getElementById("dep-task"));
      clear(document.getElementById("dep-target"));
      const list = document.getElementById("tasks-list");
      clear(list);
      list.appendChild(el("div", "muted", `Tasks unavailable (${tasksRes.reason.message})`));
    }

    state.validations = validationsRes.status === "fulfilled" ? validationsRes.value : [];
    state.reworks = reworksRes.status === "fulfilled" ? reworksRes.value : [];
    state.builds = buildsRes.status === "fulfilled" ? buildsRes.value : [];
    state.auditEvents = auditRes.status === "fulfilled" ? auditRes.value : [];

    renderProjectHeader(proj, status, statusErr);
    renderDepartmentDetails(proj, status);
    renderErrorsSection();

    renderPanelOrNotice(artifactsRes, renderArtifacts, "artifacts-list", "Artifacts");
    renderPanelOrNotice(validationsRes, renderValidations, "validations-list", "Validations");
    renderPanelOrNotice(reworksRes, renderReworkPlans, "rework-list", "Rework plans");
    renderPanelOrNotice(buildsRes, renderBuilds, "builds-list", "Builds");
    renderPanelOrNotice(messagesRes, renderMessages, "messages-list", "Messages");
    renderPanelOrNotice(auditRes, renderAudit, "audit-list", "Audit events");
    await refreshApprovals();

    if (projRes.status === "rejected" && tasksRes.status === "rejected") {
      showToast(tasksRes.reason.message, true);
    }
  } catch (err) {
    state.runtimeErrors.push({ source: "Dashboard", severity: "CRITICAL", message: err.message });
    renderErrorsSection();
    showToast(err.message, true);
  }
}

function renderPanelOrNotice(res, renderFn, listId, label) {
  if (res.status === "fulfilled") {
    renderFn(res.value);
    return;
  }
  const list = document.getElementById(listId);
  clear(list);
  list.appendChild(
    el("div", "muted", `${label} restricted for current actor (${res.reason.message})`)
  );
}

function taskQuery() {
  const deptEl = document.getElementById("task-dept-filter");
  const dept = deptEl ? deptEl.value : "ALL";
  return dept && dept !== "ALL" ? `?department_code=${encodeURIComponent(dept)}` : "";
}

function auditQuery() {
  const decision = document.getElementById("audit-decision-filter").value;
  return decision ? `?decision=${encodeURIComponent(decision)}` : "";
}

function deptHasError(deptCode) {
  const deptTasks = state.tasks.filter((t) => t.department_code === deptCode);
  if (deptTasks.some((t) => ["FAILED", "BLOCKED", "REVISION_REQUIRED"].includes(t.status))) {
    return true;
  }
  const latestVal = state.validations.find((v) => v.department_code === deptCode);
  return Boolean(latestVal && ["FAIL", "NEEDS_HUMAN_REVIEW"].includes(latestVal.status));
}

function renderProjectHeader(proj, status, statusErr = "") {
  const titleEl = document.getElementById("project-title");
  const metaEl = document.getElementById("project-meta");
  const badgeEl = document.getElementById("project-stage-badge");
  const fillEl = document.getElementById("overall-progress-fill");
  const labelEl = document.getElementById("overall-progress-label");

  if (proj) {
    titleEl.textContent = proj.name;
    metaEl.textContent = proj.description;
    badgeEl.textContent = proj.status === "RELEASE_READY" ? "RELEASE READY" : `${proj.current_stage} (${proj.status})`;
    badgeEl.className = badgeClass(proj.status === "RELEASE_READY" ? "RELEASE_READY" : "ACTIVE");
  } else {
    titleEl.textContent = "Select or order a product";
    metaEl.textContent = "Choose an ordered product above or click + Order Product to launch the 6-department SDLC pipeline.";
    badgeEl.textContent = "—";
    badgeEl.className = "pill pill-neutral";
  }

  const depts = (status && status.departments) || [];
  const approvedCount = depts.filter((d) => d.status === "APPROVED").length;
  const pct = depts.length ? Math.round((approvedCount / depts.length) * 100) : 0;
  fillEl.style.width = `${pct}%`;
  labelEl.textContent =
    proj && proj.status === "RELEASE_READY"
      ? "6 / 6 departments approved · Product Release Ready"
      : `${approvedCount} / 6 departments approved`;

  const stepper = document.getElementById("stepper");
  clear(stepper);
  if (depts.length) {
    depts.forEach((d, idx) => {
      const meta = DEPT_META[d.code] || { num: idx + 1, title: d.code, team: "" };
      const isCurrent = Boolean(proj && proj.status !== "RELEASE_READY" && d.code === proj.current_stage);
      const isFinalCurrent = Boolean(proj && proj.status === "RELEASE_READY" && d.code === "DEPLOYMENT");
      const hasErr = d.status === "REJECTED" || deptHasError(d.code);
      const isDone = d.status === "APPROVED" && !hasErr;
      const isSelected = state.selectedDept === d.code;

      const wrap = el("div", "diagram-step-wrap");
      const card = el(
        "button",
        `step-card ${hasErr ? "error" : isCurrent || isFinalCurrent ? "current" : isDone ? "done" : ""} ${isSelected ? "selected" : ""}`
      );
      card.type = "button";
      card.onclick = () => {
        state.selectedDept = d.code;
        renderProjectHeader(proj, status, statusErr);
        renderDepartmentDetails(proj, status);
      };

      const top = el("div", "step-top");
      top.appendChild(el("span", "step-num", isDone ? "✓" : String(meta.num)));
      top.appendChild(el("span", badgeClass(hasErr ? "FAIL" : d.status), d.status));
      card.appendChild(top);

      const body = el("div");
      body.appendChild(el("div", "step-title", meta.title));
      body.appendChild(el("div", "step-role", meta.team));
      card.appendChild(body);

      const foot = el("div", "step-foot");
      const markerText = hasErr
        ? "Attention Needed"
        : isCurrent
          ? "● Current Progress"
          : isFinalCurrent
            ? "● Final Stage Done"
            : isDone
              ? "Completed"
              : "Waiting";
      foot.appendChild(el("span", "step-marker", markerText));
      card.appendChild(foot);

      wrap.appendChild(card);
      if (idx < depts.length - 1) {
        wrap.appendChild(el("div", `diagram-arrow ${isDone ? "active" : ""}`, "→"));
      }
      stepper.appendChild(wrap);
    });
  } else if (statusErr) {
    stepper.appendChild(el("div", "muted", `Pipeline status restricted (${statusErr})`));
  }

  const btnDownloadZip = document.getElementById("btn-download-zip");
  if (btnDownloadZip) {
    const canDownload = Boolean(proj && (proj.status === "RELEASE_READY" || state.builds.length > 0));
    btnDownloadZip.classList.toggle("hidden", !canDownload);
  }

  const reworkBanner = document.getElementById("rework-banner");
  const activeRework =
    proj && proj.status !== "RELEASE_READY"
      ? state.reworks.filter((r) => !["CLOSED", "REJECTED", "CANCELLED", "COMPLETED"].includes(r.status))
      : [];
  if (activeRework.length) {
    const rw = activeRework[0];
    reworkBanner.textContent = `↺ Judge-Agent Backward Rework Active: strategy=${rw.strategy} · status=${rw.status}`;
    reworkBanner.classList.remove("hidden");
  } else {
    reworkBanner.classList.add("hidden");
  }
}

function renderDepartmentDetails(proj, status) {
  const titleEl = document.getElementById("dept-detail-title");
  const statusEl = document.getElementById("dept-detail-status");
  const subEl = document.getElementById("dept-detail-subtitle");
  const kpisEl = document.getElementById("dept-kpis");
  const tasksEl = document.getElementById("dept-tasks-list");
  const valEl = document.getElementById("dept-validation-summary");

  clear(kpisEl);
  clear(tasksEl);
  clear(valEl);

  if (!proj || !status) {
    titleEl.textContent = "Department Progress & Details";
    statusEl.textContent = "—";
    statusEl.className = "pill pill-neutral";
    subEl.textContent = "Select or order a product above to view department progress.";
    return;
  }

  const deptCode = state.selectedDept || proj.current_stage || "REQUIREMENTS";
  const meta = DEPT_META[deptCode] || { num: 1, title: deptCode, team: "" };
  const deptArtMap = {
    REQUIREMENTS: "/static/assets/hero-sdlc.jpg",
    PLANNING: "/static/assets/pipeline-loop.jpg",
    SYSTEM_DESIGN: "/static/assets/design-agents.jpg",
    DEVELOPMENT: "/static/assets/dev-agents.jpg",
    TESTING: "/static/assets/testing-agents.jpg",
    DEPLOYMENT: "/static/assets/deploy-agents.jpg",
  };
  const artImg = document.getElementById("dept-detail-art-img");
  if (artImg) {
    artImg.src = deptArtMap[deptCode] || "/static/assets/pipeline-loop.jpg";
    artImg.alt = `${meta.title} illustration`;
  }
  const deptObj = (status.departments || []).find((d) => d.code === deptCode);
  const deptStatus = deptObj ? deptObj.status : "NOT_STARTED";

  titleEl.textContent = `${meta.num}. ${meta.title}`;
  statusEl.textContent = deptStatus;
  statusEl.className = badgeClass(deptStatus);

  if (!state.actorId) {
    subEl.textContent = `${meta.team}. Open Operator Access (top right) to enter an X-Actor-Id and view live task details.`;
    return;
  }

  const deptTasks = state.tasks.filter((t) => t.department_code === deptCode);
  const acceptedCount = deptTasks.filter((t) => t.status === "MANAGER_ACCEPTED").length;
  const deptVal = state.validations.find((v) => v.department_code === deptCode);

  subEl.textContent =
    deptCode === proj.current_stage && proj.status !== "RELEASE_READY"
      ? `Currently active stage for ${proj.name} · ${meta.team}`
      : `${meta.team} · Stage ${meta.num} of 6`;

  const kpis = [
    { label: "Tasks Accepted", val: `${acceptedCount} / ${deptTasks.length}` },
    { label: "Validation", val: deptVal ? deptVal.status : "Pending" },
    { label: "Builds Exported", val: String(state.builds.length) },
  ];
  kpis.forEach((k) => {
    const box = el("div", "kpi-box");
    box.appendChild(el("div", "kpi-label", k.label));
    box.appendChild(el("div", "kpi-val", k.val));
    kpisEl.appendChild(box);
  });

  if (!deptTasks.length) {
    tasksEl.appendChild(el("div", "clean-item muted", `No tasks started in ${meta.title} yet.`));
  } else {
    deptTasks.forEach((t) => {
      const card = el("div", "clean-item");
      const head = el("div", "clean-item-head");
      head.appendChild(el("span", "clean-item-title", t.title));
      head.appendChild(el("span", badgeClass(t.status), t.status));
      card.appendChild(head);
      if (t.scope) card.appendChild(el("div", "clean-item-desc", t.scope));
      tasksEl.appendChild(card);
    });
  }

  if (!deptVal) {
    valEl.appendChild(el("div", "clean-item muted", `No independent validation recorded for ${meta.title} yet.`));
  } else {
    const vCard = el("div", "clean-item");
    const vHead = el("div", "clean-item-head");
    vHead.appendChild(el("span", "clean-item-title", `Validator (${deptVal.validator_version})`));
    vHead.appendChild(el("span", badgeClass(deptVal.status), deptVal.status));
    vCard.appendChild(vHead);
    const findings = deptVal.findings || [];
    const passCount = findings.filter((f) => f.status === "PASS").length;
    const warnCount = findings.filter((f) => f.status === "WARNING").length;
    const failCount = findings.filter((f) => ["FAIL", "NEEDS_HUMAN_REVIEW"].includes(f.status)).length;
    vCard.appendChild(
      el("div", "clean-item-desc", `Checks summary: ${passCount} pass · ${warnCount} warnings · ${failCount} blockers`)
    );
    valEl.appendChild(vCard);
  }
}

function renderErrorsSection() {
  const list = document.getElementById("errors-list");
  const badge = document.getElementById("error-count-badge");
  clear(list);

  const issues = [];
  const proj = state.projects.find((p) => p.id === state.projectId) || null;
  const isReleaseReady = Boolean(proj && proj.status === "RELEASE_READY");
  const deptStatusMap = new Map(
    ((state.statusData && state.statusData.departments) || []).map((d) => [d.code, d.status])
  );

  if (state.health && state.health.emergency_stop) {
    issues.push({
      level: "CRITICAL",
      title: "Emergency Stop Active",
      detail: "All new task dispatches and stage transitions are halted by operator command.",
    });
  }

  state.runtimeErrors.forEach((err) => {
    issues.push({
      level: err.severity || "MAJOR",
      title: err.source,
      detail: err.message,
    });
  });

  state.tasks
    .filter((t) => ["FAILED", "BLOCKED", "REVISION_REQUIRED"].includes(t.status))
    .forEach((t) => {
      issues.push({
        level: t.status === "FAILED" ? "CRITICAL" : "WARNING",
        title: `Task ${t.status}: ${t.title}`,
        detail: `Department: ${t.department_code || "Unknown"} · Attempts: ${t.attempt_count}`,
      });
    });

  // Only surface active/unresolved validation blockers per department (ignore superseded retry findings once APPROVED).
  const latestValByDept = new Map();
  state.validations.forEach((v) => {
    if (v.department_code && !latestValByDept.has(v.department_code)) {
      latestValByDept.set(v.department_code, v);
    }
  });
  latestValByDept.forEach((v, deptCode) => {
    const dStatus = deptStatusMap.get(deptCode);
    if (dStatus === "APPROVED" && v.status === "PASS") return;
    (v.findings || []).forEach((f) => {
      if (["FAIL", "NEEDS_HUMAN_REVIEW"].includes(f.status)) {
        issues.push({
          level: f.severity || "MAJOR",
          title: `${deptCode} · ${f.check_id} (${f.status})`,
          detail: f.description,
        });
      }
    });
  });

  if (!isReleaseReady) {
    state.reworks
      .filter((r) => ["HUMAN_REVIEW_REQUIRED", "FAILED"].includes(r.status))
      .forEach((r) => {
        issues.push({
          level: "WARNING",
          title: `Judge Rework ${r.status} (${r.strategy})`,
          detail: r.judge_report?.root_cause || "Requires human review or corrective rework.",
        });
      });

    const latestBuild = state.builds[0];
    if (latestBuild && latestBuild.status === "SANDBOX_FAILED") {
      issues.push({
        level: "MAJOR",
        title: `Build ${latestBuild.build_id} Sandbox Failed`,
        detail: "Isolated test execution in the Docker sandbox failed; check Builds & Sandbox details.",
      });
    }
  }

  state.auditEvents
    .filter((ev) => ev.decision === "DENY")
    .slice(0, 5)
    .forEach((ev) => {
      issues.push({
        level: "WARNING",
        title: `Policy Denied: ${ev.action}`,
        detail: ev.reason || "Authorization or safety policy blocked this action.",
      });
    });

  if (!issues.length) {
    badge.textContent = "0 issues";
    badge.className = "pill pill-ok";
    list.appendChild(el("div", "health-ok-card", "No active errors or blockers — pipeline is healthy."));
    return;
  }

  badge.textContent = `${issues.length} issue${issues.length === 1 ? "" : "s"}`;
  badge.className = issues.some((i) => i.level !== "WARNING") ? "pill pill-danger" : "pill pill-warn";

  issues.forEach((issue) => {
    const card = el("div", `error-card ${issue.level === "WARNING" ? "warn" : ""}`);
    const head = el("div", "clean-item-head");
    head.appendChild(el("span", "clean-item-title", issue.title));
    head.appendChild(el("span", badgeClass(issue.level), issue.level));
    card.appendChild(head);
    card.appendChild(el("div", "clean-item-desc", issue.detail));
    list.appendChild(card);
  });
}

function renderTasks(tasks) {
  const list = document.getElementById("tasks-list");
  clear(list);
  const depTaskSel = document.getElementById("dep-task");
  const depTargetSel = document.getElementById("dep-target");
  clear(depTaskSel);
  clear(depTargetSel);

  const deptEl = document.getElementById("task-dept-filter");
  const deptFilter = deptEl ? deptEl.value : "ALL";
  const visible =
    deptFilter === "ALL"
      ? tasks
      : tasks.filter((t) => !t.department_code || t.department_code === deptFilter);

  if (!visible.length) {
    list.appendChild(el("div", "muted", "No tasks for selected department."));
    return;
  }

  visible.forEach((t) => {
    const o1 = el("option", "", `${t.title} (${t.status})`);
    o1.value = t.id;
    const o2 = el("option", "", `${t.title} (${t.status})`);
    o2.value = t.id;
    depTaskSel.appendChild(o1);
    depTargetSel.appendChild(o2);

    const card = el("div", "item-card");
    const head = el("div", "item-head");
    head.appendChild(el("strong", "", t.title));
    head.appendChild(el("span", badgeClass(t.status), t.status));
    card.appendChild(head);
    const deptPrefix = t.department_code ? `dept=${t.department_code} | ` : "";
    card.appendChild(el("div", "mono muted", `${deptPrefix}id=${t.id} | v=${t.version} | attempts=${t.attempt_count}`));
    if (t.scope) card.appendChild(el("div", "muted", `scope: ${t.scope}`));
    const btn = el("button", "btn", "Select Task");
    btn.type = "button";
    btn.onclick = () => {
      document.getElementById("submit-task-id").value = t.id;
    };
    card.appendChild(btn);
    list.appendChild(card);
  });
}

function renderArtifacts(artifacts) {
  const list = document.getElementById("artifacts-list");
  clear(list);
  artifacts.forEach((a) => {
    const card = el("div", "item-card");
    const head = el("div", "item-head");
    head.appendChild(el("strong", "", a.logical_name));
    const st = a.latest_version ? a.latest_version.status : "NONE";
    head.appendChild(el("span", badgeClass(st), `${st} v${a.latest_version ? a.latest_version.version_number : 0}`));
    card.appendChild(head);
    card.appendChild(el("div", "mono muted", `id=${a.id} | type=${a.artifact_type}`));
    const btn = el("button", "btn", "Inspect Content");
    btn.type = "button";
    btn.onclick = async () => {
      try {
        const res = await apiFetch(`/api/v1/artifacts/${a.id}/content`);
        document.getElementById("artifact-preview").textContent =
          `[${res.logical_name} v${res.version_number} | ${res.status} | sha256=${res.content_hash}]\n\n${res.content}`;
      } catch (err) {
        showToast(err.message, true);
      }
    };
    card.appendChild(btn);
    list.appendChild(card);
  });
}

function renderValidations(validations) {
  const list = document.getElementById("validations-list");
  clear(list);
  validations.forEach((v) => {
    const card = el("div", "item-card");
    const head = el("div", "item-head");
    head.appendChild(el("strong", "", `${v.department_code || ""} (${v.validator_version})`));
    head.appendChild(el("span", badgeClass(v.status), v.status));
    card.appendChild(head);
    card.appendChild(el("div", "mono muted", `id=${v.id}`));
    (v.findings || []).forEach((f) => {
      const row = el("div", "mono", `[${f.method || "det"}] ${f.check_id}: ${f.status} — ${f.description} (${f.evidence_ref || ""})`);
      card.appendChild(row);
    });
    list.appendChild(card);
  });
}

function renderReworkPlans(plans) {
  const list = document.getElementById("rework-list");
  clear(list);
  plans.forEach((p) => {
    const card = el("div", "item-card");
    const head = el("div", "item-head");
    head.appendChild(el("strong", "", `Strategy: ${p.strategy}`));
    head.appendChild(el("span", badgeClass(p.status), p.status));
    card.appendChild(head);
    card.appendChild(el("div", "mono muted", `id=${p.id} | responsibility=${p.judge_report?.responsibility || ""}`));
    if (p.judge_report?.root_cause) card.appendChild(el("div", "", `Root cause: ${p.judge_report.root_cause}`));
    const actions = el("div", "action-row");
    const btnApprove = el("button", "btn", "Human APPROVE");
    btnApprove.type = "button";
    btnApprove.onclick = () => runAction(`/api/v1/rework-plans/${p.id}/human-review`, "POST", { decision: "APPROVE", reason: "Approved via UI" }, "Judge report approved");
    const btnReject = el("button", "btn btn-danger", "Human REJECT");
    btnReject.type = "button";
    btnReject.onclick = () => runAction(`/api/v1/rework-plans/${p.id}/human-review`, "POST", { decision: "REJECT", reason: "Rejected via UI" }, "Judge report rejected");
    const btnAuth = el("button", "btn", "Main Manager Authorize");
    btnAuth.type = "button";
    btnAuth.onclick = () => runAction(`/api/v1/rework-plans/${p.id}/authorize`, "POST", null, "Rework authorized");
    const btnClose = el("button", "btn", "Close Rework");
    btnClose.type = "button";
    btnClose.onclick = () => runAction(`/api/v1/rework-plans/${p.id}/close`, "POST", {}, "Rework closed");
    actions.appendChild(btnApprove);
    actions.appendChild(btnReject);
    actions.appendChild(btnAuth);
    actions.appendChild(btnClose);
    card.appendChild(actions);
    list.appendChild(card);
  });
}

async function refreshApprovals() {
  const list = document.getElementById("approvals-list");
  clear(list);
  try {
    const rows = await apiFetch("/api/v1/approvals/pending");
    if (!rows.length) {
      list.appendChild(el("div", "muted", "No pending approvals for current human_admin actor."));
      return;
    }
    rows.forEach((ap) => {
      const card = el("div", "item-card");
      const head = el("div", "item-head");
      head.appendChild(el("strong", "", ap.action_type));
      head.appendChild(el("span", badgeClass(ap.status), ap.status));
      card.appendChild(head);
      card.appendChild(el("div", "mono muted", `id=${ap.id} | version=${ap.target_version}`));
      const row = el("div", "action-row");
      const b1 = el("button", "btn btn-primary", "APPROVE");
      b1.type = "button";
      b1.onclick = () => runAction(`/api/v1/approvals/${ap.id}/decision`, "POST", { decision: "APPROVE", target_version: ap.target_version, reason: "Approved in UI" }, "Approval approved");
      const b2 = el("button", "btn btn-danger", "REJECT");
      b2.type = "button";
      b2.onclick = () => runAction(`/api/v1/approvals/${ap.id}/decision`, "POST", { decision: "REJECT", target_version: ap.target_version, reason: "Rejected in UI" }, "Approval rejected");
      row.appendChild(b1);
      row.appendChild(b2);
      card.appendChild(row);
      list.appendChild(card);
    });
  } catch (err) {
    list.appendChild(el("div", "muted", `Pending approvals view requires human_admin (${err.message})`));
  }
}

function renderBuilds(builds) {
  const list = document.getElementById("builds-list");
  clear(list);
  builds.forEach((b) => {
    const card = el("div", "item-card");
    const head = el("div", "item-head");
    head.appendChild(el("strong", "", `Build ${b.build_id}`));
    head.appendChild(el("span", badgeClass(b.status), b.status));
    card.appendChild(head);
    card.appendChild(el("div", "mono muted", `dir=${b.directory} | files=${(b.manifest_json || []).length}`));
    if (b.sandbox_report_json) {
      card.appendChild(el("div", "mono", `sandbox=${b.sandbox_report_json.status} (${(b.sandbox_report_json.checks || []).map((c) => `${c.name}:${c.status}`).join(", ")})`));
    }
    const actions = el("div", "action-row");
    const btn = el("button", "btn", "Run Sandbox Verification");
    btn.type = "button";
    btn.onclick = () => runAction(`/api/v1/projects/${b.project_id}/builds/${b.build_id}/verify`, "POST", null, "Sandbox verification completed");
    actions.appendChild(btn);
    const dlBtn = el("button", "btn btn-success", "Download ZIP");
    dlBtn.type = "button";
    dlBtn.onclick = () =>
      downloadZip(
        `/api/v1/projects/${b.project_id}/builds/${b.build_id}/download`,
        `project-${b.build_id}.zip`
      );
    actions.appendChild(dlBtn);
    card.appendChild(actions);
    list.appendChild(card);
  });
}

function renderMessages(messages) {
  const list = document.getElementById("messages-list");
  clear(list);
  messages.forEach((m) => {
    const card = el("div", "item-card");
    const head = el("div", "item-head");
    head.appendChild(el("strong", "", m.message_type));
    head.appendChild(el("span", badgeClass(m.delivery_status), m.delivery_status));
    card.appendChild(head);
    card.appendChild(el("div", "mono muted", `${m.sender_id.slice(0, 8)} -> ${m.receiver_id.slice(0, 8)}`));
    list.appendChild(card);
  });
}

function renderAudit(events) {
  const list = document.getElementById("audit-list");
  clear(list);
  events.forEach((ev) => {
    const card = el("div", "item-card");
    const head = el("div", "item-head");
    head.appendChild(el("strong", "", `${ev.action} (${ev.resource_type})`));
    head.appendChild(el("span", badgeClass(ev.decision), ev.decision));
    card.appendChild(head);
    card.appendChild(el("div", "mono muted", `actor=${ev.actor_id} | reason=${ev.reason}`));
    list.appendChild(card);
  });
}

async function downloadZip(url, fallbackName) {
  try {
    if (!state.actorId) {
      const pop = document.querySelector(".operator-popover");
      if (pop) pop.open = true;
      throw new Error("Open Operator Access and enter/select X-Actor-Id to download the project ZIP.");
    }
    const resp = await fetch(url, { headers: { "X-Actor-Id": state.actorId } });
    if (!resp.ok) {
      const text = await resp.text();
      let detail = text || resp.statusText;
      try {
        const parsed = text ? JSON.parse(text) : null;
        if (parsed && parsed.detail) detail = parsed.detail;
      } catch {
        // plain text error detail
      }
      throw new Error(`HTTP ${resp.status}: ${detail}`);
    }
    const disposition = resp.headers.get("Content-Disposition") || "";
    const match = disposition.match(/filename="?([^";]+)"?/i);
    const filename = match ? match[1] : fallbackName;
    const blob = await resp.blob();
    const blobUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = blobUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
    showToast(`Downloaded ${filename}`, false);
  } catch (err) {
    state.runtimeErrors.push({ source: "ZIP Download", severity: "MAJOR", message: err.message });
    renderErrorsSection();
    showToast(err.message, true);
  }
}

async function runAction(path, method, body, successMsg) {
  try {
    await apiFetch(path, { method, body });
    showToast(successMsg, false);
    await refreshAll();
  } catch (err) {
    state.runtimeErrors.push({ source: "Action Error", severity: "MAJOR", message: err.message });
    renderErrorsSection();
    showToast(err.message, true);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  document.getElementById("project-select").addEventListener("change", (e) => {
    state.projectId = e.target.value;
    state.actors = [];
    state.actorId = "";
    state.selectedDept = "";
    refreshAll();
  });

  document.getElementById("actor-select").addEventListener("change", (e) => {
    setActorId(e.target.value);
    refreshAll();
  });

  document.getElementById("actor-input").addEventListener("change", (e) => {
    setActorId(e.target.value);
    refreshAll();
  });

  document.getElementById("task-dept-filter").addEventListener("change", refreshAll);
  document.getElementById("audit-decision-filter").addEventListener("change", refreshAll);
  document.getElementById("btn-refresh").addEventListener("click", refreshAll);

  const modal = document.getElementById("modal-new-project");
  const descEl = document.getElementById("new-proj-desc");
  const wordCountEl = document.getElementById("new-proj-word-count");
  const fileEl = document.getElementById("new-proj-file");
  const fileStatusEl = document.getElementById("new-proj-file-status");
  const updateOperatorWordCount = () => {
    const txt = (descEl.value || "").trim();
    const words = txt ? txt.split(/\s+/).length : 0;
    wordCountEl.textContent = `${words.toLocaleString()} / 40,000 words`;
  };
  descEl.addEventListener("input", updateOperatorWordCount);
  fileEl.addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    if (file.size > 20 * 1024 * 1024) {
      e.target.value = "";
      showToast("Choose a file smaller than 20 MB.", true);
      return;
    }
    const isPdf = file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
    if (isPdf) {
      fileStatusEl.textContent = "Extracting PDF + OCR…";
      try {
        const headers = { "Content-Type": "application/pdf", "X-Filename": encodeURIComponent(file.name) };
        if (state.actorId && state.appEnv !== "production") headers["X-Actor-Id"] = state.actorId;
        const resp = await fetch("/api/v1/operator/extract-pdf", { method: "POST", headers, body: file });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
        descEl.value = data.text || "";
        fileStatusEl.textContent = `${file.name} (${data.page_count}p, ${data.word_count} words, OCR ${data.ocr_images} img/${data.ocr_pages} pg)`;
        updateOperatorWordCount();
        showToast(data.warnings && data.warnings.length ? data.warnings[0] : "PDF + OCR extracted", false);
      } catch (err) {
        fileStatusEl.textContent = "";
        e.target.value = "";
        showToast(err.message, true);
      }
      return;
    }
    try {
      const text = await file.text();
      if (text.length > 250000) {
        e.target.value = "";
        showToast("File exceeds 250,000 characters.", true);
        return;
      }
      descEl.value = text;
      fileStatusEl.textContent = file.name;
      updateOperatorWordCount();
    } catch {
      showToast("Could not read file.", true);
    }
  });
  document.getElementById("btn-new-project").addEventListener("click", () => modal.showModal());
  document.getElementById("btn-cancel-project").addEventListener("click", () => modal.close());

  document.getElementById("form-new-project").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const name = document.getElementById("new-proj-name").value.trim();
      const description = document.getElementById("new-proj-desc").value.trim();
      const data = await apiFetch("/api/v1/projects", {
        method: "POST",
        body: { name, description },
        requireActor: false,
      });
      state.projectId = data.project.id;
      state.selectedDept = data.project.current_stage;
      saveIdentities(data.project.id, data.identities);
      state.actors = [];
      setActorId(data.identities.human_admin);
      modal.close();
      showToast(`Ordered product ${data.project.name}`, false);
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  document.getElementById("btn-start-project").addEventListener("click", () => {
    if (state.projectId) runAction(`/api/v1/projects/${state.projectId}/start`, "POST", null, "Project started");
  });

  document.getElementById("btn-start-dept").addEventListener("click", () => {
    if (!state.projectId || !state.statusData) return;
    const slug = DEPT_START_PATH[state.statusData.current_stage];
    if (!slug) {
      showToast("Use Start Product for REQUIREMENTS.", true);
      return;
    }
    runAction(`/api/v1/projects/${state.projectId}/departments/${slug}/start`, "POST", null, `Started ${state.statusData.current_stage}`);
  });

  document.getElementById("btn-validate").addEventListener("click", () => {
    if (state.projectId) runAction(`/api/v1/projects/${state.projectId}/validate`, "POST", null, "Stage validated");
  });

  document.getElementById("btn-transition").addEventListener("click", () => {
    if (state.projectId) runAction(`/api/v1/projects/${state.projectId}/transition`, "POST", {}, "Stage transitioned");
  });

  document.getElementById("btn-build").addEventListener("click", () => {
    if (!state.projectId) return;
    const runSandbox = document.getElementById("chk-run-sandbox").checked;
    runAction(`/api/v1/projects/${state.projectId}/build?run_sandbox=${runSandbox}`, "POST", null, "Build exported");
  });

  document.getElementById("btn-download-zip").addEventListener("click", () => {
    if (!state.projectId) return;
    downloadZip(`/api/v1/projects/${state.projectId}/download`, "completed-project.zip");
  });

  document.getElementById("btn-estop").addEventListener("click", () => {
    const enabled = !(state.health && state.health.emergency_stop);
    const reason = window.prompt(enabled ? "Reason to activate emergency stop:" : "Reason to clear emergency stop:", "Manual operator toggle");
    if (!reason) return;
    runAction("/api/v1/system/emergency-stop", "POST", { enabled, reason }, enabled ? "Emergency stop ACTIVATED" : "Emergency stop CLEARED");
  });

  document.getElementById("form-dependency").addEventListener("submit", (e) => {
    e.preventDefault();
    const taskId = document.getElementById("dep-task").value;
    const dependsOn = document.getElementById("dep-target").value;
    const depType = document.getElementById("dep-type").value;
    runAction(`/api/v1/tasks/${taskId}/dependencies`, "POST", { depends_on_task_id: dependsOn, dependency_type: depType }, "Dependency added");
  });

  document.getElementById("form-task-submit").addEventListener("submit", (e) => {
    e.preventDefault();
    try {
      const taskId = document.getElementById("submit-task-id").value.trim();
      const summary = document.getElementById("submit-summary").value.trim();
      const result = JSON.parse(document.getElementById("submit-json").value || "{}");
      runAction(`/api/v1/tasks/${taskId}/submit`, "POST", { summary, result }, "Task submitted");
    } catch (err) {
      showToast(`Invalid JSON: ${err.message}`, true);
    }
  });

  document.getElementById("btn-accept-task").addEventListener("click", () => {
    const taskId = document.getElementById("submit-task-id").value.trim();
    if (taskId) runAction(`/api/v1/tasks/${taskId}/review`, "POST", { decision: "ACCEPT", feedback: "Accepted via UI" }, "Task accepted");
  });

  document.getElementById("btn-revise-task").addEventListener("click", () => {
    const taskId = document.getElementById("submit-task-id").value.trim();
    if (taskId) runAction(`/api/v1/tasks/${taskId}/review`, "POST", { decision: "REVISE", feedback: "Revision requested via UI" }, "Revision requested");
  });

  document.getElementById("form-artifact-create").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/api/v1/artifacts", {
        method: "POST",
        extraHeaders: { "project-id": state.projectId },
        body: {
          logical_name: document.getElementById("art-name").value.trim(),
          artifact_type: document.getElementById("art-type").value.trim(),
          content: document.getElementById("art-content").value,
        },
      });
      showToast("Artifact version created", false);
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  document.getElementById("form-rework-create").addEventListener("submit", (e) => {
    e.preventDefault();
    try {
      const taskIds = document.getElementById("rework-tasks").value.split(",").map((s) => s.trim()).filter(Boolean);
      const deps = JSON.parse(document.getElementById("rework-deps").value || "{}");
      runAction(`/api/v1/projects/${state.projectId}/rework-requests`, "POST", { task_ids: taskIds, dependencies: deps, evidence: [] }, "Rework plan created");
    } catch (err) {
      showToast(`Invalid dependencies JSON: ${err.message}`, true);
    }
  });

  document.getElementById("form-approval-request").addEventListener("submit", (e) => {
    e.preventDefault();
    runAction(`/api/v1/projects/${state.projectId}/approvals`, "POST", {
      action_type: document.getElementById("app-action-type").value,
      target_resource_id: document.getElementById("app-resource-id").value.trim() || state.projectId,
      target_version: document.getElementById("app-target-version").value.trim(),
      approver_id: document.getElementById("app-approver-id").value.trim(),
      request_payload: {},
    }, "Approval requested");
  });

  document.getElementById("btn-operator-login").addEventListener("click", async () => {
    const actorId = (document.getElementById("actor-input").value || state.actorId || "").trim();
    const apiKey = document.getElementById("operator-api-key").value;
    if (!actorId || !apiKey) {
      showToast("Enter both Actor ID and Operator API Key to sign in.", true);
      return;
    }
    try {
      const res = await apiFetch("/api/v1/operator/auth/login", {
        method: "POST",
        requireActor: false,
        body: { actor_id: actorId, api_key: apiKey },
      });
      state.operatorAuthenticated = true;
      setActorId(res.actor_id);
      document.getElementById("operator-api-key").value = "";
      document.getElementById("operator-auth-status").textContent = `Signed in as ${res.role || res.actor_id}`;
      showToast("Operator session started", false);
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  document.getElementById("btn-operator-logout").addEventListener("click", async () => {
    try {
      await apiFetch("/api/v1/operator/auth/logout", { method: "POST", requireActor: false });
      state.operatorAuthenticated = false;
      document.getElementById("operator-auth-status").textContent = "Signed out";
      showToast("Operator session ended", false);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  (async () => {
    try {
      const me = await apiFetch("/api/v1/operator/auth/me", { requireActor: false });
      state.appEnv = me.app_env || "development";
      state.operatorAuthenticated = Boolean(me.authenticated);
      const statusEl = document.getElementById("operator-auth-status");
      if (me.authenticated) {
        if (me.actor_id) setActorId(me.actor_id);
        statusEl.textContent = `Session active (${me.role || me.actor_id})`;
      } else if (state.appEnv === "production") {
        statusEl.textContent = "Production mode: Sign in with API key";
      }
    } catch {
      // Ignore if auth/me unavailable during startup.
    }
    refreshAll();
  })();
});
