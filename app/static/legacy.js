"use strict";
const $ = (id) => document.getElementById(id);
const EXAMPLE = "请读取 sales.csv，按商品统计销量和销售额，生成一份销售周报和汇总 CSV，保存前让我确认。";
const DOCUMENT_EXAMPLE = "阅读这三份项目会议记录，总结项目进展、遗留问题和下一步待办，生成一份项目周报，保存前让我确认。";
let currentTaskId = null;
let pollTimer = null;
let latestStatus = null;
let latestMode = "office";
let latestReviewId = null;
let latestConflict = false;
const finalStates = new Set(["awaiting_approval", "completed", "rejected", "failed", "blocked", "cancelled"]);

function elem(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text);
  return node;
}
function setVisible(node, visible) { node.classList.toggle("hidden", !visible); }
function errorText(err) { return err instanceof Error ? err.message : "请求失败"; }
async function request(path, options={}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options
  });
  const body = await response.json().catch(()=>({detail:`HTTP ${response.status}`}));
  if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : body.detail?.error?.message || `HTTP ${response.status}`);
  return body;
}
async function initialize() {
  try {
    const [health, files] = await Promise.all([request("/api/health"), request("/api/files")]);
    $("serviceDot").classList.add(health.model_configured ? "online" : "offline");
    $("serviceText").textContent = health.model_configured ? `${health.model} · 已连接配置` : "尚未配置模型 API";
    const fileList = $("fileList");
    fileList.replaceChildren();
    if (!files.files.length) fileList.append(elem("div", "side-muted", "无可用 CSV/TXT/Markdown，请放入 workspace/input"));
    for (const f of files.files) {
      const row = elem("div", "file-item");
      row.append(elem("span", "", f.name));
      row.append(elem("small", "", `${(f.size_bytes/1024).toFixed(1)} KB`));
      fileList.append(row);
    }
  } catch (err) {
    $("serviceDot").classList.add("offline");
    $("serviceText").textContent = `后端不可用：${errorText(err)}`;
  }
}
function badge(status) {
  const labels = {queued:"排队中",running:"执行中",awaiting_approval:"等待审核",completed:"已完成",rejected:"已放弃",failed:"运行失败",blocked:"真实执行被阻止",cancelled:"已取消"};
  $("runBadge").textContent = labels[status] || status;
  $("runBadge").className = `run-badge ${status === "failed" ? "failed" : status === "completed" ? "completed" : ""}`;
  $("runTitle").textContent = status === "awaiting_approval" ? "成果已准备好" : status === "completed" ? "文件交付完成" : "任务执行记录";
  $("runHelp").textContent = status === "awaiting_approval" ? "核对汇总数字和报告草稿。确认后才会写入本地文件。" : status === "completed" ? "已通过人工审核，下面的链接可以下载成果。" : status === "failed" ? "当前任务已停止，可检查异常并修改指令后重新尝试。" : "Agent 正在选择工具并处理工作区数据。";
}
function renderEvents(events) {
  $("eventCount").textContent = `${events.length} 条`;
  const box = $("eventList");
  box.replaceChildren();
  if (!events.length) { box.append(elem("div", "empty-placeholder", "等待第一条执行记录")); return; }
  events.forEach(ev => {
    const row = elem("div", `event-item ${ev.ok ? "" : "warn"}`);
    row.append(elem("div", "event-icon", ev.ok ? "✓" : "!"));
    const content = elem("div", "");
    content.append(elem("div", "event-text", ev.message));
    if (ev.details) {
      const details = elem("details", "");
      details.append(elem("summary", "", "查看执行详情与来源"));
      details.append(elem("pre", "", JSON.stringify(ev.details, null, 2)));
      content.append(details);
    }
    content.append(elem("div", "event-time", `${ev.kind} · ${ev.time.replace("T"," ").slice(0,19)} UTC`));
    row.append(content);
    box.append(row);
  });
}
function renderPreview(preview) {
  if (preview.kind === "coding") {
    $("metricGrid").replaceChildren(elem("div", "metric", `${preview.files.length} 个文件 · ${preview.conflict ? "存在版本冲突" : "版本检查无冲突"} · ${preview.approved ? "已经批准" : "尚未批准"}`));
    setVisible($("salesTable"), false);
    const v = preview.verification;
    const testState = !v ? "UNVERIFIED（未固定测试计划）"
      : v.verification_sufficient ? `REAL（真实容器通过，批次 ${v.batches_used}/${v.max_batches}）`
      : `${v.real_code_execution === "BLOCKED" ? "BLOCKED" : "UNVERIFIED"}（未形成真实通过证据；模拟结果不算 PASS）`;
    $("markdownPreview").textContent = `授权目录：${preview.root}\n审核编号：${preview.review_id}\nDiff SHA-256：${preview.diff_sha256}\n状态：${preview.status || "awaiting_approval"}` + (v ? `\n真实执行：${v.real_code_execution}\n测试状态：${testState}\n验证状态：${v.status}\n修复轮次：${v.repairs_started}/${v.max_repairs}；验证批次：${v.batches_used}/${v.max_batches}` : "\n测试未验证");
    const changes = $("fileChanges");
    changes.replaceChildren();
    for (const f of preview.files) {
      changes.append(elem("pre", "", `${f.path} · ${f.operation} · +${f.added_lines} -${f.deleted_lines}\n原 SHA-256：${f.original_sha256 || "新增文件"}\n新 SHA-256：${f.new_sha256}\n冲突：${f.conflict ? "是" : "否"}`));
    }
    changes.append(elem("pre", "", preview.diff));
    $("approveBtn").disabled = preview.conflict;
    return;
  }
  const isDocuments = preview.kind === "documents";
  const metrics = $("metricGrid");
  metrics.replaceChildren();
  const values = isDocuments ? [["来源文件", preview.sources.length], ["成果文件", preview.files.length]] : [["总销售额", preview.total_revenue],["总销量",preview.total_quantity],["数据行数",preview.input_rows]];
  for (const [label, value] of values) {
    const metric = elem("div", "metric");
    metric.append(elem("strong", "", value));
    metric.append(elem("span", "", label));
    metrics.append(metric);
  }
  const table = $("summaryBody");
  setVisible($("salesTable"), !isDocuments);
  table.replaceChildren();
  preview.rows.forEach(row => {
    const tr = document.createElement("tr");
    [row.group, row.quantity, row.revenue].forEach(val => tr.append(elem("td", "", val)));
    table.append(tr);
  });
  $("markdownPreview").textContent = preview.markdown;
  const changes = $("fileChanges");
  changes.replaceChildren();
  preview.files.forEach(file => {
    const details = elem("details", "markdown-detail");
    details.append(elem("summary", "", `新增 ${file.name} · 查看完整内容`));
    details.append(elem("pre", "", file.content));
    changes.append(details);
  });
}
let currentSessionId = null;
let currentPlanId = null;
let planPollTimer = null;

