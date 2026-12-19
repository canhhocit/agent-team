const STORAGE_KEY = "aiteam_internal_token";
const THEME_STORAGE_KEY = "aiteam_theme";

const state = {
  token: localStorage.getItem(STORAGE_KEY) || "",
  authRequired: true,
  projects: [],
  activeProjectCode: localStorage.getItem("aiteam_active_project") || "",
  epics: [],
  controlListView: "tasks",
  tasks: [],
  taskSearch: "",
  taskStatusFilter: "ALL",
  taskFormTouched: false,
  selectedTaskId: null,
  selectedExecutions: [],
  liveExecutionEvents: [],
  models: [],
  agents: [],
  approvals: [],
  approvalDiffs: {},
  capabilities: [],
  capabilityPreview: null,
  capabilityCatalog: [],
  runtimeSettings: null,
  selectedTask: null,
  files: [],
  currentFile: null,
  previewHtml: false,
  sse: null,
};

const $ = (id) => document.getElementById(id);

function applyTheme(theme, persist = false) {
  const selectedTheme = theme === "light" ? "light" : "dark";
  const isLight = selectedTheme === "light";
  document.documentElement.dataset.theme = selectedTheme;
  const button = $("btnThemeToggle");
  button.setAttribute("aria-pressed", String(isLight));
  button.setAttribute("aria-label", `Chuyển sang giao diện ${isLight ? "tối" : "sáng"}`);
  button.title = button.getAttribute("aria-label");
  $("themeToggleLabel").textContent = isLight ? "Tối" : "Sáng";
  button.querySelector(".theme-icon-sun").hidden = isLight;
  button.querySelector(".theme-icon-moon").hidden = !isLight;
  if (persist) {
    try {
      localStorage.setItem(THEME_STORAGE_KEY, selectedTheme);
    } catch (_) {
      // The selected theme still applies for this page even if storage is unavailable.
    }
  }
}

function initializeTheme() {
  let savedTheme = "dark";
  try {
    savedTheme = localStorage.getItem(THEME_STORAGE_KEY) || "dark";
  } catch (_) {
    savedTheme = "dark";
  }
  applyTheme(savedTheme);
}

function toast(msg, isError = false) {
  const el = document.createElement("div");
  el.className = "toast";
  el.setAttribute("role", isError ? "alert" : "status");
  el.setAttribute("aria-live", isError ? "assertive" : "polite");
  el.style.borderColor = isError ? "rgba(244,63,94,0.6)" : "rgba(56,189,248,0.5)";
  el.textContent = msg;
  $("toastContainer").appendChild(el);
  setTimeout(() => el.remove(), 3800);
}

function copyTextFallback(text) {
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  let copied = false;
  try {
    textarea.select();
    copied = document.execCommand("copy");
  } finally {
    textarea.remove();
  }
  if (!copied) throw new Error("Không thể copy PR Summary trên trình duyệt này.");
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.token) headers["X-Internal-Token"] = state.token;

  const res = await fetch(`/api/v1${path}`, { ...options, headers });
  if (res.status === 401) {
    openTokenModal();
    throw new Error("Unauthorized");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(err.detail || "API error");
  }
  if (res.status === 204) return null;
  return res.json();
}

function openTokenModal() {
  $("tokenInput").value = state.token;
  $("tokenModal").classList.remove("hidden");
}

function closeTokenModal() {
  $("tokenModal").classList.add("hidden");
}

/* ---------------- SSE Realtime ---------------- */
function connectSSE() {
  if (state.sse) state.sse.close();
  if (state.authRequired && !state.token) return;

  const dot = $("sseDot");
  const txt = $("sseStatusText");
  dot.className = "live-dot";
  txt.textContent = "ĐANG KẾT NỐI";

  const tokenQuery = state.token ? `?token=${encodeURIComponent(state.token)}` : "";
  const es = new EventSource(`/api/v1/events/stream${tokenQuery}`);
  state.sse = es;

  es.onopen = () => {
    dot.className = "live-dot online";
    txt.textContent = "ĐANG ĐỒNG BỘ";
  };

  es.onmessage = async (ev) => {
    try {
      const data = JSON.parse(ev.data);
      if (data.type === "CONNECTED") return;
      if (data.type === "STREAM_DEGRADED") {
        dot.className = "live-dot";
        txt.textContent = "POLLING";
        return;
      }
      if (
        ["APPROVAL_REQUIRED", "TASK_STATUS", "TASK_COMPLETED", "TASK_FAILED"].includes(data.type)
      ) {
        invalidateApprovalDiffs(data.task_id, data.approval_id);
      }
      if (data.type === "APPROVAL_REQUIRED") {
        toast(`Cần phê duyệt: ${data.project_code || "Task"}`);
        $("taskEventAnnouncement").textContent =
          `New approval request for ${data.project_code || "task"} (${data.action_type || "approval"}).`;
      } else if (data.type === "TASK_COMPLETED") {
        toast(`Hoàn thành task (${data.project_code || ""})`);
      } else if (data.type === "TASK_FAILED") {
        toast(`Task lỗi: ${data.error || ""}`, true);
      }
      if (data.type === "EXECUTION_LOG") {
        state.liveExecutionEvents.unshift(data);
        state.liveExecutionEvents = state.liveExecutionEvents.slice(0, 50);
        $("taskEventAnnouncement").textContent =
          `${data.agent_code || "Workflow"} ${data.status || "updated"}. ${data.message || ""}`;
        if (data.task_id === state.selectedTaskId) {
          renderExecutions(state.selectedExecutions);
        }
        return;
      }
      if (data.type?.startsWith("EPIC_")) {
        if (data.type === "EPIC_PLAN_READY") toast("Epic đã được tách, đang chờ duyệt kế hoạch.");
        if (data.type === "EPIC_SUBTASK_APPROVAL") toast("Epic có subtask cần duyệt theo rủi ro.");
        if (data.type === "EPIC_PAUSED") toast("Epic đã tạm dừng do subtask gặp lỗi.", true);
        if (data.type === "EPIC_COMPLETED") toast("Epic đã hoàn tất.");
        if (data.type === "EPIC_CANCELLED") toast("Epic đã được hủy.");
        $("taskEventAnnouncement").textContent = `Epic ${data.title || ""}: ${data.type}.`;
        await Promise.all([loadEpics(), loadTasks()]);
        if (state.selectedTaskId) await loadTaskDetails(state.selectedTaskId);
        return;
      }
      if (data.type === "TASK_STATUS") {
        $("taskEventAnnouncement").textContent = `Task status: ${data.status || "updated"}.`;
        await Promise.all([loadTasks(), loadEpics(), loadMetrics()]);
        if (state.selectedTaskId === data.task_id) {
          await loadTaskDetails(state.selectedTaskId);
        }
        return;
      }
      await Promise.all([loadTasks(), loadApprovals(), loadMetrics()]);
      if (state.selectedTaskId) await loadTaskDetails(state.selectedTaskId);
    } catch (_) {}
  };

  es.onerror = () => {
    dot.className = "live-dot error";
    txt.textContent = "ĐANG KẾT NỐI LẠI";
  };
}

/* ---------------- Projects ---------------- */
async function loadProjects() {
  state.projects = await api("/projects");
  const sel = $("projectSelect");
  sel.innerHTML = "";
  if (!state.projects.length) {
    sel.innerHTML = `<option value="">Chưa có dự án</option>`;
    syncModeUI();
    return;
  }
  state.projects.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.code;
    opt.textContent = `${p.name} (${p.code})`;
    sel.appendChild(opt);
  });

  if (!state.projects.some((p) => p.code === state.activeProjectCode)) {
    state.activeProjectCode = state.projects[0].code;
  }
  sel.value = state.activeProjectCode;
  localStorage.setItem("aiteam_active_project", state.activeProjectCode);
  syncModeUI();
}

function activeProjectId() {
  return state.projects.find((project) => project.code === state.activeProjectCode)?.id || "";
}

async function loadCapabilities() {
  const projectId = activeProjectId();
  const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
  state.capabilities = await api(`/capabilities${query}`);
  $("capabilityScopeLabel").textContent = state.activeProjectCode
    ? `GLOBAL + PROJECT / ${state.activeProjectCode}`
    : "GLOBAL CAPABILITIES";
  renderCapabilities();
  await loadCapabilityCatalog();
}

async function loadCapabilityCatalog() {
  state.capabilityCatalog = await api("/capabilities/catalog");
  const box = $("capabilityCatalog");
  box.innerHTML = state.capabilityCatalog.map((item) => `
    <article class="catalog-card">
      <div class="exec-head">
        <strong>${escapeHtml(item.name)}</strong>
        <span class="capability-kind">${escapeHtml(item.kind.toUpperCase())}</span>
      </div>
      <p class="brand-sub">${escapeHtml(item.description)}</p>
      <div class="mono-label">ROLES · ${(item.roles || []).map((role) => escapeHtml(role.toUpperCase())).join(" / ")}</div>
      <button type="button" class="btn btn-primary btn-sm" data-catalog-preview="${escapeHtml(item.slug)}" ${item.installed ? "disabled" : ""}>
        ${item.installed ? "Đã cài" : "Cài nhanh → Preview"}
      </button>
    </article>`).join("");
  box.querySelectorAll("[data-catalog-preview]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        const preview = await api(`/capabilities/catalog/${encodeURIComponent(button.dataset.catalogPreview)}/preview`, {
          method: "POST",
        });
        renderCapabilityPreview(preview);
        $("capabilityPreview").scrollIntoView({ behavior: "smooth", block: "nearest" });
      } catch (error) {
        toast(error.message, true);
      }
    });
  });
}

function renderCapabilityRoles(capability, roles, scope) {
  const labels = { ba: "BA", dev: "DEV", qa: "QA" };
  return Object.entries(labels)
    .map(
      ([role, label]) => `
        <label class="capability-role">
          <input type="checkbox" data-capability-role="${scope}" data-role="${role}" data-id="${capability.id}" ${roles.includes(role) ? "checked" : ""} />
          <span>${label}</span>
        </label>`
    )
    .join("");
}

