const STORAGE_KEY = "aiteam_internal_token";

const state = {
  token: localStorage.getItem(STORAGE_KEY) || "",
  projects: [],
  activeProjectCode: localStorage.getItem("aiteam_active_project") || "",
  tasks: [],
  selectedTaskId: null,
  selectedExecutions: [],
  liveExecutionEvents: [],
  models: [],
  agents: [],
  approvals: [],
  approvalDiffs: {},
  files: [],
  currentFile: null,
  previewHtml: false,
  sse: null,
};

const $ = (id) => document.getElementById(id);

function toast(msg, isError = false) {
  const el = document.createElement("div");
  el.className = "toast";
  el.style.borderColor = isError ? "rgba(244,63,94,0.6)" : "rgba(56,189,248,0.5)";
  el.textContent = msg;
  $("toastContainer").appendChild(el);
  setTimeout(() => el.remove(), 3800);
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
  if (!state.token) return;

  const dot = $("sseDot");
  const txt = $("sseStatusText");
  dot.className = "live-dot";
  txt.textContent = "CONNECTING";

  const es = new EventSource(`/api/v1/events/stream?token=${encodeURIComponent(state.token)}`);
  state.sse = es;

  es.onopen = () => {
    dot.className = "live-dot online";
    txt.textContent = "LIVE";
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
      if (data.type === "TASK_STATUS") {
        $("taskEventAnnouncement").textContent = `Task status: ${data.status || "updated"}.`;
        await Promise.all([loadTasks(), loadMetrics()]);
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
    txt.textContent = "RECONNECTING";
  };
}

/* ---------------- Projects ---------------- */
async function loadProjects() {
  state.projects = await api("/projects");
  const sel = $("projectSelect");
  sel.innerHTML = "";
  if (!state.projects.length) {
    sel.innerHTML = `<option value="">Chưa có dự án</option>`;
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

function syncModeUI() {
  const proj = state.projects.find((p) => p.code === state.activeProjectCode);
  document.querySelectorAll("#modeSwitcher .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", proj && btn.dataset.mode === proj.autonomy_mode);
  });
}

/* ---------------- Tasks & Workflow Graph ---------------- */
async function loadTasks() {
  const q = state.activeProjectCode ? `?project_code=${encodeURIComponent(state.activeProjectCode)}` : "";
  state.tasks = await api(`/tasks${q}`);
  const list = $("taskList");
  if (!state.tasks.length) {
    list.innerHTML = `<div class="empty-state">Chưa có task nào cho dự án này.</div>`;
    return;
  }
  list.innerHTML = state.tasks
    .map(
      (t) => `
    <div class="task-card ${t.id === state.selectedTaskId ? "selected" : ""}" data-id="${t.id}">
      <div class="task-card-top">
        <div class="task-card-title">${escapeHtml(t.title)}</div>
        <span class="status-badge st-${t.status}">${t.status}</span>
      </div>
      <div class="task-card-desc">${escapeHtml(t.description)}</div>
    </div>`
    )
    .join("");

  list.querySelectorAll(".task-card").forEach((card) => {
    card.addEventListener("click", () => selectTask(card.dataset.id));
  });

  if (!state.selectedTaskId && state.tasks.length) {
    selectTask(state.tasks[0].id);
  }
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
  state.selectedExecutions = executions;
  $("selectedTaskTitle").textContent = task.title;
  $("taskControls").classList.remove("hidden");
  $("metaStatus").textContent = task.status;
  $("metaLoops").textContent = wf ? wf.loop_count : 0;
  $("metaTokens").textContent = (usage.prompt_tokens + usage.completion_tokens).toLocaleString();
  $("metaCost").textContent = `$${usage.total_cost_usd.toFixed(4)}`;

  renderWorkflowGraph(task.status, wf ? wf.current_node : null);
  renderExecutions(executions);
}

function renderWorkflowGraph(taskStatus, currentNode) {
  const order = ["ba_analysis", "human_approval", "dev_implementation", "test_verification"];
  const activeIdx = currentNode ? order.indexOf(currentNode) : -1;
  const isDone = ["COMPLETED", "DONE"].includes(taskStatus);

  const nodes = document.querySelectorAll("#workflowGraph .wf-node");
  const connectors = document.querySelectorAll("#workflowGraph .wf-connector");

  nodes.forEach((node, idx) => {
    node.classList.remove("active", "done");
    const badge = node.querySelector(".wf-badge");
    if (isDone || (activeIdx > -1 && idx < activeIdx)) {
      node.classList.add("done");
      badge.textContent = "DONE";
    } else if (idx === activeIdx && taskStatus !== "FAILED" && taskStatus !== "CANCELLED") {
      node.classList.add("active");
      badge.textContent = "RUNNING";
    } else {
      badge.textContent = "IDLE";
    }
  });

  connectors.forEach((conn, idx) => {
    conn.classList.toggle("flowing", !isDone && activeIdx > idx);
  });
}

function renderExecutions(executions) {
  const box = $("executionsList");
  const liveEvents = state.liveExecutionEvents
    .filter((event) => event.task_id === state.selectedTaskId)
    .map(
      (event) => `
    <div class="exec-card">
      <div class="exec-head">
        <span class="exec-agent">${escapeHtml(event.agent_code || "workflow")}</span>
        <span class="status-badge st-${escapeHtml(event.status)}">${escapeHtml(event.status)}</span>
      </div>
      <div class="exec-output">${escapeHtml(event.message || "")}</div>
      <div class="exec-model">${event.timestamp ? new Date(event.timestamp).toLocaleTimeString("vi-VN") : ""}</div>
    </div>`
    );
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
        <span class="status-badge st-${ex.status}">${ex.status}</span>
      </div>
      <div class="exec-model">Model: ${escapeHtml(ex.model_used)}</div>
      <div class="exec-output">${escapeHtml(ex.output_summary || ex.input_summary || "Đang xử lý...")}</div>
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
  const qaReport = approval.payload?.test_report || "";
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
        const diff = await loadApprovalDiff(ap);
        const preview =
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
      <div class="approval-actions">
        <button class="btn btn-danger btn-sm" data-decide="REJECTED" data-id="${ap.id}">Từ chối</button>
        <button class="btn btn-emerald btn-sm" data-decide="APPROVED" data-id="${ap.id}">Phê duyệt</button>
      </div>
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
async function loadAgentsAndModels() {
  const [models, agents] = await Promise.all([api("/models"), api("/agents")]);
  state.models = models;
  state.agents = agents;

  const grid = $("agentsGrid");
  grid.innerHTML = agents
    .map(
      (a) => `
    <div class="agent-card" data-code="${escapeHtml(a.code)}">
      <div class="agent-head">
        <div>
          <div class="agent-code">${escapeHtml(a.code)}</div>
          <div class="brand-sub">${escapeHtml(a.role_name)} • ${escapeHtml(a.team)}</div>
        </div>
        <label class="mono-label"><input type="checkbox" class="agent-active" ${a.is_active ? "checked" : ""} /> Active</label>
      </div>
      <div class="form-row">
        <select class="select-input agent-model">
          ${models.map((m) => `<option value="${m.alias}" ${m.alias === a.default_model_alias ? "selected" : ""}>${m.alias} (${m.provider})</option>`).join("")}
        </select>
      </div>
      <textarea class="textarea-input agent-prompt">${escapeHtml(a.system_prompt || "")}</textarea>
      <div class="approval-actions">
        <button class="btn btn-primary btn-sm save-agent-btn">Lưu cấu hình</button>
      </div>
    </div>`
    )
    .join("");

  grid.querySelectorAll(".agent-card").forEach((card) => {
    card.querySelector(".save-agent-btn").addEventListener("click", async () => {
      const code = card.dataset.code;
      await api(`/agents/${encodeURIComponent(code)}`, {
        method: "PATCH",
        body: JSON.stringify({
          default_model_alias: card.querySelector(".agent-model").value,
          system_prompt: card.querySelector(".agent-prompt").value,
          is_active: card.querySelector(".agent-active").checked,
          actor_id: "web-owner",
        }),
      });
      toast(`Đã cập nhật agent ${code}`);
    });
  });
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
              type="${f.secret ? "password" : "text"}"
              class="text-input"
              value="${escapeHtml(f.value || "")}"
              placeholder="${escapeHtml(f.placeholder || "")}"
              autocomplete="off"
            />
          </div>`
          )
          .join("")}
      </div>`;
    })
    .join("");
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
  await Promise.all([loadTasks(), loadApprovals(), loadMetrics(), loadWorkspaceFiles(), loadAgentsAndModels(), loadLogs(), loadEnvConfig()]);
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

  $("projectSelect").addEventListener("change", async (e) => {
    state.activeProjectCode = e.target.value;
    state.selectedTaskId = null;
    localStorage.setItem("aiteam_active_project", state.activeProjectCode);
    syncModeUI();
    await Promise.all([loadTasks(), loadWorkspaceFiles(), loadLogs()]);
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
        actor_id: "web-owner",
      }),
    });
    $("taskTitle").value = "";
    $("taskDesc").value = "";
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
  $("btnCancelTask").addEventListener("click", async () => {
    if (!state.selectedTaskId) return;
    await api(`/tasks/${state.selectedTaskId}/cancel?actor_id=web-owner`, { method: "POST" });
    await loadTaskDetails(state.selectedTaskId);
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

  $("btnRefreshTasks").addEventListener("click", loadTasks);
  $("btnRefreshApprovals").addEventListener("click", loadApprovals);
  $("btnRefreshFiles").addEventListener("click", loadWorkspaceFiles);
  $("btnRefreshAgents").addEventListener("click", loadAgentsAndModels);
  $("btnRefreshLogs").addEventListener("click", loadLogs);
  $("btnReloadEnv").addEventListener("click", loadEnvConfig);
  $("btnSaveEnv").addEventListener("click", () => saveEnvConfig().catch((err) => toast(err.message, true)));

  $("btnTokenModal").addEventListener("click", openTokenModal);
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

async function bootstrap() {
  bindEvents();
  try {
    const statusRes = await fetch("/api/v1/setup/status");
    if (statusRes.ok) {
      const st = await statusRes.json();
      if (!state.token && st.using_default_token && st.default_token) {
        state.token = st.default_token;
        localStorage.setItem(STORAGE_KEY, state.token);
      }
      if (!st.env_exists || !st.has_llm_key) {
        $("envSetupBadge").classList.remove("hidden");
        toast("Chưa có API Key LLM — hãy mở tab 'Cấu Hình .env' để thiết lập.");
      }
    }
  } catch (_) {}

  if (!state.token) {
    openTokenModal();
  } else {
    connectSSE();
    refreshAll().catch((err) => toast(err.message, true));
  }
}

bootstrap();