const PLAN_STATE_LABEL = {DRAFT:"草稿", AWAITING_APPROVAL:"计划待批准", ACTIVE:"执行中",
  PAUSED:"已暂停", BLOCKED:"受阻", COMPLETED:"执行完成（未写回）", CANCELLED:"已取消"};
const DELIVERY_STAGE_LABEL = {EXECUTION_COMPLETE:"仅执行完成，未生成/未写回补丁",
  PATCH_READY:"候选补丁已生成，待整合", TESTS_PASSED:"候选补丁测试通过，待人工批准",
  AWAITING_APPROVAL:"Diff 待人工审批（原项目未改动）", APPLIED:"已人工批准并写回",
  REJECTED:"已人工拒绝（未写回）", FAILED:"交付失败"};
const STEP_STATE_LABEL = {PENDING:"等待依赖", READY:"就绪", RUNNING:"运行中",
  COMPLETED:"完成", BLOCKED:"受阻", FAILED:"失败", CANCELLED:"取消", SKIPPED:"跳过"};
const RUN_STATE_LABEL = {QUEUED:"排队", STARTING:"启动", RUNNING:"运行中",
  WAITING:"等待", COMPLETED:"完成", FAILED:"失败", CANCELLED:"取消", INTERRUPTED:"已中断"};