function renderCapabilities() {
  const list = $("capabilityList");
  if (!state.capabilities.length) {
    list.innerHTML = `<div class="empty-state">Chưa cài Skills hoặc MCP. Dán URL để xem Preview.</div>`;
    return;
  }
  const hasProject = Boolean(activeProjectId());
  list.innerHTML = state.capabilities
    .map(
      (capability) => `
        <article class="capability-card">
          <div class="capability-heading">
            <div>
              <strong>${escapeHtml(capability.name)}</strong>
              <span class="capability-kind">${escapeHtml(capability.kind.toUpperCase())}</span>
              <div class="brand-sub">${escapeHtml(capability.description || "")}</div>
            </div>
            <button type="button" class="btn btn-danger btn-sm" data-capability-delete="${capability.id}">Gỡ</button>
          </div>
          <div class="capability-controls">
            <label class="capability-toggle">
              <input type="checkbox" data-capability-global="${capability.id}" ${capability.global_enabled ? "checked" : ""} />
              <span>Global</span>
            </label>
            <div class="capability-roles" aria-label="Global roles">
              <span class="mono-label">GLOBAL ROLES</span>
              <div class="capability-role-list">${renderCapabilityRoles(capability, capability.default_roles || [], "global")}</div>
            </div>
            ${
              hasProject
                ? `<label class="capability-toggle">
                    <input type="checkbox" data-capability-project="${capability.id}" ${capability.enabled ? "checked" : ""} />
                    <span>Project (${escapeHtml(state.activeProjectCode)})</span>
                  </label>
                  <div class="capability-roles" aria-label="Project roles">
                    <span class="mono-label">PROJECT ROLES</span>
                    <div class="capability-role-list">${renderCapabilityRoles(capability, capability.roles || [], "project")}</div>
                  </div>`
                : ""
            }
          </div>
          <div class="capability-meta mono-label">${escapeHtml(capability.trust_level)} · ${escapeHtml(capability.slug)}</div>
          ${capability.kind === "mcp" ? `<button type="button" class="btn btn-ghost btn-sm" data-capability-test="${capability.id}">Test Connection</button>` : ""}
        </article>`
    )
    .join("");

  list.querySelectorAll("[data-capability-global]").forEach((input) => {
    input.addEventListener("change", async () => {
      const previousValue = !input.checked;
      try {
        await api(`/capabilities/${input.dataset.capabilityGlobal}`, {
          method: "PATCH",
          body: JSON.stringify({ global_enabled: input.checked }),
        });
        await loadCapabilities();
      } catch (error) {
        input.checked = previousValue;
        toast(error.message, true);
      }
    });
  });
  list.querySelectorAll('[data-capability-role="global"]').forEach((input) => {
    input.addEventListener("change", async () => {
      const previousValue = !input.checked;
      const card = input.closest(".capability-card");
      const roles = [...card.querySelectorAll('[data-capability-role="global"]:checked')].map((item) => item.dataset.role);
      if (!roles.length) {
        input.checked = previousValue;
        return toast("Hãy chọn ít nhất một role.", true);
      }
      try {
        await api(`/capabilities/${input.dataset.id}`, {
          method: "PATCH",
          body: JSON.stringify({ default_roles: roles }),
        });
        await loadCapabilities();
      } catch (error) {
        input.checked = previousValue;
        toast(error.message, true);
      }
    });
  });
  list.querySelectorAll("[data-capability-project]").forEach((input) => {
    input.addEventListener("change", async () => {
      const previousValue = !input.checked;
      const capability = state.capabilities.find((item) => item.id === input.dataset.capabilityProject);
      try {
        await api(`/projects/${activeProjectId()}/capabilities/${capability.id}`, {
          method: "PUT",
          body: JSON.stringify({
            enabled: input.checked,
            roles: capability.roles_override ?? null,
          }),
        });
        await loadCapabilities();
      } catch (error) {
        input.checked = previousValue;
        toast(error.message, true);
      }
    });
  });
  list.querySelectorAll('[data-capability-role="project"]').forEach((input) => {
    input.addEventListener("change", async () => {
      const previousValue = !input.checked;
      const card = input.closest(".capability-card");
      const capability = state.capabilities.find((item) => item.id === input.dataset.id);
      const roles = [...card.querySelectorAll('[data-capability-role="project"]:checked')].map((item) => item.dataset.role);
      if (!roles.length) {
        input.checked = previousValue;
        return toast("Hãy chọn ít nhất một role.", true);
      }
      try {
        await api(`/projects/${activeProjectId()}/capabilities/${capability.id}`, {
          method: "PUT",
          body: JSON.stringify({ enabled: capability.enabled, roles }),
        });
        await loadCapabilities();
      } catch (error) {
        input.checked = previousValue;
        toast(error.message, true);
      }
    });
  });
  list.querySelectorAll("[data-capability-delete]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!window.confirm("Gỡ capability và cấu hình đã cài?")) return;
      try {
        await api(`/capabilities/${button.dataset.capabilityDelete}`, { method: "DELETE" });
        await loadCapabilities();
      } catch (error) {
        toast(error.message, true);
      }
    });
  });
  list.querySelectorAll("[data-capability-test]").forEach((button) => {
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const result = await api(`/capabilities/${button.dataset.capabilityTest}/test`, { method: "POST" });
        if (result.ok) toast(`MCP OK · ${result.tools.length} tools · ${result.latency_ms}ms`);
        else toast(result.reason || `Thiếu cấu hình: ${(result.missing_env_keys || []).join(", ")}`, true);
      } catch (error) {
        toast(error.message, true);
      } finally {
        button.disabled = false;
      }
    });
  });
}

function renderCapabilityPreview(preview) {
  state.capabilityPreview = preview;
  const box = $("capabilityPreview");
  const roleOptions = (preview.roles || [])
    .map(
      (role) => `
        <label class="capability-role">
          <input type="checkbox" data-preview-role="${escapeHtml(role)}" checked />
          <span>${escapeHtml(role.toUpperCase())}</span>
        </label>`
    )
    .join("");
  box.innerHTML = `
    <div class="capability-heading">
      <div>
        <span class="mono-label">PREVIEW / ${escapeHtml(preview.kind.toUpperCase())}</span>
        <h3>${escapeHtml(preview.name)}</h3>
        <p>${escapeHtml(preview.description || "")}</p>
        <code>${escapeHtml(preview.slug)}</code>
      </div>
    </div>
    <p class="brand-sub">${preview.kind === "mcp" ? "Cài đặt chỉ lưu cấu hình; không chạy lệnh MCP." : "Skill chỉ được nạp khi role và ngữ cảnh phù hợp."}</p>
    <div class="capability-role-list">${roleOptions}</div>
    <label class="capability-toggle">
      <input id="previewGlobalEnabled" type="checkbox" />
      <span>Bật cho mọi project (Global)</span>
    </label>
    <div class="capability-actions">
      <button type="button" class="btn btn-ghost btn-sm" id="cancelCapabilityPreview">Hủy</button>
      <button type="button" class="btn btn-primary btn-sm" id="confirmCapabilityInstall">Xác nhận cài</button>
    </div>`;
  box.classList.remove("hidden");
  $("cancelCapabilityPreview").addEventListener("click", () => {
    state.capabilityPreview = null;
    box.classList.add("hidden");
    box.replaceChildren();
  });
  $("confirmCapabilityInstall").addEventListener("click", async () => {
    const roles = [...box.querySelectorAll("[data-preview-role]:checked")].map((input) => input.dataset.previewRole);
    if (!roles.length) return toast("Hãy chọn ít nhất một role.", true);
    try {
      await api("/capabilities/confirm-install", {
        method: "POST",
        body: JSON.stringify({
          preview_token: preview.preview_token,
          roles,
          global_enabled: $("previewGlobalEnabled").checked,
          project_id: activeProjectId() || null,
        }),
      });
      state.capabilityPreview = null;
      box.classList.add("hidden");
      box.replaceChildren();
      toast(`Đã cài ${preview.name}`);
      await loadCapabilities();
    } catch (error) {
      toast(error.message, true);
    }
  });
}

function syncModeUI() {
  const proj = state.projects.find((p) => p.code === state.activeProjectCode);
  const gitRepoButton = $("btnProjectGitHub");
  gitRepoButton.disabled = !proj;
  gitRepoButton.dataset.linked = String(Boolean(proj?.git_repo_url));
  gitRepoButton.title = proj?.git_repo_url
    ? `GitHub đã liên kết: ${proj.git_repo_url}`
    : "Liên kết repository GitHub với dự án";
  const modeDetails = {
    A: {
      label: "Mode A · Tự chạy",
      description: "Chạy BA → DEV → QA liền mạch, không dừng ở các bước duyệt thường.",
    },
    B: {
      label: "Mode B · Duyệt SRS",
      description: "Dừng sau khi BA hoàn tất SRS để bạn duyệt trước khi bắt đầu DEV.",
    },
    C: {
      label: "Mode C · Từng bước",
      description: "Chờ bạn duyệt tại các mốc BA, DEV và QA.",
    },
  };
  const currentMode = proj?.autonomy_mode;
  const details = modeDetails[currentMode];
  const switcher = $("modeSwitcher");
  switcher.dataset.mode = details ? currentMode : "";
  $("modeCurrentLabel").textContent = details ? details.label : "Chưa chọn dự án";
  $("modeDescription").textContent = details
    ? details.description
    : "Chọn hoặc tạo dự án để đổi chế độ.";

  document.querySelectorAll("#modeSwitcher .seg-btn").forEach((btn) => {
    const active = Boolean(details) && btn.dataset.mode === currentMode;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
    btn.disabled = !proj;
  });
}

/* ---------------- Tasks & Workflow Graph ---------------- */
async function loadTasks() {
  const q = state.activeProjectCode ? `?project_code=${encodeURIComponent(state.activeProjectCode)}` : "";
  state.tasks = await api(`/tasks${q}`);
  renderTaskList();
  if (!state.tasks.length && !state.taskFormTouched) setTaskFormExpanded(true);
  if (!state.selectedTaskId && state.tasks.length) {
    selectTask(state.tasks[0].id);
  }
}

async function loadEpics() {
  const projectId = activeProjectId();
  if (!projectId) {
    state.epics = [];
    renderEpics();
    return;
  }
  state.epics = await api(`/epics?project_id=${encodeURIComponent(projectId)}`);
  renderEpics();
}

function setControlListView(view) {
  state.controlListView = view;
  $("taskListView").classList.toggle("hidden", view !== "tasks");
  $("epicListView").classList.toggle("hidden", view !== "epics");
  $("controlListHeading").textContent = view === "epics" ? "EPICS" : "DANH SÁCH TASK";
  document.querySelectorAll("[data-control-list]").forEach((button) => {
    const selected = button.dataset.controlList === view;
    button.classList.toggle("active", selected);
    button.setAttribute("aria-selected", String(selected));
  });
}