function renderPlan(view) {
  const plan = view.plan;
  currentPlanId = plan.plan_id;
  $("planBadge").textContent = `${PLAN_STATE_LABEL[plan.state] || plan.state}`;
  $("planHelp").textContent = `目标：${plan.goal}　·　revision ${plan.revision}　·　模式 ${plan.mode}`
    + (plan.error ? `　·　${plan.error}` : "");
  const stage = plan.delivery_stage;
  const deliveryEl = $("deliveryHelp");
  if (deliveryEl) {
    deliveryEl.textContent = stage
      ? `交付阶段：${DELIVERY_STAGE_LABEL[stage] || stage}` + (plan.delivery?.note ? `　·　${plan.delivery.note}` : "")
      : "交付阶段：未开始（计划完成 ≠ 代码已写回）";
    deliveryEl.classList.toggle("delivery-applied", stage === "APPLIED");
  }
  const steps = view.steps || [];
  const tree = $("planTree");
  tree.replaceChildren();
  for (const s of steps) {
    const row = elem("div", `plan-step state-${s.state}`);
    row.append(elem("span", "plan-step-role", s.role));
    row.append(elem("span", "plan-step-title", `${s.sequence}. ${s.title}`));
    const meta = [`${STEP_STATE_LABEL[s.state] || s.state}`];
    if (s.depends_on && s.depends_on.length) meta.push(`依赖 ${s.depends_on.length}`);
    if (s.file_scope && s.file_scope.length) meta.push(s.file_scope.join(", "));
    row.append(elem("span", "plan-step-state", meta.join(" · ")));
    if (s.result && s.result.summary) {
      const d = elem("details", "markdown-detail");
      d.append(elem("summary", "", "结果摘要"));
      d.append(elem("pre", "", s.result.summary + (s.result.findings ? "\n\n" + s.result.findings.join("\n") : "")));
      row.append(d);
    }
    tree.append(row);
  }
  const runs = view.runs || [];
  $("planAgentCount").textContent = `${runs.length} 个`;
  const box = $("planAgents");
  box.replaceChildren();
  if (!runs.length) box.append(elem("div", "empty-placeholder", "尚无子 Agent 运行"));
  for (const r of runs) {
    const row = elem("div", `plan-agent state-${r.state}`);
    const span = r.started_at && r.finished_at
      ? ` · ${(r.finished_at - r.started_at).toFixed(1)}s` : "";
    row.append(elem("div", "plan-agent-title",
      `${r.role} · ${RUN_STATE_LABEL[r.state] || r.state}${span}`));
    row.append(elem("div", "plan-agent-id", r.agent_run_id));
    if (r.result && r.result.summary) row.append(elem("div", "plan-agent-summary", r.result.summary));
    if (r.error) row.append(elem("div", "plan-agent-error", r.error));
    box.append(row);
  }
  const events = (view.events || []).map(e =>
    `${new Date(e.created_at * 1000).toLocaleTimeString()} ${e.kind}${e.step_id ? " · " + e.step_id.slice(-6) : ""}`).join("\n");
  const revs = (view.revisions || []).map(r => `revision ${r.revision}: ${r.reason}`).join("\n");
  $("planEvents").textContent = [revs, events].filter(Boolean).join("\n\n");
  const ckptEl = $("planCheckpoints");
  if (ckptEl) {
    const cks = view.code_checkpoints || [];
    ckptEl.textContent = cks.length
      ? cks.map(c => `${c.checkpoint_id.slice(-8)} · ${(c.files || []).length} 文件 · ${c.approval}`
          + (c.diff_sha256 ? ` · diff ${c.diff_sha256.slice(0, 12)}` : "")
          + (c.test_result && c.test_result.candidate ? ` · 测试 ${c.test_result.candidate.outcome}` : "")).join("\n")
      : "尚无候选检查点";
  }
  setVisible($("planSection"), true);
}
async function loadPlan(planId) {
  const view = await request(`/api/plans/${planId}`);
  renderPlan(view);
  return view;
}
async function createPlanDraft() {
  const goal = $("goal").value.trim();
  const dir = $("codingRoot").value.trim();
  if (goal.length < 8 || !dir) {
    $("planHelp").textContent = "请填写至少 8 字的目标与授权项目绝对路径。";
    setVisible($("planSection"), true);
    return;
  }
  // Two independent exploration steps that the operator can approve and run.
  const steps = [
    {title: "探索核心实现文件", role: "explore", detail: goal},
    {title: "探索测试与调用方", role: "explore"},
  ];
  const created = await request("/api/plans", {method: "POST", body: JSON.stringify({
    goal, authorized_directory: dir, session_id: currentSessionId || undefined,
    steps, max_concurrent: 2})});
  renderPlan(created);
}
async function autoPlan() {
  const goal = $("goal").value.trim();
  const dir = $("codingRoot").value.trim();
  if (goal.length < 8 || !dir) {
    $("planHelp").textContent = "请填写至少 8 字的目标与授权项目绝对路径。";
    setVisible($("planSection"), true);
    return;
  }
  $("planHelp").textContent = "主 Agent 正在读取 Repo Map 并自主规划…";
  setVisible($("planSection"), true);
  const created = await request("/api/plans/auto", {method: "POST", body: JSON.stringify({
    goal, authorized_directory: dir, session_id: currentSessionId || undefined,
    max_concurrent: 2})});
  renderPlan(created);
}
async function integratePatches() {
  if (!currentPlanId) return;
  const view = await request(`/api/plans/${currentPlanId}/integrate`, {
    method: "POST", body: JSON.stringify({run_tests: false})});
  await loadPlan(currentPlanId);
  if (view.review) {
    $("deliveryHelp").textContent = `整合 Diff 已生成（review ${view.review.review_id.slice(0, 12)}），原项目未改动，等待人工审批。`;
  } else {
    $("deliveryHelp").textContent = `整合未完成：${JSON.stringify(view.conflicts || view.baseline_errors || view).slice(0, 300)}`;
  }
}
async function planAction(action, body) {
  if (!currentPlanId) return;
  const view = await request(`/api/plans/${currentPlanId}/${action}`,
    {method: "POST", body: body ? JSON.stringify(body) : undefined});
  if (view.plan) renderPlan(view); else await loadPlan(currentPlanId);
}

let sessionRefs = [];

async function loadPlugins() {
  try {
    const data = await request("/api/plugins");
    const box = $("pluginList");
    box.replaceChildren();
    $("pluginCount").textContent = data.installed.length;
    if (!data.installed.length) { box.append(elem("div", "side-muted", "尚未安装插件")); return; }
    for (const p of data.installed) {
      const row = elem("div", "plugin-item");
      row.append(elem("div", "plugin-name", `${p.name} @${p.version}`));
      row.append(elem("div", "plugin-meta", `${p.plugin_id} · ${p.state}`));
      const actions = elem("div", "plugin-actions");
      if (p.state !== "enabled") {
        const btn = elem("button", "text-button", "启用");
        btn.type = "button";
        btn.addEventListener("click", async () => {
          await request(`/api/plugins/${p.plugin_id}/enable`, {method: "POST",
            body: JSON.stringify({approved_permissions: p.permissions || []})});
          await loadPlugins();
        });
        actions.append(btn);
      } else {
        const btn = elem("button", "text-button", "禁用");
        btn.type = "button";
        btn.addEventListener("click", async () => {
          await request(`/api/plugins/${p.plugin_id}/disable`, {method: "POST"});
          await loadPlugins();
        });
        actions.append(btn);
      }
      const rm = elem("button", "text-button", "移除");
      rm.type = "button";
      rm.addEventListener("click", async () => {
        await request(`/api/plugins/${p.plugin_id}`, {method: "DELETE"});
        await loadPlugins();
      });
      actions.append(rm);
      row.append(actions);
      box.append(row);
    }
  } catch (err) {
    $("pluginList").replaceChildren(elem("div", "side-muted", `插件不可用：${errorText(err)}`));
  }
}
async function installTrustedEcho() {
  const { manifest } = await request("/api/plugins/taskbuddy.echo/trusted-manifest");
  await request("/api/plugins/install", {method: "POST", body: JSON.stringify({manifest})});
  await loadPlugins();
}
async function loadIntel() {
  const dir = $("codingRoot").value.trim();
  if (!dir) { $("intelResult").textContent = "请先填写授权项目绝对路径"; return; }
  $("intelState").textContent = "读取中…";
  try {
    const data = await request(`/api/project/intel?directory=${encodeURIComponent(dir)}`);
    const trust = data.trust || {};
    $("intelState").textContent = trust.trust_level || "";
    $("intelBody").replaceChildren(
      elem("div", "intel-line", `信任级别：${trust.trust_level}（可执行：${trust.executable ? "是" : "否"}）`),
      elem("div", "intel-line", `Python 文件：${data.overview.file_count}，符号：${data.overview.symbol_count}`),
      elem("div", "intel-line", `Git：${data.git.is_git ? `${data.git.branch} @ ${(data.git.head||"").slice(0,8)}（${data.git.dirty ? "有本地修改" : "干净"}）` : "非 Git 目录"}`),
    );
    $("intelResult").textContent = JSON.stringify({
      modules: (data.overview.modules || []).slice(0, 12).map(m => ({
        path: m.path, classes: m.classes, functions: m.functions })),
      git: data.git.is_git ? {branch: data.git.branch, staged: data.git.staged,
        unstaged: data.git.unstaged, untracked: data.git.untracked} : {is_git: false},
    }, null, 2);
    renderGit(data.git);
  } catch (err) {
    $("intelResult").textContent = errorText(err);
    $("intelState").textContent = "失败";
  }
}
function renderGit(git) {
  setVisible($("gitPanel"), Boolean(git));
  if (!git) return;
  $("gitResult").textContent = git.is_git
    ? `分支 ${git.branch} @ ${(git.head||"").slice(0,10)}\n` +
      `已暂存：${(git.staged||[]).join(", ") || "无"}\n` +
      `未暂存：${(git.unstaged||[]).join(", ") || "无"}\n` +
      `未跟踪：${(git.untracked||[]).join(", ") || "无"}\n` +
      `用户本地修改：${git.dirty ? "有（Agent 不会覆盖）" : "无"}`
    : (git.note || "非 Git 目录");
}