function taskMatchesFilter(task, filter) {
  const status = taskStatusForDisplay(task);
  if (filter === "ACTIVE") return ["RUNNING", "QUEUED", "PAUSED"].includes(status);
  if (filter === "WAITING") return ["WAITING_APPROVAL", "WAITING_USER"].includes(status);
  if (filter === "ERROR") return ["FAILED", "ERROR", "ESCALATED", "CANCELLED"].includes(status);
  if (filter === "DONE") return ["COMPLETED", "PLAN_COMPLETED", "ROLLED_BACK", "DONE"].includes(status);
  return true;
}

function taskStatusForDisplay(task, workflowStatus = "") {
  const status = String(task.status || "").toUpperCase();
  const workflowFailed = String(workflowStatus).toUpperCase() === "WF_FAILED";
  if (
    ["RUNNING", "QUEUED", "PAUSED"].includes(status) &&
    (workflowFailed || Boolean(task.failure_reason))
  ) {
    return "FAILED";
  }
  return status;
}

function taskStatusLabel(status) {
  const labels = {
    QUEUED: "Đang chờ",
    RUNNING: "Đang chạy",
    WAITING_APPROVAL: "Chờ duyệt",
    WAITING_USER: "Cần phản hồi",
    PAUSED: "Đã tạm dừng",
    FAILED: "Thất bại",
    ERROR: "Thất bại",
    ESCALATED: "Cần xử lý",
    CANCELLED: "Đã hủy",
    COMPLETED: "Hoàn tất",
    PLAN_COMPLETED: "Đã lập kế hoạch",
    ROLLED_BACK: "Đã hoàn tác",
  };
  return labels[status] || status;
}

function normalizeTaskSearch(value) {
  return String(value || "")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/[đĐ]/g, "d")
    .toLowerCase()
    .trim();
}

function renderTaskList() {
  const list = $("taskList");
  const query = normalizeTaskSearch(state.taskSearch);
  $("btnClearTaskSearch").classList.toggle("hidden", !query);
  if (!state.tasks.length) {
    list.innerHTML = `<div class="empty-state">Chưa có task nào cho dự án này.</div>`;
    return;
  }
  const tasks = state.tasks.filter((task) => {
    if (!taskMatchesFilter(task, state.taskStatusFilter)) return false;
    if (!query) return true;
    const searchable = normalizeTaskSearch(
      `${task.title || ""} ${task.description || ""} ${task.id || ""} ${task.failure_reason || ""}`,
    );
    return searchable.includes(query);
  });
  if (!tasks.length) {
    const message = query
      ? "Không tìm thấy task khớp với từ khóa và bộ lọc hiện tại."
      : "Không có task phù hợp với bộ lọc này.";
    list.innerHTML = `<div class="empty-state">${message}</div>`;
    return;
  }
  list.innerHTML = tasks
    .map((t) => {
      const status = taskStatusForDisplay(t);
      const error = status === "FAILED" && t.failure_reason
        ? `<div class="task-card-error">${escapeHtml(t.failure_reason)}</div>`
        : "";
      return `
    <div class="task-card ${t.id === state.selectedTaskId ? "selected" : ""}" data-id="${escapeHtml(t.id)}">
      <div class="task-card-top">
        <div class="task-card-title">${escapeHtml(t.title)}</div>
        <span class="status-badge st-${escapeHtml(status)}">${escapeHtml(taskStatusLabel(status))}</span>
      </div>
      <div class="task-card-desc">${escapeHtml(t.description)}</div>
      ${error}
      <div class="task-card-usage mono-label">${Number(t.usage?.total_tokens || 0).toLocaleString()} tokens · $${Number(t.usage?.estimated_cost_usd || 0).toFixed(4)} · ${(Number(t.usage?.duration_ms || 0) / 1000).toFixed(1)}s</div>
    </div>`
    }).join("");

  list.querySelectorAll(".task-card").forEach((card) => {
    card.addEventListener("click", () => selectTask(card.dataset.id));
  });
}

function renderEpics() {
  const list = $("epicList");
  if (!list) return;
  if (!state.epics.length) {
    list.innerHTML = `<div class="empty-state">Chưa có Epic cho dự án này. Chọn “Chia Epic” để tạo kế hoạch.</div>`;
    return;
  }
  list.innerHTML = state.epics.map((epic) => {
    const epicId = escapeHtml(epic.id);
    const epicStatus = escapeHtml(epic.status);
    const terminal = ["COMPLETED", "FAILED", "CANCELLED"].includes(epic.status);
    const hasFailed = epic.subtasks.some((item) => item.status === "FAILED");
    const subtaskMarkup = epic.subtasks.map((subtask) => {
      const dependencies = (subtask.depends_on || []).length
        ? `Depends on ${subtask.depends_on.map((order) => `#${escapeHtml(order)}`).join(", ")}`
        : "No dependencies";
      const reasons = (subtask.risk_reasons || []).length
        ? `<div class="epic-risk-reasons">${subtask.risk_reasons.map((reason) => escapeHtml(reason)).join(" · ")}</div>`
        : "";
      const taskLink = subtask.task_id
        ? `<button type="button" class="btn btn-ghost btn-sm" data-epic-action="open-task" data-task-id="${escapeHtml(subtask.task_id)}">Mở task ${escapeHtml(subtask.task_id.slice(0, 8))}</button>`
        : "";
      const approve = subtask.status === "WAITING_APPROVAL"
        ? `<button type="button" class="btn btn-primary btn-sm" data-epic-action="approve-subtask" data-epic-id="${epicId}" data-subtask-id="${escapeHtml(subtask.id)}">Duyệt subtask</button>`
        : "";
      const retrySkip = subtask.status === "FAILED"
        ? `<button type="button" class="btn btn-ghost btn-sm" data-epic-action="retry" data-epic-id="${epicId}" data-subtask-id="${escapeHtml(subtask.id)}">Retry</button><button type="button" class="btn btn-ghost btn-sm" data-epic-action="skip" data-epic-id="${epicId}" data-subtask-id="${escapeHtml(subtask.id)}">Skip</button>`
        : "";
      return `
        <li class="epic-subtask">
          <div class="epic-subtask-heading">
            <span class="mono-label">#${escapeHtml(subtask.seq_order)}</span>
            <strong>${escapeHtml(subtask.title)}</strong>
            <span class="epic-risk epic-risk-${escapeHtml(subtask.risk_level)}">${escapeHtml(subtask.risk_level.toUpperCase())}</span>
          </div>
          <div class="epic-subtask-meta">${escapeHtml(subtask.status)} · ${dependencies}</div>
          ${reasons}
          <div class="epic-subtask-actions">${approve}${retrySkip}${taskLink}</div>
        </li>`;
    }).join("");
    const planAction = epic.status === "WAITING_PLAN_APPROVAL"
      ? `<button type="button" class="btn btn-primary btn-sm" data-epic-action="approve-plan" data-epic-id="${epicId}">Duyệt kế hoạch</button>`
      : epic.status === "DRAFT"
        ? `<button type="button" class="btn btn-primary btn-sm" data-epic-action="split" data-epic-id="${epicId}">Tách kế hoạch</button>`
        : "";
    const flowAction = epic.status === "RUNNING"
      ? `<button type="button" class="btn btn-ghost btn-sm" data-epic-action="pause" data-epic-id="${epicId}">Tạm dừng</button>`
      : epic.status === "PAUSED" && !hasFailed
        ? `<button type="button" class="btn btn-ghost btn-sm" data-epic-action="resume" data-epic-id="${epicId}">Tiếp tục</button>`
        : "";
    const cancelAction = !terminal
      ? `<button type="button" class="btn btn-danger btn-sm" data-epic-action="cancel" data-epic-id="${epicId}">Hủy Epic</button>`
      : "";
    const prompt = String(epic.raw_prompt || "").slice(0, 220);
    return `
      <article class="epic-card">
        <div class="epic-card-heading">
          <strong>${escapeHtml(epic.title)}</strong>
          <span class="status-badge st-${epicStatus}">${epicStatus}</span>
        </div>
        <p class="epic-card-prompt">${escapeHtml(prompt)}${String(epic.raw_prompt || "").length > 220 ? "…" : ""}</p>
        <div class="epic-card-actions">${planAction}${flowAction}${cancelAction}</div>
        <ol class="epic-subtask-list">${subtaskMarkup}</ol>
      </article>`;
  }).join("");

  list.querySelectorAll("[data-epic-action]").forEach((button) => {
    button.addEventListener("click", async () => {
      const action = button.dataset.epicAction;
      const epicId = button.dataset.epicId;
      const subtaskId = button.dataset.subtaskId;
      if (action === "open-task") {
        setControlListView("tasks");
        await selectTask(button.dataset.taskId);
        return;
      }
      if (
        action === "pause" &&
        !window.confirm("Tạm dừng subtask mới? Subtask đang chạy vẫn hoàn tất.")
      ) return;
      if (
        action === "cancel" &&
        !window.confirm("Hủy Epic và không chạy subtask còn chờ? Subtask đang chạy vẫn hoàn tất.")
      ) return;
      if (action === "skip" && !window.confirm("Bỏ qua subtask này và các subtask phụ thuộc?")) return;
      let path = `/epics/${encodeURIComponent(epicId)}`;
      if (action === "approve-plan") path += "/approve-plan";
      else if (action === "split") path += "/split";
      else if (action === "pause") path += "/pause";
      else if (action === "resume") path += "/resume";
      else if (action === "cancel") path += "/cancel";
      else if (action === "approve-subtask") path += `/subtasks/${encodeURIComponent(subtaskId)}/approve`;
      else if (action === "retry") path += `/subtasks/${encodeURIComponent(subtaskId)}/retry`;
      else if (action === "skip") path += `/subtasks/${encodeURIComponent(subtaskId)}/skip`;
      button.disabled = true;
      try {
        await api(path, { method: "POST" });
        await Promise.all([loadEpics(), loadTasks()]);
        toast("Đã cập nhật Epic.");
      } catch (error) {
        toast(error.message, true);
      } finally {
        button.disabled = false;
      }
    });
  });
}

async function selectTask(taskId) {
  state.selectedTaskId = taskId;
  document.querySelectorAll(".task-card").forEach((el) => {
    el.classList.toggle("selected", el.dataset.id === taskId);
  });
  await loadTaskDetails(taskId);
}