function renderSessionList(sessions) {
  const box = $("sessionList");
  box.replaceChildren();
  $("sessionCount").textContent = sessions.length;
  if (!sessions.length) { box.append(elem("div", "side-muted", "尚无会话")); return; }
  for (const s of sessions) {
    const row = elem("div", `session-item ${s.session_id === currentSessionId ? "active" : ""}`);
    row.append(elem("span", "", s.title || "未命名会话"));
    row.append(elem("small", "", `${s.mode} · ${new Date(s.updated_at * 1000).toLocaleString()}`));
    row.addEventListener("click", () => openSession(s.session_id));
    box.append(row);
  }
  const refSel = $("refSession");
  const keep = refSel.value;
  refSel.replaceChildren(new Option("不引用", ""));
  for (const s of sessions) {
    if (s.session_id === currentSessionId) continue;
    refSel.append(new Option(s.title || s.session_id.slice(0, 8), s.session_id));
  }
  refSel.value = keep;
}
async function loadSessions() {
  const data = await request("/api/sessions");
  renderSessionList(data.sessions);
}
function renderConversation(messages) {
  const box = $("conversationList");
  box.replaceChildren();
  $("conversationCount").textContent = `${messages.length} 条`;
  if (!messages.length) { box.append(elem("div", "empty-placeholder", "尚无消息")); return; }
  for (const m of messages) {
    const row = elem("div", `chat-msg ${m.role}`);
    const label = m.role === "user" ? "用户" : m.role === "assistant" ? "Agent" : m.role === "tool" ? "工具" : m.role;
    row.append(elem("div", "chat-role", label + (m.name ? ` · ${m.name}` : "")));
    let text = m.content || "";
    if (m.tool_calls) text = `调用工具：${m.tool_calls.map(c => c.function?.name).join(", ")}`;
    row.append(elem("pre", "chat-content", String(text).slice(0, 4000)));
    box.append(row);
  }
}
async function openSession(sessionId) {
  currentSessionId = sessionId;
  const data = await request(`/api/sessions/${sessionId}`);
  sessionRefs = data.references || [];
  $("sessionTitle").textContent = data.session.title;
  $("sessionIdShort").textContent = sessionId.slice(0, 8);
  $("taskMode").value = data.session.mode;
  setVisible($("codingScope"), data.session.mode === "coding");
  if (data.session.project_root) $("codingRoot").value = data.session.project_root;
  setVisible($("sessionBar"), true);
  setVisible($("conversationPanel"), true);
  renderConversation(data.messages);
  renderRefStatus();
  history.replaceState(null, "", `?session_id=${sessionId}`);
  const lastTask = [...data.tasks].reverse().find(t => t.task_id);
  if (lastTask) { currentTaskId = lastTask.task_id; await refreshTask(); }
  else { setVisible($("runSection"), false); }
  await loadSessions();
}
function renderRefStatus() {
  $("refStatus").textContent = sessionRefs.length
    ? `已授权引用：${sessionRefs.map(s => s.slice(0, 8)).join(", ")}`
    : "尚未授权引用任何其他会话。";
}
async function newSession() {
  const mode = $("taskMode").value;
  const body = {title: `会话 ${new Date().toLocaleString()}`, mode,
    project_root: mode === "coding" ? ($("codingRoot").value.trim() || null) : null};
  const selection = currentModelSelection();
  if (selection.provider && selection.model) {
    body.provider = selection.provider;
    body.model = selection.model;
    body.role_models = selection.role_models;
  }
  const rec = await request("/api/sessions", {method: "POST", body: JSON.stringify(body)});
  await openSession(rec.session_id);
}
async function sendSessionTurn() {
  if (!currentSessionId) { alert("请先新建或选择会话"); return; }
  const message = $("goal").value.trim();
  if (message.length < 1) { alert("请输入消息"); return; }
  const coding = $("taskMode").value === "coding";
  const ref = $("refSession").value;
  const payload = {message, references: ref ? [ref] : []};
  if (coding) {
    if (!$("codeDisclosure").checked || !$("codingRoot").value.trim()) {
      alert("编程会话需要授权目录并勾选代码片段发送授权"); return;
    }
    payload.authorized_directory = $("codingRoot").value.trim();
    payload.allow_model_code_context = true;
    const t = $("targetTests").value.split(",").map(s => s.trim()).filter(Boolean);
    const r = $("regressionTests").value.split(",").map(s => s.trim()).filter(Boolean);
    if (t.length && r.length) payload.verification = {target_tests: t, regression_tests: r};
  }
  $("sendTurnBtn").disabled = true;
  try {
    const out = await request(`/api/sessions/${currentSessionId}/turns`, {method: "POST", body: JSON.stringify(payload)});
    currentTaskId = out.task_id;
    await openSession(currentSessionId);
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(async () => {
      await openSession(currentSessionId);
      if (finalStates.has(latestStatus)) { clearInterval(pollTimer); pollTimer = null; }
    }, 1800);
  } catch (err) {
    $("runError").textContent = errorText(err);
    setVisible($("runError"), true);
  } finally {
    $("sendTurnBtn").disabled = false;
  }
}
async function grantRef() {
  const source = $("refSession").value;
  if (!currentSessionId || !source) { alert("请选择要引用的其他会话"); return; }
  await request(`/api/sessions/${currentSessionId}/references`,
    {method: "POST", body: JSON.stringify({source_session: source, approved: true})});
  sessionRefs.push(source);
  renderRefStatus();
}
async function revokeRef() {
  const source = $("refSession").value;
  if (!currentSessionId || !source) return;
  await request(`/api/sessions/${currentSessionId}/references/${source}`, {method: "DELETE"});
  sessionRefs = sessionRefs.filter(s => s !== source);
  renderRefStatus();
}