async function loadTaskDetails(taskId) {
  const data = await api(`/tasks/${taskId}/details`);
  const { task, workflow_run: wf, executions, usage } = data;
  const displayStatus = taskStatusForDisplay(task, wf?.status);
  state.selectedTask = task;
  state.selectedExecutions = executions;
  $("selectedTaskTitle").textContent = task.title;
  $("taskControls").classList.remove("hidden");
  $("metaStatus").textContent = taskStatusLabel(displayStatus);
  $("metaStatus").className = `status-badge st-${displayStatus}`;
  const failureNotice = $("taskFailureNotice");
  if (displayStatus === "FAILED") {
    failureNotice.textContent = `Task đã dừng: ${task.failure_reason || "Workflow thất bại trước khi hoàn tất."}`;
    failureNotice.classList.remove("hidden");
  } else {
    failureNotice.textContent = "";
    failureNotice.classList.add("hidden");
  }
  $("btnPauseTask").classList.toggle("hidden", !["RUNNING", "QUEUED"].includes(displayStatus));
  $("btnResumeTask").classList.toggle("hidden", displayStatus !== "PAUSED");
  $("btnRetryTask").classList.toggle("hidden", !["FAILED", "ESCALATED"].includes(displayStatus));
  $("btnCancelTask").classList.toggle(
    "hidden",
    !["RUNNING", "QUEUED", "PAUSED", "WAITING_APPROVAL", "WAITING_USER"].includes(displayStatus),
  );
  $("metaLoops").textContent = wf ? wf.loop_count : 0;
  $("metaTokens").textContent = Number(usage.total_tokens ?? (usage.prompt_tokens + usage.completion_tokens)).toLocaleString();
  $("metaCost").textContent = `$${Number(usage.estimated_cost_usd ?? usage.total_cost_usd).toFixed(4)}`;
  $("metaDuration").textContent = `${(Number(usage.duration_ms || 0) / 1000).toFixed(1)}s`;
  const rollbackUnavailable = ["RUNNING", "QUEUED", "PAUSED", "ROLLED_BACK"].includes(displayStatus);
  $("btnRollbackTask").disabled = rollbackUnavailable || !task.base_commit_sha;
  $("btnRollbackTask").classList.toggle("hidden", rollbackUnavailable || !task.base_commit_sha);
  const plannedFiles = data.planned_files || [];
  const srs = data.srs_document || "";
  const apiContract = data.api_contract || {};
  const qaProfiles = data.qa_evidence?.profiles || {};
  const browserQa = data.qa_evidence?.browser || {};
  const gitDelivery = data.qa_evidence?.git_delivery || {};
  const hasQaEvidence = Object.values(qaProfiles).some((item) => item?.status && item.status !== "NOT_RUN")
    || Boolean(browserQa.status && browserQa.status !== "NOT_RUN")
    || Boolean(gitDelivery.status);
  $("taskSrsPanel").classList.toggle(
    "hidden",
    !srs && !plannedFiles.length && !apiContract.endpoints?.length && !hasQaEvidence,
  );
  $("taskSrsContent").innerHTML = `${plannedFiles.length ? `<strong>Files dự kiến:</strong><ul>${plannedFiles.map((path) => `<li><code>${escapeHtml(path)}</code></li>`).join("")}</ul>` : ""}${srs ? `<details><summary>Xem SRS</summary><pre>${escapeHtml(srs)}</pre></details>` : ""}${apiContract.endpoints?.length ? `<details><summary>Shared API Contract</summary><pre>${escapeHtml(JSON.stringify(apiContract, null, 2))}</pre></details>` : ""}`;
  const qaRows = [
    ["Backend QA", qaProfiles.python],
    ["Frontend/Node QA", qaProfiles.node_ts],
    ["DB Migration", qaProfiles.db_migration],
    ["Browser QA", browserQa],
    ["GitHub delivery", gitDelivery],
  ];
  const qaMarkup = qaRows
    .map(([label, evidence]) => `<div class="task-qa-profile"><strong>${escapeHtml(label)}</strong><span class="status-badge st-${escapeHtml(evidence?.status || "NOT_RUN")}">${escapeHtml(evidence?.status || "NOT_RUN")}</span><span>${escapeHtml(evidence?.summary || "Chưa chạy")}</span></div>`)
    .join("");
  const screenshotMarkup = (browserQa.screenshots || [])
    .map((screenshot) => {
      const artifactUrl = `/api/v1/workspace/${encodeURIComponent(data.project_code)}/artifact?path=${encodeURIComponent(screenshot.path)}&token=${encodeURIComponent(state.token)}`;
      return `<a class="qa-screenshot-link" href="${escapeHtml(artifactUrl)}" target="_blank" rel="noreferrer"><img src="${escapeHtml(artifactUrl)}" alt="Ảnh Browser QA tại ${Number(screenshot.width)}px" loading="lazy" /><span>${Number(screenshot.width)}px</span></a>`;
    })
    .join("");
  $("taskQaProfiles").innerHTML = `${qaMarkup}${screenshotMarkup ? `<div class="qa-screenshots" aria-label="Ảnh chụp Browser QA">${screenshotMarkup}</div>` : ""}`;

  renderWorkflowGraph(displayStatus, wf ? wf.current_node : null);
  renderExecutions(executions);
}

function renderWorkflowGraph(taskStatus, currentNode) {
  const order = ["ba_analysis", "human_approval", "dev_implementation", "test_verification"];
  const status = String(taskStatus || "").toUpperCase();
  const nodeName = String(currentNode || "").toLowerCase();
  let activeIdx = order.indexOf(nodeName);
  if (activeIdx < 0) {
    if (nodeName.includes("dev")) activeIdx = 2;
    else if (nodeName.includes("test") || nodeName.includes("qa")) activeIdx = 3;
    else if (nodeName.includes("approval")) activeIdx = 1;
    else if (nodeName.includes("ba") || nodeName.includes("contract") || nodeName.includes("clarification")) activeIdx = 0;
  }
  const isDone = ["COMPLETED", "PLAN_COMPLETED", "ROLLED_BACK", "DONE"].includes(status);
  const isWaiting = ["WAITING_APPROVAL", "WAITING_USER"].includes(status);
  const isPaused = status === "PAUSED";
  const isFailed = ["FAILED", "ERROR", "ESCALATED"].includes(status);
  const isCancelled = status === "CANCELLED";
  if (isWaiting && activeIdx < 0) activeIdx = 1;
  if (activeIdx < 0 && (isFailed || isCancelled || isPaused)) activeIdx = order.length - 1;

  const nodes = document.querySelectorAll("#workflowGraph .wf-node");
  const connectors = document.querySelectorAll("#workflowGraph .wf-connector");

  nodes.forEach((node, idx) => {
    node.classList.remove("active", "done", "paused", "waiting", "failed", "cancelled");
    const badge = node.querySelector(".wf-badge");
    if (isDone || (activeIdx > -1 && idx < activeIdx)) {
      node.classList.add("done");
      badge.textContent = "Xong";
    } else if (idx === activeIdx && isWaiting) {
      node.classList.add("waiting");
      badge.textContent = "Chờ duyệt";
    } else if (idx === activeIdx && isPaused) {
      node.classList.add("paused");
      badge.textContent = "Tạm dừng";
    } else if (idx === activeIdx && isFailed) {
      node.classList.add("failed");
      badge.textContent = "Thất bại";
    } else if (idx === activeIdx && isCancelled) {
      node.classList.add("cancelled");
      badge.textContent = "Đã hủy";
    } else if (idx === activeIdx && !isDone) {
      node.classList.add("active");
      badge.textContent = "Đang chạy";
    } else {
      badge.textContent = "Chưa chạy";
    }
  });

  connectors.forEach((conn, idx) => {
    conn.classList.toggle(
      "flowing",
      !isDone && !isFailed && !isCancelled && activeIdx > idx,
    );
  });
}

function renderExecutions(executions) {
  const box = $("executionsList");
  const liveEvents = state.liveExecutionEvents
    .filter((event) => event.task_id === state.selectedTaskId)
    .map((event) => {
      const eventUsage = Number(event.prompt_tokens || 0) + Number(event.completion_tokens || 0);
      const telemetry = [
        event.model_used ? `Model: ${escapeHtml(event.model_used)}` : "",
        event.latency_ms ? `${(Number(event.latency_ms) / 1000).toFixed(1)}s` : "",
        eventUsage ? `${eventUsage.toLocaleString()} tokens` : "",
        event.cost_usd ? `$${Number(event.cost_usd).toFixed(4)}` : "",
        event.error_code ? `Lỗi: ${escapeHtml(event.error_code)}` : "",
        event.timestamp ? new Date(event.timestamp).toLocaleTimeString("vi-VN") : "",
      ].filter(Boolean).join(" · ");
      return `
    <div class="exec-card">
      <div class="exec-head">
        <span class="exec-agent">${escapeHtml(event.agent_code || "workflow")}</span>
        <span class="status-badge st-${escapeHtml(event.status || "UNKNOWN")}">${escapeHtml(event.status || "UNKNOWN")}</span>
      </div>
      <div class="exec-output">${escapeHtml(event.message || "")}</div>
      <div class="exec-model">${telemetry}</div>
    </div>`;
    });
  if (!executions.length && !liveEvents.length) {
    box.innerHTML = `<div class="empty-state">Chưa có agent nào chạy cho task này.</div>`;
    return;
  }
  const executionCards = executions
    .map(
      (ex) => `
    <div class="exec-card">
      <div class="exec-head">
        <span class="exec-agent">${escapeHtml(ex.instance_label)}</span>
        <span class="status-badge st-${escapeHtml(ex.status)}">${escapeHtml(ex.status)}</span>
      </div>
      <div class="exec-model">Model: ${escapeHtml(ex.model_used)}</div>
      <div class="exec-output">${escapeHtml(ex.output_summary || ex.input_summary || "Đang xử lý...")}</div>
      <div class="exec-model">
        ${Number(ex.usage?.total_tokens || 0).toLocaleString()} tokens ·
        LLM ${(Number(ex.usage?.latency_ms || 0) / 1000).toFixed(1)}s ·
        Agent ${(Number(ex.duration_ms || 0) / 1000).toFixed(1)}s ·
        $${Number(ex.usage?.cost_usd || 0).toFixed(4)}
        ${ex.usage?.failed_requests ? ` · ${Number(ex.usage.failed_requests)} request lỗi` : ""}
      </div>
    </div>`
    )
    .join("");
  box.innerHTML = [...liveEvents, executionCards].join("");
}

/* ---------------- Approvals ---------------- */
function approvalDiffCacheKey(approval) {
  return `${approval.task_id}:${approval.id}`;
}

function invalidateApprovalDiffs(taskId, approvalId) {
  if (approvalId) delete state.approvalDiffs[approvalId];
  if (!taskId) return;
  const taskPrefix = `${taskId}:`;
  for (const cacheKey of Object.keys(state.approvalDiffs)) {
    if (cacheKey.startsWith(taskPrefix)) delete state.approvalDiffs[cacheKey];
  }
}

async function loadApprovalDiff(approval) {
  if (!["DEV_CHANGE_APPROVAL", "QA_RESULT_APPROVAL"].includes(approval.action_type)) {
    return null;
  }
  const cacheKey = approvalDiffCacheKey(approval);
  if (state.approvalDiffs[cacheKey]) {
    return state.approvalDiffs[cacheKey];
  }
  try {
    const diff = await api(`/tasks/${encodeURIComponent(approval.task_id)}/diff`);
    state.approvalDiffs[cacheKey] = diff;
    return diff;
  } catch (error) {
    return { files: [], message: `Không thể tải diff: ${error.message}` };
  }
}

function renderDiffLines(diff) {
  return diff
    .split(/\r?\n/)
    .map((line) => {
      let className = "diff-context";
      if (line.startsWith("+++") || line.startsWith("---")) className = "diff-file-header";
      else if (line.startsWith("+")) className = "diff-added";
      else if (line.startsWith("-")) className = "diff-removed";
      else if (line.startsWith("@@")) className = "diff-hunk";
      return `<span class="diff-line ${className}">${escapeHtml(line || " ")}</span>`;
    })
    .join("");
}

function renderApprovalReview(approval, diff) {
  const action = approval.action_type;
  const qaStatus = approval.payload?.test_status || "";
  const browserQA = approval.payload?.browser_qa;
  const apiContract = approval.payload?.api_contract;
  const browserSummary = browserQA
    ? `\n\nBrowser QA (${browserQA.status || "UNKNOWN"}): ${browserQA.summary || ""}\n` +
      `Console: ${(browserQA.console_errors || []).length}, Page: ${(browserQA.page_errors || []).length}, ` +
      `Network: ${(browserQA.failed_network_requests || []).length}`
    : "";
  const qaReport = `${approval.payload?.test_report || ""}${browserSummary}`;
  const qaFallback =
    action === "BA_SRS_APPROVAL"
      ? "QA sẽ chạy sau khi SRS được duyệt và DEV hoàn tất."
      : action === "DEV_CHANGE_APPROVAL"
        ? "QA sẽ chạy sau khi thay đổi được duyệt."
        : "Chưa có báo cáo QA cho yêu cầu này.";

  let diffContent = `<div class="approval-review-empty">Diff chưa khả dụng ở bước này.</div>`;
  if (diff?.message) {
    diffContent = `<div class="approval-review-empty">${escapeHtml(diff.message)}</div>`;
  } else if (diff?.files?.length) {
    diffContent = diff.files
      .map(
        (file, index) => `
        <details class="diff-file" ${index === 0 ? "open" : ""}>
          <summary>${escapeHtml(file.path)}</summary>
          <pre class="diff-lines" aria-label="Git diff: ${escapeHtml(file.path)}"><code>${renderDiffLines(file.diff)}</code></pre>
        </details>`
      )
      .join("");
    if (diff.truncated) {
      diffContent += `<div class="approval-review-empty">Diff đã được giới hạn để giữ giao diện nhẹ.</div>`;
    }
  }

  const statusClass = qaStatus === "PASS" ? "diff-added" : qaStatus === "FAIL" ? "diff-removed" : "";
  return `
    <div class="approval-review">
      <section class="approval-review-panel" aria-label="Git diff của task">
        <div class="approval-review-title">Git diff${diff?.files?.length ? ` · ${diff.files.length} file` : ""}</div>
        <div class="approval-diff-list">${diffContent}</div>
      </section>
      <section class="approval-review-panel" aria-label="Kết quả QA">
        <div class="approval-review-title">QA <span class="${statusClass}">${escapeHtml(qaStatus || "CHƯA CHẠY")}</span></div>
        <pre class="approval-qa-log">${escapeHtml(qaReport || qaFallback)}</pre>
      </section>
      ${apiContract?.endpoints?.length ? `<section class="approval-review-panel" aria-label="Shared API contract"><div class="approval-review-title">Shared API Contract</div><pre class="approval-qa-log">${escapeHtml(JSON.stringify(apiContract, null, 2))}</pre></section>` : ""}
    </div>`;
}

async function loadApprovals() {
  state.approvals = await api("/approvals");
  const badge = $("approvalBadge");
  if (state.approvals.length) {
    badge.textContent = state.approvals.length;
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  const box = $("approvalsList");
  if (!state.approvals.length) {
    box.innerHTML = `<div class="empty-state">Không có yêu cầu phê duyệt nào đang chờ.</div>`;
    return;
  }
  const cards = await Promise.all(state.approvals.map(async (ap) => {
        const isClarification = ap.action_type === "BA_CLARIFICATION_REQUIRED";
        const diff = isClarification ? null : await loadApprovalDiff(ap);
        const preview =
          (isClarification && ap.payload?.clarification_questions?.length
            ? ap.payload.clarification_questions.map((question, index) => `${index + 1}. ${question}`).join("\n")
            : "") ||
          ap.payload?.srs_summary ||
          ap.payload?.dev_summary ||
          (!ap.payload?.test_report && JSON.stringify(ap.payload, null, 2)) ||
          "";
        return `
    <div class="approval-card">
      <div class="exec-head">
        <strong>${escapeHtml(ap.project_code || "Project")} — ${escapeHtml(ap.task_title || ap.action_type)}</strong>
        <span class="status-badge st-AP_PENDING">${escapeHtml(ap.action_type)}</span>
      </div>
      <div class="mono-label">Yêu cầu bởi: ${escapeHtml(ap.requested_by_agent)}</div>
      ${preview ? `<div class="approval-preview">${escapeHtml(preview)}</div>` : ""}
      ${renderApprovalReview(ap, diff)}
      ${
        isClarification
          ? `<label class="env-field">
              <span class="mono-label">CÂU TRẢ LỜI CỦA BẠN</span>
              <textarea class="textarea-input" rows="3" data-clarification-answer="${ap.id}" aria-label="Trả lời câu hỏi BA"></textarea>
            </label>
            <div class="approval-actions">
              <button class="btn btn-primary btn-sm" data-clarify-id="${ap.id}" data-task-id="${ap.task_id}">Gửi trả lời</button>
            </div>`
          : `<div class="approval-actions">
              <button class="btn btn-danger btn-sm" data-decide="REJECTED" data-id="${ap.id}">Từ chối</button>
              <button class="btn btn-emerald btn-sm" data-decide="APPROVED" data-id="${ap.id}">Phê duyệt</button>
            </div>`
      }
    </div>`;
      }));
  box.innerHTML = cards.join("");

  box.querySelectorAll("[data-decide]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const approval = state.approvals.find((item) => item.id === btn.dataset.id);
      await api(`/approvals/${btn.dataset.id}/decide`, {
        method: "POST",
        body: JSON.stringify({ decision: btn.dataset.decide, decided_by_user: 1 }),
      });
      if (approval) invalidateApprovalDiffs(approval.task_id, approval.id);
      toast(`Đã ${btn.dataset.decide === "APPROVED" ? "phê duyệt" : "từ chối"}`);
      await Promise.all([loadApprovals(), loadTasks()]);
    });
  });
  box.querySelectorAll("[data-clarify-id]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const answerInput = box.querySelector(`[data-clarification-answer="${btn.dataset.clarifyId}"]`);
      const answers = answerInput.value.trim();
      if (!answers) return toast("Hãy nhập câu trả lời trước.", true);
      try {
        await api(`/tasks/${btn.dataset.taskId}/clarify`, {
          method: "POST",
          body: JSON.stringify({ answers, actor_id: 1 }),
        });
        invalidateApprovalDiffs(btn.dataset.taskId, btn.dataset.clarifyId);
        toast("Đã gửi câu trả lời cho BA.");
        await Promise.all([loadApprovals(), loadTasks()]);
      } catch (error) {
        toast(error.message, true);
      }
    });
  });
}

/* ---------------- Workspace Browser ---------------- */
async function loadWorkspaceFiles() {
  if (!state.activeProjectCode) return;
  try {
    const data = await api(`/workspace/${encodeURIComponent(state.activeProjectCode)}/files`);
    state.files = data.files || [];
  } catch (_) {
    state.files = [];
  }
  const tree = $("fileTree");
  if (!state.files.length) {
    tree.innerHTML = `<div class="empty-state">Workspace trống.</div>`;
    return;
  }
  tree.innerHTML = state.files
    .map(
      (f) => `
    <div class="file-item ${state.currentFile === f.path ? "active" : ""}" data-path="${escapeHtml(f.path)}">
      <span>${escapeHtml(f.path)}</span>
      <span class="mono-label">${(f.size / 1024).toFixed(1)}KB</span>
    </div>`
    )
    .join("");

  tree.querySelectorAll(".file-item").forEach((item) => {
    item.addEventListener("click", () => openWorkspaceFile(item.dataset.path));
  });
}

async function openWorkspaceFile(path) {
  state.currentFile = path;
  state.previewHtml = false;
  $("htmlPreviewFrame").classList.add("hidden");
  $("viewerBody").classList.remove("hidden");

  document.querySelectorAll(".file-item").forEach((el) => el.classList.toggle("active", el.dataset.path === path));
  const data = await api(`/workspace/${encodeURIComponent(state.activeProjectCode)}/file?path=${encodeURIComponent(path)}`);
  $("viewerPathLabel").textContent = data.path;
  $("viewerTitle").textContent = `${data.ext.toUpperCase() || "FILE"} (${(data.size / 1024).toFixed(1)} KB)`;
  $("viewerBody").innerHTML = `<pre>${escapeHtml(data.content)}</pre>`;

  const previewBtn = $("btnTogglePreview");
  if (["html", "htm"].includes(data.ext)) {
    previewBtn.classList.remove("hidden");
    previewBtn.textContent = "Xem Preview HTML";
  } else {
    previewBtn.classList.add("hidden");
  }
}