function renderTask(state) {
  if (latestStatus === null) $("goal").value = state.goal;
  latestStatus = state.status;
  latestMode = state.mode || "office";
  $("taskMode").value = latestMode;
  setVisible($("codingScope"), latestMode === "coding");
  latestReviewId = state.preview?.review_id || null;
  latestConflict = Boolean(state.preview?.conflict);
  setVisible($("runSection"), true);
  badge(state.status);
  if (latestMode === "coding") {
    $("runHelp").textContent = state.status === "completed" ? "已按批准的 Diff 写回并核验哈希。" : "模型仅编辑隔离工作副本。核对完整 Diff 后，批准才会写回授权项目。";
    if (state.verification) $("runHelp").textContent += ` 真实代码执行：${state.verification.real_code_execution}；验证：${state.verification.status}。`;
  }
  renderEvents(state.events);
  setVisible($("runError"), Boolean(state.error));
  $("runError").textContent = state.error || "";
  setVisible($("previewPanel"), Boolean(state.preview));
  if (state.preview) renderPreview(state.preview);
  setVisible($("githubPanel"), latestMode === "coding" && Boolean(currentTaskId));
  setVisible($("intelPanel"), latestMode === "coding");
  if (state.preview && state.preview.git) renderGit(state.preview.git);
  $("previewState").textContent = state.status === "completed" ? "已审批保存" : latestMode === "coding" ? "原项目尚未写入" : "尚未写入磁盘";
  setVisible($("approvalBar"), state.status === "awaiting_approval");
  setVisible($("downloadBar"), state.status === "completed" && latestMode !== "coding");
  $("approveBtn").textContent = latestMode === "coding" ? "批准此 Diff 并写回项目" : "确认保存文件";
  if (state.status === "completed") {
    $("reportLink").href = `/api/tasks/${state.task_id}/files/report.md`;
    $("csvLink").href = `/api/tasks/${state.task_id}/files/summary.csv`;
    setVisible($("csvLink"), state.downloads.includes("summary.csv"));
  }
  $("startBtn").disabled = !finalStates.has(state.status);
  $("goal").disabled = !finalStates.has(state.status);
}
async function refreshTask() {
  if (!currentTaskId) return;
  try {
    const state = await request(`/api/tasks/${currentTaskId}`);
    renderTask(state);
    if (finalStates.has(state.status) && pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  } catch (err) {
    $("runError").textContent = errorText(err);
    setVisible($("runError"), true);
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    $("startBtn").disabled = false;
    $("goal").disabled = false;
  }
}
async function startTask() {
  const goal = $("goal").value.trim();
  const coding = $("taskMode").value === "coding";
  if (coding && (!$("codeDisclosure").checked || !$("codingRoot").value.trim())) {
    $("codingRoot").focus();
    $("runError").textContent = "请填写授权项目路径并勾选代码片段发送授权。";
    setVisible($("runSection"), true);
    setVisible($("runError"), true);
    return;
  }
  if (goal.length < 8) { alert("请填写至少 8 个字的任务描述。"); return; }
  if (pollTimer) clearInterval(pollTimer);
  $("startBtn").disabled = true;
  $("goal").disabled = true;
  setVisible($("runSection"), true);
  setVisible($("previewPanel"), false);
  setVisible($("approvalBar"), false);
  setVisible($("downloadBar"), false);
  setVisible($("runError"), false);
  $("runTitle").textContent = "准备启动 Agent";
  $("runBadge").textContent = "启动中";
  $("runHelp").textContent = "即将发起模型 API 请求…";
  $("eventList").replaceChildren(elem("div", "empty-placeholder", "创建任务中"));
  $("runSection").scrollIntoView({behavior:"smooth",block:"start"});
  try {
    const payload = coding ? {goal, authorized_directory: $("codingRoot").value.trim(), allow_model_code_context: true} : {goal};
    if (coding) {
      const target = $("targetTests").value.split(",").map(s => s.trim()).filter(Boolean);
      const regression = $("regressionTests").value.split(",").map(s => s.trim()).filter(Boolean);
      if (target.length && regression.length) payload.verification = {target_tests: target, regression_tests: regression};
    }
    const created = await request(coding ? "/api/coding/tasks" : "/api/tasks",{method:"POST",body:JSON.stringify(payload)});
    currentTaskId = created.task_id;
    history.replaceState(null, "", `?task_id=${currentTaskId}`);
    await refreshTask();
    if (!finalStates.has(latestStatus)) pollTimer = setInterval(refreshTask, 1300);
  } catch (err) {
    $("runError").textContent = errorText(err);
    setVisible($("runError"), true);
    $("runBadge").textContent = "启动失败";
    $("startBtn").disabled = false;
    $("goal").disabled = false;
  }
}
async function actOnTask(action) {
  if (!currentTaskId) return;
  $("approveBtn").disabled = true;
  $("rejectBtn").disabled = true;
  try {
    const codingApproval = latestMode === "coding" && action === "approve";
    await request(codingApproval ? `/api/coding/tasks/${currentTaskId}/approve` : `/api/tasks/${currentTaskId}/${action}`,
      {method:"POST", ...(codingApproval ? {body:JSON.stringify({review_id:latestReviewId,approved:true})} : {})});
    await refreshTask();
  } catch (err) {
    $("runError").textContent = errorText(err);
    setVisible($("runError"), true);
  } finally {
    $("approveBtn").disabled = latestMode === "coding" && latestConflict;
    $("rejectBtn").disabled = false;
  }
}
$("exampleBtn").addEventListener("click",() => {$("goal").value = EXAMPLE; $("goal").focus();});
$("documentExampleBtn").addEventListener("click",() => {$("goal").value = DOCUMENT_EXAMPLE; $("goal").focus();});
$("startBtn").addEventListener("click",startTask);
$("taskMode").addEventListener("change", () => setVisible($("codingScope"), $("taskMode").value === "coding"));
$("approveBtn").addEventListener("click",()=>actOnTask("approve"));
$("rejectBtn").addEventListener("click",()=>actOnTask("reject"));
$("githubSearchBtn").addEventListener("click", async () => {
  if (!currentTaskId) return;
  const repository = $("ghRepo").value.trim();
  const query = $("ghQuery").value.trim();
  const dependency_version = $("ghVersion").value.trim();
  $("githubSearchBtn").disabled = true;
  $("githubState").textContent = "检索中…";
  $("githubResult").textContent = "";
  try {
    const data = await request(`/api/coding/tasks/${currentTaskId}/github/search`, {method:"POST",
      body: JSON.stringify({repository, query, dependency_version, approved: true})});
    if (data.ok) {
      const ev = data.evidence;
      $("githubState").textContent = ev.verdict;
      $("githubResult").textContent = JSON.stringify({verdict: ev.verdict, reason: ev.reason,
        fix_pr_merged: ev.fix_pr_merged, fix_released: ev.fix_released,
        sources: ev.sources.map(s => ({type: s.source_type, url: s.url, title: s.claim}))}, null, 2);
    } else {
      $("githubState").textContent = "未完成";
      $("githubResult").textContent = JSON.stringify(data, null, 2) + "\n本地任务继续。";
    }
  } catch (err) {
    $("githubState").textContent = "失败";
    $("githubResult").textContent = errorText(err);
  } finally {
    $("githubSearchBtn").disabled = false;
  }
});
$("newSessionBtn").addEventListener("click", newSession);

// --- model provider / model selection ----------------------------
let modelCatalog = [];

function currentModelSelection() {
  const provider = $("providerSelect") ? ($("providerSelect").value || null) : null;
  const model = $("modelSelect") ? ($("modelSelect").value || null) : null;
  const role_models = {};
  const roles = [["rolePlanner","planner"],["roleExplore","explore"],
                 ["roleImplement","implement"],["roleReview","review"]];
  for (const [id, role] of roles) {
    const node = $(id);
    const value = node && node.value;
    if (value) {
      const [p, m] = value.split("::");
      role_models[role] = {provider: p, model: m};
    }
  }
  return {provider, model, role_models};
}

function renderModelOptions() {
  const modelSel = $("modelSelect");
  if (!modelSel) return;
  const previous = modelSel.value;
  modelSel.replaceChildren(new Option("（继承现有 LLM_MODEL）", ""));
  for (const model of modelCatalog) {
    const label = `${model.model_id} · ${model.protocol}` +
      (model.state === "UNTESTED" ? " · 未验证" : "") +
      (model.tools_supported ? " · 工具" : " · 无工具");
    modelSel.append(new Option(label, model.model_id));
  }
  if (previous) modelSel.value = previous;
  for (const id of ["rolePlanner","roleExplore","roleImplement","roleReview"]) {
    const sel = $(id);
    if (!sel) continue;
    const prev = sel.value;
    sel.replaceChildren(new Option("（继承主模型）", ""));
    for (const model of modelCatalog) {
      sel.append(new Option(model.model_id, `${model.provider}::${model.model_id}`));
    }
    if (prev) sel.value = prev;
  }
}

async function loadProviders() {
  try {
    const data = await request("/api/models/providers");
    const sel = $("providerSelect");
    if (!sel) return;
    sel.replaceChildren(new Option("（使用现有配置）", ""));
    for (const p of data.providers) {
      const label = `${p.label}${p.key_configured ? "" : " · 未配置密钥"}`;
      sel.append(new Option(label, p.provider));
    }
  } catch (err) {
    if ($("modelStatus")) $("modelStatus").textContent = `Provider 读取失败：${errorText(err)}`;
  }
}

async function loadModels(refresh=false) {
  const provider = $("providerSelect").value;
  if (!provider) { $("modelStatus").textContent = "使用现有 LLM_MODEL；选择 Provider 可浏览官方目录。"; return; }
  $("modelStatus").textContent = "读取模型目录…";
  try {
    const data = await request(`/api/models?provider=${encodeURIComponent(provider)}${refresh ? "&refresh=true" : ""}`);
    modelCatalog = data.models || [];
    renderModelOptions();
    const stale = data.stale ? "（缓存可能过期）" : "";
    const err = data.error ? ` · ${data.error}` : "";
    const verified = modelCatalog.filter(m => m.state !== "UNTESTED").length;
    $("modelStatus").textContent = `${provider}：${modelCatalog.length} 个模型${stale}${err}；已验证 ${verified} 个。DISCOVERED ≠ VERIFIED。`;
  } catch (err) {
    $("modelStatus").textContent = `模型目录读取失败：${errorText(err)}`;
  }
}

async function testModelConnection() {
  const provider = $("providerSelect").value;
  const model = $("modelSelect").value || null;
  if (!provider) { $("modelStatus").textContent = "先选择 Provider。"; return; }
  $("modelStatus").textContent = "测试连接中…";
  try {
    const data = await request("/api/models/test", {method:"POST", body: JSON.stringify({provider, model})});
    $("modelStatus").textContent = data.ok
      ? `连接正常${data.model ? "，" + data.model.model_id + " 在目录中" : ""}。`
      : `连接失败：${data.kind}`;
  } catch (err) {
    $("modelStatus").textContent = `测试失败：${errorText(err)}`;
  }
}

async function applyModelToSession() {
  if (!currentSessionId) { $("modelStatus").textContent = "先打开或新建会话。"; return; }
  const selection = currentModelSelection();
  try {
    const body = {provider: selection.provider, model: selection.model,
                  role_models: selection.role_models};
    await request(`/api/sessions/${currentSessionId}/model`, {method:"POST", body: JSON.stringify(body)});
    $("modelStatus").textContent = selection.provider
      ? `已应用到会话：${selection.provider}/${selection.model}（仅影响后续回合）。`
      : "已恢复为使用现有配置（仅影响后续回合）。";
    await loadSessions();
  } catch (err) {
    $("modelStatus").textContent = `应用失败：${errorText(err)}`;
  }
}

if ($("providerSelect")) {
  $("providerSelect").addEventListener("change", () => loadModels(false));
  if ($("refreshModelsBtn")) $("refreshModelsBtn").addEventListener("click", () => loadModels(true));
  if ($("testModelBtn")) $("testModelBtn").addEventListener("click", testModelConnection);
  if ($("applyModelBtn")) $("applyModelBtn").addEventListener("click", applyModelToSession);
  loadProviders();
}
$("sendTurnBtn").addEventListener("click", sendSessionTurn);
$("grantRefBtn").addEventListener("click", grantRef);
$("revokeRefBtn").addEventListener("click", revokeRef);
$("installTrustedBtn").addEventListener("click", () => installTrustedEcho().catch(
  err => { $("pluginList").replaceChildren(elem("div", "side-muted", errorText(err))); }));
$("intelBtn").addEventListener("click", loadIntel);
$("createPlanBtn").addEventListener("click", () => createPlanDraft().catch(showPlanError));
$("autoPlanBtn").addEventListener("click", () => autoPlan().catch(showPlanError));
$("integratePlanBtn").addEventListener("click", () => integratePatches().catch(showPlanError));
$("approvePlanBtn").addEventListener("click", () => planAction("approve").catch(showPlanError));
$("applyPlanModeBtn").addEventListener("click", async () => {
  if (!currentPlanId) return;
  const mode = $("planModeSelect").value;
  try {
    await request(`/api/plans/${currentPlanId}/mode/${mode}`, {method: "POST"});
    const view = await loadPlan(currentPlanId);
    $("planHelp").textContent = `已切换到 ${mode === "build" ? "Build（可写）" : "Plan（只读）"} 模式`;
  } catch (err) { showPlanError(err); }
});
$("runPlanBtn").addEventListener("click", () => {
  if (!currentPlanId) return;
  planAction("run", {parallel: true}).catch(showPlanError);
  if (planPollTimer) clearInterval(planPollTimer);
  planPollTimer = setInterval(async () => {
    try {
      const view = await loadPlan(currentPlanId);
      if (["COMPLETED", "CANCELLED", "PAUSED", "BLOCKED"].includes(view.plan.state)) {
        clearInterval(planPollTimer); planPollTimer = null;
      }
    } catch (err) { clearInterval(planPollTimer); planPollTimer = null; }
  }, 1500);
});
$("pausePlanBtn").addEventListener("click", () => planAction("pause").catch(showPlanError));
$("resumePlanBtn").addEventListener("click", () => planAction("resume").catch(showPlanError));
$("cancelPlanBtn").addEventListener("click", () => planAction("cancel").catch(showPlanError));
function showPlanError(err) {
  $("planHelp").textContent = errorText(err);
  setVisible($("planSection"), true);
}
initialize().then(async () => {
  try { await loadPlugins(); } catch (err) { /* advisory */ }
  const params = new URLSearchParams(location.search);
  const linkedSessionId = params.get("session_id");
  const linkedTaskId = params.get("task_id");
  const linkedPlanId = params.get("plan_id");
  try { await loadSessions(); } catch (err) { /* session list is advisory */ }
  if (linkedSessionId && /^[0-9a-f]{32}$/.test(linkedSessionId)) {
    try { await openSession(linkedSessionId); } catch (err) { /* stale link */ }
  }
  if (linkedPlanId && /^plan-[0-9a-f]{32}$/.test(linkedPlanId)) {
    try { await loadPlan(linkedPlanId); } catch (err) { /* stale plan link */ }
  }
  if (linkedTaskId && /^[0-9a-f]{32}$/.test(linkedTaskId)) {
    currentTaskId = linkedTaskId;
    await refreshTask();
    if (latestStatus && !finalStates.has(latestStatus)) pollTimer = setInterval(refreshTask, 1300);
  }
});