/* ---------------- Agents & Models (Phase 2) ---------------- */
const TEAM_MODEL_ROLES = [
  ["BA", "BA_MODEL", "BA_FALLBACK_MODEL", "Phân tích nghiệp vụ"],
  ["DEV", "DEV_MODEL", "DEV_FALLBACK_MODEL", "Phát triển"],
  ["QA", "QA_MODEL", "QA_FALLBACK_MODEL", "Kiểm thử (TEST)"],
];

function modelRouteLabel(alias) {
  const model = state.models.find((item) => item.alias === alias);
  return model
    ? `${model.alias} · ${model.provider} · ${model.model}`
    : alias
      ? `Model tùy chỉnh · ${alias}`
      : "Chưa cấu hình";
}

async function loadAgentsAndModels() {
  const [models, agents, settings] = await Promise.all([
    api("/models"),
    api("/agents"),
    api("/settings"),
  ]);
  state.models = models;
  state.agents = agents;
  state.runtimeSettings = settings;

  const modelOptions = models
    .map((model) => `<option value="${escapeHtml(model.alias)}">${escapeHtml(model.alias)} · ${escapeHtml(model.provider)} / ${escapeHtml(model.model)}</option>`)
    .join("");
  $("teamModelsGrid").innerHTML = `
    <datalist id="teamModelAliases">${modelOptions}</datalist>
    ${TEAM_MODEL_ROLES.map(([role, modelKey, fallbackKey, label]) => {
      const selectedModel = settings.models[modelKey] || "";
      const selectedFallback = settings.fallback_models?.[fallbackKey] || "";
      return `
        <div class="team-model-card" data-team-role="${role}">
          <div class="team-model-card-heading">
            <div>
              <span class="mono-label">${role} · ${label}</span>
              <div class="brand-sub">Model chính và model dự phòng của nhóm</div>
            </div>
          </div>
          <label class="env-field">
            <span class="mono-label">MODEL CHÍNH</span>
            <div class="team-model-input-row">
              <input class="text-input" data-team-model="${modelKey}" list="teamModelAliases" value="${escapeHtml(selectedModel)}" maxlength="128" autocomplete="off" />
              <button type="button" class="btn btn-ghost btn-sm" data-test-team-model="${role}">Test model</button>
            </div>
            <span class="model-route brand-sub" data-team-model-route="${modelKey}">${escapeHtml(modelRouteLabel(selectedModel))}</span>
          </label>
          <label class="env-field">
            <span class="mono-label">FALLBACK</span>
            <input class="text-input" data-team-model="${fallbackKey}" list="teamModelAliases" value="${escapeHtml(selectedFallback)}" maxlength="128" autocomplete="off" placeholder="Để trống: dùng fallback riêng của Agent" />
            <span class="model-route brand-sub" data-team-model-route="${fallbackKey}">${escapeHtml(selectedFallback ? modelRouteLabel(selectedFallback) : "Đang dùng fallback riêng của từng Agent")}</span>
          </label>
          <div class="model-test-status brand-sub" data-team-model-test-status="${role}" role="status" aria-live="polite"></div>
        </div>`;
    }).join("")}`;

  document.querySelectorAll("[data-team-model]").forEach((input) => {
    input.addEventListener("input", () => {
      const value = input.value.trim();
      const route = document.querySelector(`[data-team-model-route="${input.dataset.teamModel}"]`);
      route.textContent = input.dataset.teamModel.endsWith("_FALLBACK_MODEL") && !value
        ? "Đang dùng fallback riêng của từng Agent"
        : modelRouteLabel(value);
    });
  });
  document.querySelectorAll("[data-test-team-model]").forEach((button) => {
    button.addEventListener("click", () => testTeamModel(button));
  });

  const grid = $("agentsGrid");
  grid.innerHTML = agents
    .map(
      (a) => {
        const role = a.team === "TEST" ? "QA" : a.team;
        const modelKey = `${role}_MODEL`;
        const fallbackKey = `${role}_FALLBACK_MODEL`;
        const primary = settings.models[modelKey] || a.default_model_alias;
        const fallback = settings.fallback_models?.[fallbackKey] || a.fallback_model_alias;
        return `
    <div class="agent-card" data-code="${escapeHtml(a.code)}">
      <div class="agent-head">
        <div>
          <div class="agent-code">${escapeHtml(a.code)}</div>
          <div class="brand-sub">${escapeHtml(a.role_name)} • ${escapeHtml(a.team)}</div>
        </div>
        <label class="mono-label"><input type="checkbox" class="agent-active" ${a.is_active ? "checked" : ""} /> Active</label>
      </div>
      <div class="agent-model-summary">
        <div><span class="mono-label">MODEL</span><span>${escapeHtml(modelRouteLabel(primary))}</span></div>
        <div><span class="mono-label">FALLBACK</span><span>${escapeHtml(modelRouteLabel(fallback))}</span></div>
      </div>
      <textarea class="textarea-input agent-prompt">${escapeHtml(a.system_prompt || "")}</textarea>
      <div class="approval-actions">
        <button class="btn btn-primary btn-sm save-agent-btn">Lưu cấu hình</button>
      </div>
    </div>`;
      }
    )
    .join("");

  grid.querySelectorAll(".agent-card").forEach((card) => {
    card.querySelector(".save-agent-btn").addEventListener("click", async () => {
      const code = card.dataset.code;
      await api(`/agents/${encodeURIComponent(code)}`, {
        method: "PATCH",
        body: JSON.stringify({
          system_prompt: card.querySelector(".agent-prompt").value,
          is_active: card.querySelector(".agent-active").checked,
          actor_id: "web-owner",
        }),
      });
      toast(`Đã cập nhật agent ${code}`);
    });
  });
}

async function testTeamModel(button) {
  const role = button.dataset.testTeamModel;
  const card = button.closest(".team-model-card");
  const modelInput = card.querySelector(`[data-team-model="${role}_MODEL"]`);
  const fallbackInput = card.querySelector(`[data-team-model="${role}_FALLBACK_MODEL"]`);
  const status = card.querySelector(`[data-team-model-test-status="${role}"]`);
  const model = modelInput.value.trim();
  if (!model) {
    status.textContent = "Nhập model chính trước khi kiểm tra.";
    status.className = "model-test-status brand-sub test-error";
    return;
  }
  button.disabled = true;
  status.className = "model-test-status brand-sub";
  status.textContent = `Đang kiểm tra ${model}…`;
  const defaultAgentCode = { BA: "ba_lead", DEV: "dev_lead", QA: "qa_lead" }[role];
  const fallbackModel = fallbackInput.value.trim() ||
    state.agents.find((agent) => agent.code === defaultAgentCode)?.fallback_model_alias ||
    null;
  try {
    const result = await api("/settings/test-llm", {
      method: "POST",
      body: JSON.stringify({
        role,
        model,
        fallback_model: fallbackModel,
      }),
    });
    status.classList.add(result.ok ? "test-ok" : "test-error");
    if (!result.ok) {
      status.textContent = result.reason;
    } else if (result.model_used && result.model_used !== model) {
      status.textContent = `Model chính lỗi; fallback hoạt động · ${result.provider} / ${result.model_used} · ${result.latency_ms}ms`;
    } else {
      status.textContent = `Kết nối OK · ${result.provider} / ${result.model_used || model} · ${result.latency_ms}ms`;
    }
  } catch (error) {
    status.classList.add("test-error");
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function saveTeamModelSettings() {
  const models = {};
  const fallback_models = {};
  TEAM_MODEL_ROLES.forEach(([role, modelKey, fallbackKey]) => {
    const card = document.querySelector(`[data-team-role="${role}"]`);
    models[modelKey] = card.querySelector(`[data-team-model="${modelKey}"]`).value.trim();
    fallback_models[fallbackKey] = card.querySelector(`[data-team-model="${fallbackKey}"]`).value.trim();
  });
  $("btnSaveAgentModels").disabled = true;
  $("teamModelsStatus").textContent = "Đang lưu cấu hình model…";
  try {
    await api("/settings", {
      method: "PUT",
      body: JSON.stringify({ models, fallback_models }),
    });
    toast("Đã lưu model chính và fallback cho BA, DEV, TEST.");
    await loadAgentsAndModels();
  } catch (error) {
    $("teamModelsStatus").textContent = error.message;
    throw error;
  } finally {
    $("btnSaveAgentModels").disabled = false;
  }
}

/* ---------------- Observability ---------------- */
async function loadMetrics() {
  const m = await api("/metrics");
  $("sideTasksCount").textContent = m.tasks;
  $("sideExecsCount").textContent = m.agent_executions;
  $("topCostVal").textContent = `$${m.total_cost_usd.toFixed(4)}`;
  $("obsProjects").textContent = m.projects;
  $("obsTasks").textContent = m.tasks;
  $("obsExecs").textContent = m.agent_executions;
  $("obsCost").textContent = `$${m.total_cost_usd.toFixed(4)}`;
}

async function loadLogs() {
  const q = state.activeProjectCode ? `?project_code=${encodeURIComponent(state.activeProjectCode)}&limit=50` : "?limit=50";
  const rows = await api(`/logs${q}`);
  $("logsTableBody").innerHTML = rows
    .map(
      (r) => `
    <tr>
      <td>${r.created_at ? new Date(r.created_at).toLocaleTimeString("vi-VN") : "—"}</td>
      <td>${escapeHtml(r.actor_type)}:${escapeHtml(r.actor_id)}</td>
      <td class="cyan">${escapeHtml(r.action)}</td>
      <td>${escapeHtml(r.target_resource)}</td>
    </tr>`
    )
    .join("");
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

/* ---------------- .env Settings ---------------- */
const GROUP_TITLES = {
  llm: { title: "LLM API Keys & Gateway", accent: "accent-indigo" },
  telegram: { title: "Telegram Bot & User ID", accent: "accent-cyan" },
  platform: { title: "Platform & Bảo Mật", accent: "accent-emerald" },
};
const PROVIDER_CHECKS = [
  ["groq", "Groq"],
  ["gemini", "Gemini"],
  ["openai", "OpenAI"],
  ["anthropic", "Anthropic"],
  ["ninerouter", "NineRouter"],
  ["litellm", "LiteLLM"],
];
async function loadEnvConfig() {
  const data = await api("/env");
  $("envPathHint").textContent = `File: ${data.env_path} (${data.env_exists ? "đã tồn tại" : "sẽ tự tạo mới khi lưu"})`;
  const groups = { llm: [], telegram: [], platform: [] };
  (data.fields || []).forEach((f) => {
    (groups[f.group] || groups.platform).push(f);
  });

  $("envSettingsGrid").innerHTML = Object.entries(groups)
    .map(([gKey, fields]) => {
      const meta = GROUP_TITLES[gKey];
      return `
      <div class="settings-card">
        <div>
          <span class="mono-label ${meta.accent}">${gKey.toUpperCase()}</span>
          <h3 style="font-size:15px;margin-top:2px;">${meta.title}</h3>
        </div>
        ${fields
          .map(
            (f) => `
          <div class="env-field">
            <div class="env-field-head">
              <label class="mono-label" for="env_${f.key}">${escapeHtml(f.label)}</label>
              <span class="env-key">${f.key}</span>
            </div>
            <input
              id="env_${f.key}"
              data-env-key="${f.key}"
              type="${f.secret && f.group !== "llm" ? "password" : "text"}"
              class="text-input"
              value="${escapeHtml(f.value || "")}"
              placeholder="${escapeHtml(f.placeholder || "")}"
              autocomplete="off"
            />
          </div>`
          )
          .join("")}
        ${gKey === "llm" ? `
          <div class="provider-tests">
            <div>
              <span class="mono-label accent-cyan">KIỂM TRA API KEY PROVIDER · KHÔNG TEST MODEL</span>
              <div class="brand-sub">Dùng key đã lưu trong .env; thao tác này chỉ đọc danh sách model, không gọi model.</div>
            </div>
            ${PROVIDER_CHECKS.map(([provider, label]) => `
              <div class="provider-test-row" data-provider-row="${provider}">
                <button type="button" class="btn btn-ghost btn-sm" data-test-provider="${provider}">Kiểm tra API key ${label}</button>
                <span class="provider-test-status brand-sub" role="status" aria-live="polite"></span>
              </div>`).join("")}
          </div>` : ""}
      </div>`;
    })
    .join("");

  document.querySelectorAll("[data-test-provider]").forEach((button) => {
    button.addEventListener("click", () => testProvider(button));
  });
}

async function testProvider(button) {
  const provider = button.dataset.testProvider;
  const row = button.closest("[data-provider-row]");
  const status = row.querySelector(".provider-test-status");
  row.querySelector("details")?.remove();
  button.disabled = true;
  status.className = "provider-test-status brand-sub";
  status.textContent = "Đang kiểm tra API key…";
  try {
    const result = await api("/settings/test-provider", {
      method: "POST",
      body: JSON.stringify({ provider }),
    });
    status.classList.add(result.ok ? "test-ok" : "test-error");
    if (!result.ok) {
      status.textContent = result.reason;
      return;
    }
    status.textContent = `Kết nối OK · ${result.model_count} model khả dụng`;
    if (result.models.length) {
      const details = document.createElement("details");
      details.className = "provider-model-list";
      const summary = document.createElement("summary");
      summary.textContent = "Xem danh sách model";
      details.append(summary);
      const list = document.createElement("div");
      list.className = "provider-model-items";
      result.models.slice(0, 30).forEach((model) => {
        const item = document.createElement("code");
        item.textContent = model;
        list.append(item);
      });
      details.append(list);
      row.append(details);
    }
  } catch (error) {
    status.classList.add("test-error");
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function loadRuntimeSettings() {
  const data = await api("/settings");
  state.runtimeSettings = data;
  const limits = Object.entries(data.limits || {}).map(([key, value]) => `
    <label class="env-field">
      <span class="mono-label">${escapeHtml(key)}</span>
      <input class="text-input" data-runtime-limit="${escapeHtml(key)}" value="${escapeHtml(value)}" ${key === "BROWSER_QA_CHANNEL" ? 'list="browserChannels"' : 'type="number"'} />
    </label>`).join("");
  $("runtimeSettingsGrid").innerHTML = `
    <div class="settings-card"><h3>Giới hạn vận hành</h3>${limits}<datalist id="browserChannels"><option value="chrome"><option value="msedge"></datalist></div>`;
  const mcpGroups = Object.entries(data.mcp_env || {}).map(([slug, env]) => `
    <div class="settings-card">
      <h3>${escapeHtml(slug)}</h3>
      ${Object.entries(env).map(([key, value]) => `
        <label class="env-field">
          <span class="mono-label">${escapeHtml(key)} · ${value.is_set ? "ĐÃ CẤU HÌNH" : "CHƯA CẤU HÌNH"}</span>
          <input type="password" class="text-input" data-mcp-env-slug="${escapeHtml(slug)}" data-mcp-env-key="${escapeHtml(key)}" placeholder="${escapeHtml(value.masked || "Nhập secret; để trống giữ nguyên")}" autocomplete="new-password" />
        </label>`).join("")}
    </div>`).join("");
  $("mcpEnvSettings").innerHTML = mcpGroups || `<div class="empty-state">Chưa có MCP nào cần biến môi trường.</div>`;
  $("runtimeSettingsStatus").textContent = "";
}

async function saveRuntimeSettings() {
  const limits = {};
  const mcp_env = {};
  document.querySelectorAll("[data-runtime-limit]").forEach((input) => {
    limits[input.dataset.runtimeLimit] = input.value;
  });
  document.querySelectorAll("[data-mcp-env-key]").forEach((input) => {
    const slug = input.dataset.mcpEnvSlug;
    mcp_env[slug] ||= {};
    mcp_env[slug][input.dataset.mcpEnvKey] = input.value;
  });
  const data = await api("/settings", {
    method: "PUT",
    body: JSON.stringify({ limits, mcp_env }),
  });
  state.runtimeSettings = data;
  $("runtimeSettingsStatus").textContent = "Đã lưu cục bộ; cấu hình mới áp dụng cho task tiếp theo.";
  toast("Đã lưu runtime settings.");
  await loadRuntimeSettings();
}

async function loadPromptTemplates() {
  const templates = await api("/tasks/prompt-templates");
  const select = $("promptTemplateSelect");
  select.innerHTML = `<option value="">Tự viết prompt</option>` + templates.map((item, index) =>
    `<option value="${index}">${escapeHtml(item.name)}</option>`
  ).join("");
  select.onchange = () => {
    const item = templates[Number(select.value)];
    if (!item) return;
    $("taskDesc").value = item.prompt;
    if (!$("taskTitle").value.trim()) $("taskTitle").value = item.name;
  };
}

async function saveEnvConfig() {
  const values = {};
  document.querySelectorAll("[data-env-key]").forEach((inp) => {
    values[inp.dataset.envKey] = inp.value;
  });
  const res = await api("/env", {
    method: "PUT",
    body: JSON.stringify({ values }),
  });
  if (values.INTERNAL_API_TOKEN && !values.INTERNAL_API_TOKEN.startsWith("••••")) {
    state.token = values.INTERNAL_API_TOKEN.trim();
    localStorage.setItem(STORAGE_KEY, state.token);
  }
  $("envSetupBadge").classList.add("hidden");
  toast(`Đã lưu ${res.updated_keys.length} biến vào .env & áp dụng ngay!`);
  await loadEnvConfig();
}

/* ---------------- Bootstrap & Events ---------------- */
async function refreshAll() {
  await loadProjects();
  await Promise.all([
    loadTasks(),
    loadEpics().catch((error) => {
      const epicList = $("epicList");
      if (epicList) {
        epicList.innerHTML = `<div class="empty-state">${escapeHtml(error.message)}</div>`;
      }
    }),
    loadApprovals(),
    loadMetrics(),
    loadWorkspaceFiles(),
    loadAgentsAndModels(),
    loadLogs(),
    loadEnvConfig(),
    loadCapabilities(),
    loadPromptTemplates(),
    loadRuntimeSettings().catch((error) => {
      $("runtimeSettingsStatus").textContent = error.message;
    }),
  ]);
}

function bindEvents() {
  document.querySelectorAll("#mainNav .nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#mainNav .nav-item").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-view").forEach((v) => v.classList.remove("active"));
      btn.classList.add("active");
      $(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  $("btnToggleTaskForm").addEventListener("click", () => {
    state.taskFormTouched = true;
    setTaskFormExpanded($("taskFormBody").hidden);
  });
  document.querySelectorAll("[data-task-filter]").forEach((button) => {
    button.addEventListener("click", () => {
      state.taskStatusFilter = button.dataset.taskFilter;
      document.querySelectorAll("[data-task-filter]").forEach((item) => {
        const selected = item === button;
        item.classList.toggle("active", selected);
        item.setAttribute("aria-pressed", String(selected));
      });
      renderTaskList();
    });
  });
  $("taskSearch").addEventListener("input", (event) => {
    state.taskSearch = event.target.value;
    renderTaskList();
  });
  $("btnClearTaskSearch").addEventListener("click", () => {
    state.taskSearch = "";
    $("taskSearch").value = "";
    renderTaskList();
    $("taskSearch").focus();
  });
  document.querySelectorAll("[data-settings-panel]").forEach((button) => {
    button.addEventListener("click", () => {
      const selectedPanel = button.dataset.settingsPanel;
      document.querySelectorAll("[data-settings-panel]").forEach((tab) => {
        const selected = tab === button;
        tab.classList.toggle("active", selected);
        tab.setAttribute("aria-selected", String(selected));
      });
      document.querySelectorAll(".settings-subpanel").forEach((panel) => {
        panel.hidden = panel.id !== selectedPanel;
        panel.classList.toggle("active", panel.id === selectedPanel);
      });
    });
  });

  document.querySelectorAll("[data-control-list]").forEach((button) => {
    button.addEventListener("click", () => setControlListView(button.dataset.controlList));
  });
  $("btnOpenEpicForm").addEventListener("click", () => {
    $("epicForm").classList.remove("hidden");
    $("epicAutonomyMode").value =
      state.projects.find((project) => project.code === state.activeProjectCode)?.autonomy_mode || "A";
    setControlListView("epics");
    $("epicTitle").focus();
  });
  $("btnCloseEpicForm").addEventListener("click", () => {
    $("epicForm").classList.add("hidden");
  });
  $("epicForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!activeProjectId()) return toast("Hãy tạo hoặc chọn dự án trước.", true);
    const rawTokenLimit = $("epicMaxTokens").value.trim();
    const button = $("btnSubmitEpic");
    button.disabled = true;
    try {
      await api("/epics", {
        method: "POST",
        body: JSON.stringify({
          project_id: activeProjectId(),
          title: $("epicTitle").value.trim(),
          raw_prompt: $("epicPrompt").value.trim(),
          autonomy_mode: $("epicAutonomyMode").value,
          max_tokens_per_subtask: rawTokenLimit ? Number(rawTokenLimit) : null,
          auto_split: true,
        }),
      });
      $("epicForm").reset();
      $("epicForm").classList.add("hidden");
      setControlListView("epics");
      await loadEpics();
      toast("Đã tách Epic. Duyệt kế hoạch để bắt đầu.");
    } catch (error) {
      toast(error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  $("projectSelect").addEventListener("change", async (e) => {
    state.activeProjectCode = e.target.value;
    state.selectedTaskId = null;
    state.taskSearch = "";
    $("taskSearch").value = "";
    localStorage.setItem("aiteam_active_project", state.activeProjectCode);
    syncModeUI();
    await Promise.all([loadTasks(), loadEpics(), loadWorkspaceFiles(), loadLogs(), loadCapabilities()]);
  });

  document.querySelectorAll("#modeSwitcher .seg-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!state.activeProjectCode) return;
      await api(`/projects/${encodeURIComponent(state.activeProjectCode)}/mode`, {
        method: "PATCH",
        body: JSON.stringify({ autonomy_mode: btn.dataset.mode, actor_id: "web-owner" }),
      });
      toast(`Đã chuyển sang Mode ${btn.dataset.mode}`);
      await loadProjects();
    });
  });

  $("taskForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.activeProjectCode) return toast("Hãy tạo hoặc chọn dự án trước", true);
    const created = await api("/tasks", {
      method: "POST",
      body: JSON.stringify({
        project_code: state.activeProjectCode,
        title: $("taskTitle").value.trim(),
        description: $("taskDesc").value.trim() || $("taskTitle").value.trim(),
        assigned_team: $("taskTeam").value || null,
        plan_only: $("planOnlyCheckbox").checked,
        actor_id: "web-owner",
      }),
    });
    $("taskTitle").value = "";
    $("taskDesc").value = "";
    $("planOnlyCheckbox").checked = false;
    state.taskFormTouched = true;
    setTaskFormExpanded(false);
    toast("Đã khởi chạy Task!");
    await loadTasks();
    selectTask(created.id);
  });

  $("btnPauseTask").addEventListener("click", async () => {
    if (!state.selectedTaskId) return;
    await api(`/tasks/${state.selectedTaskId}/pause?actor_id=web-owner`, { method: "POST" });
    await loadTaskDetails(state.selectedTaskId);
  });
  $("btnResumeTask").addEventListener("click", async () => {
    if (!state.selectedTaskId) return;
    await api(`/tasks/${state.selectedTaskId}/resume?actor_id=web-owner`, { method: "POST" });
    await loadTaskDetails(state.selectedTaskId);
  });
  $("btnRetryTask").addEventListener("click", async () => {
    if (!state.selectedTaskId) return;
    try {
      await api(`/tasks/${state.selectedTaskId}/retry?actor_id=web-owner`, { method: "POST" });
      toast("Đã xếp task để tiếp tục từ checkpoint gần nhất.");
      await Promise.all([loadTasks(), loadTaskDetails(state.selectedTaskId)]);
    } catch (error) {
      toast(error.message, true);
    }
  });
  $("btnCancelTask").addEventListener("click", async () => {
    if (!state.selectedTaskId) return;
    await api(`/tasks/${state.selectedTaskId}/cancel?actor_id=web-owner`, { method: "POST" });
    await loadTaskDetails(state.selectedTaskId);
  });
  $("btnRollbackTask").addEventListener("click", async () => {
    if (!state.selectedTaskId || !window.confirm("Chỉ hoàn tác commit của task trên nhánh local hiện tại. Tiếp tục?")) return;
    try {
      await api(`/tasks/${state.selectedTaskId}/rollback`, {
        method: "POST",
        body: JSON.stringify({ confirm: true, actor_id: "web-owner" }),
      });
      toast("Đã hoàn tác task trên nhánh local.");
      await Promise.all([loadTasks(), loadTaskDetails(state.selectedTaskId)]);
    } catch (error) {
      toast(error.message, true);
    }
  });
  $("btnCopyPrSummary").addEventListener("click", async () => {
    if (!state.selectedTaskId) return;
    try {
      const result = await api(`/tasks/${state.selectedTaskId}/pr-summary`);
      if (navigator.clipboard?.writeText) {
        try {
          await navigator.clipboard.writeText(result.markdown);
        } catch (_) {
          copyTextFallback(result.markdown);
        }
      } else {
        copyTextFallback(result.markdown);
      }
      toast("Đã copy PR Summary.");
    } catch (error) {
      toast(error.message, true);
    }
  });

  $("btnTogglePreview").addEventListener("click", () => {
    state.previewHtml = !state.previewHtml;
    const frame = $("htmlPreviewFrame");
    const body = $("viewerBody");
    if (state.previewHtml) {
      frame.src = `/api/v1/workspace/${encodeURIComponent(state.activeProjectCode)}/file?path=${encodeURIComponent(state.currentFile)}&raw=true&token=${encodeURIComponent(state.token)}`;
      frame.classList.remove("hidden");
      body.classList.add("hidden");
      $("btnTogglePreview").textContent = "Xem Mã Nguồn";
    } else {
      frame.classList.add("hidden");
      body.classList.remove("hidden");
      $("btnTogglePreview").textContent = "Xem Preview HTML";
    }
  });

  $("btnRefreshTasks").addEventListener("click", () => Promise.all([loadTasks(), loadEpics()]));
  $("btnRefreshCapabilities").addEventListener("click", () => loadCapabilities().catch((err) => toast(err.message, true)));
  $("btnRefreshApprovals").addEventListener("click", loadApprovals);
  $("btnRefreshFiles").addEventListener("click", loadWorkspaceFiles);
  $("btnRefreshAgents").addEventListener("click", loadAgentsAndModels);
  $("btnSaveAgentModels").addEventListener("click", () => saveTeamModelSettings().catch((err) => toast(err.message, true)));
  $("btnRefreshLogs").addEventListener("click", loadLogs);
  $("btnReloadEnv").addEventListener("click", loadEnvConfig);
  $("btnSaveEnv").addEventListener("click", () => saveEnvConfig().catch((err) => toast(err.message, true)));
  $("btnSaveSettings").addEventListener("click", () => saveRuntimeSettings().catch((err) => toast(err.message, true)));
  $("capabilityInstallForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const preview = await api("/capabilities/preview-install", {
        method: "POST",
        body: JSON.stringify({ source_url: $("capabilitySourceUrl").value.trim() }),
      });
      renderCapabilityPreview(preview);
    } catch (error) {
      toast(error.message, true);
    }
  });

  $("btnTokenModal").addEventListener("click", openTokenModal);
  $("btnThemeToggle").addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light", true);
  });
  $("closeTokenModal").addEventListener("click", closeTokenModal);
  $("saveTokenBtn").addEventListener("click", async () => {
    state.token = $("tokenInput").value.trim();
    localStorage.setItem(STORAGE_KEY, state.token);
    closeTokenModal();
    connectSSE();
    await refreshAll();
  });

  $("btnNewProject").addEventListener("click", () => $("projectModal").classList.remove("hidden"));
  $("closeProjectModal").addEventListener("click", () => $("projectModal").classList.add("hidden"));
  $("btnProjectGitHub").addEventListener("click", () => {
    const project = state.projects.find((item) => item.code === state.activeProjectCode);
    if (!project) return;
    $("gitRepoProjectName").textContent = `${project.name} (${project.code})`;
    $("gitRepoUrl").value = project.git_repo_url || "";
    $("gitRepoModal").classList.remove("hidden");
  });
  $("closeGitRepoModal").addEventListener("click", () => $("gitRepoModal").classList.add("hidden"));
  $("gitRepoForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const projectCode = state.activeProjectCode;
    if (!projectCode) return;
    const button = $("btnSaveGitRepo");
    button.disabled = true;
    try {
      const gitRepoUrl = $("gitRepoUrl").value.trim();
      await api(`/projects/${encodeURIComponent(projectCode)}/git-repository`, {
        method: "PATCH",
        body: JSON.stringify({
          git_repo_url: gitRepoUrl || null,
          actor_id: "web-owner",
        }),
      });
      $("gitRepoModal").classList.add("hidden");
      await loadProjects();
      toast(gitRepoUrl ? "Đã lưu liên kết GitHub cho dự án." : "Đã gỡ liên kết GitHub.");
    } catch (error) {
      toast(error.message, true);
    } finally {
      button.disabled = false;
    }
  });
  $("newProjectForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const proj = await api("/projects", {
      method: "POST",
      body: JSON.stringify({
        code: $("newProjCode").value.trim(),
        name: $("newProjName").value.trim(),
        description: $("newProjDesc").value.trim() || null,
        autonomy_mode: $("newProjMode").value,
      }),
    });
    state.activeProjectCode = proj.code;
    $("projectModal").classList.add("hidden");
    $("newProjectForm").reset();
    toast(`Đã tạo dự án ${proj.code}`);
    await refreshAll();
  });
}

function setTaskFormExpanded(expanded) {
  const body = $("taskFormBody");
  const button = $("btnToggleTaskForm");
  body.hidden = !expanded;
  button.setAttribute("aria-expanded", String(expanded));
  button.textContent = expanded ? "Thu gọn" : "Tạo task";
}

async function bootstrap() {
  initializeTheme();
  bindEvents();
  try {
    const statusRes = await fetch("/api/v1/setup/status");
    if (statusRes.ok) {
      const st = await statusRes.json();
      state.authRequired = st.auth_required !== false;
      $("btnTokenModal").hidden = !state.authRequired;
      if (!state.token && st.using_default_token && st.default_token) {
        state.token = st.default_token;
        localStorage.setItem(STORAGE_KEY, state.token);
      }
      if (!st.env_exists || !st.has_llm_key) {
        $("envSetupBadge").classList.remove("hidden");
        toast("Chưa có API Key LLM — mở Cấu Hình > API keys & .env để thiết lập.");
      }
    }
  } catch (_) {}

  if (state.authRequired && !state.token) {
    openTokenModal();
  } else {
    connectSSE();
    refreshAll().catch((err) => toast(err.message, true));
  }
}

bootstrap();
