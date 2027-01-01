"use strict";
/* TaskBuddy workspace UI — conversation-first local agent workbench.
 *
 * State is held in one place (`state`) and rendered through small, explicit
 * render functions. Network truth comes from the existing APIs; the UI never
 * invents tool calls, approvals, or completion states.
 */
const $ = (id) => document.getElementById(id);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const FINAL_TASK_STATES = new Set(["awaiting_approval", "completed", "rejected", "failed",
  "blocked", "cancelled", "RECOVERY_REQUIRED"]);
const RUNNING_TURN_STATES = new Set(["queued", "running"]);
const PLAN_ENDED = new Set(["COMPLETED", "CANCELLED"]);
const STATUS_LABEL = {
  queued: "排队中", running: "执行中", awaiting_approval: "等待审批",
  completed: "已完成", rejected: "已拒绝", failed: "失败", blocked: "受阻",
  cancelled: "已停止", RECOVERY_REQUIRED: "需要恢复", editing: "编辑中",
};
const TURN_LABEL = { queued: "排队中", running: "执行中", completed: "已完成",
  awaiting_approval: "等待审批", failed: "失败", cancelled: "已停止", blocked: "受阻" };
const PLAN_STATE_LABEL = { DRAFT: "草稿", AWAITING_APPROVAL: "待批准", ACTIVE: "执行中",
  PAUSED: "已暂停", BLOCKED: "受阻", COMPLETED: "执行完成", CANCELLED: "已取消" };
const DELIVERY_LABEL = {
  EXECUTION_COMPLETE: "仅执行完成，未写回", PATCH_READY: "候选补丁已生成",
  TESTS_PASSED: "候选补丁测试通过", AWAITING_APPROVAL: "Diff 等待人工审批",
  APPLIED: "已批准并写回", REJECTED: "已拒绝，未写回", FAILED: "交付失败",
};
const STEP_LABEL = { PENDING: "等待依赖", READY: "就绪", RUNNING: "运行中",
  COMPLETED: "完成", BLOCKED: "受阻", FAILED: "失败", CANCELLED: "取消", SKIPPED: "跳过" };
const RUN_LABEL = { QUEUED: "排队", STARTING: "启动", RUNNING: "运行中", WAITING: "等待",
  COMPLETED: "完成", FAILED: "失败", CANCELLED: "取消", INTERRUPTED: "已中断" };

const state = {
  sessions: [], workspaces: [], currentSessionId: null,
  sessionDetail: null, task: null, taskId: null, planView: null, planId: null,
  providers: [], provider: "", modelCatalog: [], modelId: "", modelProtocol: null,
  theme: localStorage.getItem("tb-theme") || "dark",
  contextTab: "plan", planMode: "plan", logFilter: "all",
  expandedWorkspaces: new Set(), fileRoot: null, activeFile: null,
  workspaceMenuOpen: false, pollTimer: null, planPollTimer: null,
  sentAt: 0, errorLog: [], pageErrors: [],
  references: [], pendingApproval: null, attachedPath: null,
};

/* ---------- utilities ---------- */
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text);
  return node;
}
function svg(paths, size = 14) {
  const NS = "http://www.w3.org/2000/svg";
  const node = document.createElementNS(NS, "svg");
  node.setAttribute("viewBox", "0 0 16 16");
  node.setAttribute("width", String(size));
  node.setAttribute("height", String(size));
  node.setAttribute("fill", "none");
  node.setAttribute("stroke", "currentColor");
  node.setAttribute("stroke-width", "1.4");
  node.setAttribute("stroke-linecap", "round");
  node.setAttribute("stroke-linejoin", "round");
  node.setAttribute("aria-hidden", "true");
  for (const d of paths) {
    const p = document.createElementNS(NS, "path");
    p.setAttribute("d", d);
    node.append(p);
  }
  return node;
}
function show(node, visible) { if (node) node.classList.toggle("hidden", !visible); }
function errorText(err) {
  if (err instanceof Error) return err.message;
  if (typeof err === "string") return err;
  return "请求失败";
}
function shortTime(epochSeconds) {
  if (!epochSeconds) return "";
  const date = new Date(epochSeconds * 1000);
  const now = new Date();
  const sameDay = date.toDateString() === now.toDateString();
  return sameDay ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" });
}
function clock(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? String(iso).slice(11, 19)
    : date.toLocaleTimeString("zh-CN", { hour12: false });
}
function truncate(text, limit) {
  const value = String(text || "");
  return value.length > limit ? value.slice(0, limit) + "…" : value;
}
function basename(path) {
  if (!path) return "";
  return path.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || path;
}
function workspaceLabel(path) { return path ? basename(path) : "任务工作区"; }
function isPlaceholderTitle(title) {
  const value = (title || "").trim();
  if (!value) return true;
  return /^(t|probe|test|demo|新会话)$/i.test(value)
    || /^会话[\s\d]/.test(value)
    || /^\d{4}[/-]\d{1,2}[/-]\d{1,2}/.test(value)
    || /^.+?\s*[·・]\s*\d{1,2}:\d{2}$/.test(value);
}
function titleForSession(session) {
  const title = (session.title || "").trim();
  const source = (session.first_user_message || session.last_user_message || "").replace(/\s+/g, " ").trim();
  if (source && isPlaceholderTitle(title)) return deriveSessionTitle(source);
  if (isPlaceholderTitle(title)) {
    // Legacy sessions with no user task are shown honestly, not guessed.
    return `未命名${session.mode === "coding" ? "代码" : "任务"}会话`;
  }
  return title;
}
function samePath(a, b) {
  return Boolean(a && b) && a.toLowerCase().replace(/[\\/]+$/, "") === b.toLowerCase().replace(/[\\/]+$/, "");
}
/* Desktop mode: the launcher injects an instance token into this window only.
 * Browser mode has no token and keeps the existing loopback policy. The token
 * is never placed in a URL or localStorage. */
function instanceToken() {
  return window.__taskbuddyInstanceToken || "";
}
const DESKTOP_PROBE = "http://127.0.0.1/__taskbuddy_desktop_probe__";
async function ensureInstanceToken() {
  if (!location.port || !/^127\.0\.0\.1$/.test(location.hostname)) return true;
  if (instanceToken()) return true;
  // Desktop launcher injects the token right after the window is created. Wait
  // briefly instead of failing the first API calls against the guard.
  for (let attempt = 0; attempt < 30; attempt++) {
    if (instanceToken()) return true;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  return false;
}
async function request(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (!instanceToken()) await ensureInstanceToken();
  const token = instanceToken();
  if (token) headers["X-TaskBuddy-Instance"] = token;
  const response = await fetch(path, { ...options, headers, credentials: "same-origin" });
  const body = await response.json().catch(() => ({ detail: `HTTP ${response.status}` }));
  if (!response.ok) {
    const detail = body.detail;
    const message = typeof detail === "string" ? detail
      : detail?.error?.message || detail?.message || `HTTP ${response.status}`;
    const error = new Error(message);
    error.status = response.status;
    error.detail = detail;
    throw error;
  }
  return body;
}
function toast(message, kind = "") {
  const node = el("div", `toast ${kind}`, message);
  $("toastStack").append(node);
  setTimeout(() => node.remove(), 3800);
}
function setNotice(message, kind = "") {
  const node = $("composerNotice");
  node.textContent = message;
  node.className = `composer-notice ${kind}`;
  show(node, Boolean(message));
}

/* ---------- theme / layout ---------- */
function applyTheme(theme) {
  state.theme = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = state.theme;
  localStorage.setItem("tb-theme", state.theme);
  $("themeBadge").textContent = state.theme === "light" ? "浅色" : "深色";
  $$("#themeSelect button").forEach(b => b.classList.toggle("active", b.dataset.themeValue === state.theme));
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = state.theme === "light" ? "#f6f7f9" : "#0d1017";
}
function toggleSidebar(force) {
  const shell = $("appShell");
  const next = typeof force === "boolean" ? force : !shell.classList.contains("sidebar-collapsed");
  shell.classList.toggle("sidebar-collapsed", next && innerWidth > 820);
  shell.classList.toggle("sidebar-open", !next && innerWidth <= 820);
  $("collapseSidebarBtn").setAttribute("aria-label", next ? "展开侧边栏" : "收起侧边栏");
}
function toggleContext(force) {
  const shell = $("appShell");
  const collapsed = shell.classList.contains("context-collapsed");
  const next = typeof force === "boolean" ? force : collapsed;
  shell.classList.toggle("context-collapsed", !next);
  $("toggleContextBtn").setAttribute("aria-pressed", String(next));
  $("toggleContextBtn").setAttribute("aria-label", next ? "收起上下文面板" : "显示上下文面板");
  if (next) {
    show($("contextAttention"), false);
    $("contextPanel").scrollTop = 0;
  }
}
function contextIsOpen() {
  return !$("appShell").classList.contains("context-collapsed");
}
/** Non-interrupting attention dot for pending plan approval / Diff review. */
function updateContextAttention() {
  const pendingDiff = Boolean(state.pendingApproval && state.pendingApproval.files);
  const pendingPlan = Boolean(state.planView && ["DRAFT", "AWAITING_APPROVAL"].includes(state.planView.plan?.state));
  const needsAttention = pendingDiff || pendingPlan;
  show($("contextAttention"), needsAttention && !contextIsOpen());
  if (needsAttention && !state.contextAttentionShown) {
    state.contextAttentionShown = true;
    toast(pendingDiff ? "有候选 Diff 等待审批（右侧 Diff 面板）" : "计划等待批准（右侧计划面板）");
  }
}
function closeSideDrawers() {
  show($("advancedDrawer"), false);
  show($("settingsDrawer"), false);
  show($("pluginsDrawer"), false);
  show($("advancedBackdrop"), false);
  $("advancedToggle").setAttribute("aria-expanded", "false");
}
function openSideDrawer(id) {
  closeSideDrawers();
  show($(id), true);
  if (id === "advancedDrawer") {
    show($("advancedBackdrop"), true);
    $("advancedToggle").setAttribute("aria-expanded", "true");
  }
}function selectContextTab(tab) {
  // Settings and Plugins are independent drawers, never context tabs.
  if (tab === "settings") { openSideDrawer("settingsDrawer"); loadCredentials(); return; }
  if (tab === "plugins") { openSideDrawer("pluginsDrawer"); loadPlugins(); return; }
  state.contextTab = tab;
  $$(".context-tab").forEach(b => {
    const active = b.dataset.tab === tab;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  });
  const views = { plan: "view-plan", files: "view-files", diff: "view-diff", logs: "view-logs" };
  for (const [key, id] of Object.entries(views)) show($(id), key === tab);
  toggleContext(true);
  if (tab === "files") refreshFileTree();
  if (tab === "diff") refreshReview();
}

/* ---------- session list ---------- */
function workspaceGroups(sessions) {
  const groups = new Map();
  for (const session of sessions) {
    const key = session.project_root || "";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(session);
  }
  const ordered = Array.from(groups.entries()).sort((a, b) => {
    if (!a[0]) return 1;
    if (!b[0]) return -1;
    return workspaceLabel(a[0]).localeCompare(workspaceLabel(b[0]), "zh-CN");
  });
  const currentRoot = currentWorkspace();
  ordered.sort((a, b) => (samePath(a[0], currentRoot) ? -1 : 0) - (samePath(b[0], currentRoot) ? -1 : 0));
  return ordered;
}
function sessionStatus(session) {
  if (session.last_turn_status) return session.last_turn_status;
  return "";
}
function currentWorkspace() {
  return state.sessionDetail?.session?.project_root || state.task?.preview?.root
    || state.planView?.plan?.limits?.project_root || null;
}
function renderWorkspaces() {
  const list = $("workspaceList");
  list.replaceChildren();
  const query = ($("sessionSearch").value || "").trim().toLowerCase();
  const filtered = query
    ? state.sessions.filter(s => (s.title || "").toLowerCase().includes(query)
      || (s.project_root || "").toLowerCase().includes(query))
    : state.sessions;
  const groups = workspaceGroups(filtered);
  $("workspaceCount").textContent = groups.length;
  if (!groups.length) {
    list.append(el("div", "workspace-empty", query ? "没有匹配的会话" : "尚无会话。新建会话后会自动出现在这里。"));
    return;
  }
  const currentRoot = currentWorkspace();
  for (const [root, sessions] of groups) {
    const group = el("div", "workspace-group");
    const expanded = state.expandedWorkspaces.has(root) || samePath(root, currentRoot) || sessions.some(s => s.session_id === state.currentSessionId) || !root;
    if (!expanded) group.classList.add("collapsed");
    const row = el("button", "workspace-row" + (samePath(root, currentRoot) ? " current" : ""));
    row.type = "button";
    row.title = root || "未绑定 Workspace 的会话";
    row.append(svg(["m3 5.5 5-3 5 3-5 3-5-3Z", "M3 8.5l5 3 5-3", "M3 11.5l5 3 5-3"], 13));
    row.lastChild.classList.add("chevron");
    row.append(svg(["M2 4.5A1.5 1.5 0 0 1 3.5 3h3l1.5 2h4.5A1.5 1.5 0 0 1 14 6.5v5A1.5 1.5 0 0 1 12.5 13h-9A1.5 1.5 0 0 1 2 11.5Z"], 13));
    row.lastChild.classList.add("folder-icon");
    const name = el("span", "workspace-name", workspaceLabel(root));
    row.append(name);
    const count = el("span", "section-count", String(sessions.length));
    row.append(count);
    const add = el("span", "workspace-add", "+");
    add.title = "在此 Workspace 新建会话";
    add.setAttribute("role", "button");
    add.addEventListener("click", (event) => { event.stopPropagation(); newSession(root); });
    row.append(add);
    row.addEventListener("click", () => {
      if (state.expandedWorkspaces.has(root)) state.expandedWorkspaces.delete(root);
      else state.expandedWorkspaces.add(root);
      renderWorkspaces();
    });
    group.append(row);
    const items = el("div", "session-items");
    for (const session of sessions) {
      items.append(renderSessionItem(session));
    }
    group.append(items);
    list.append(group);
  }
}
function renderSessionItem(session) {
  const item = el("button", "session-item" + (session.session_id === state.currentSessionId ? " active" : ""));
  item.type = "button";
  item.title = `${titleForSession(session)}\n${session.project_root || "未绑定 Workspace"}`;
  const status = sessionStatus(session);
  const dot = el("span", `session-status-dot ${status || ""}`);
  item.append(dot);
  const main = el("span", "session-item-main");
  main.append(el("span", "session-item-title", titleForSession(session)));
  const metaParts = [];
  if (status && TURN_LABEL[status]) metaParts.push(TURN_LABEL[status]);
  if (session.turn_count) metaParts.push(`${session.turn_count} 轮`);
  if (!session.turn_count) metaParts.push(session.mode === "coding" ? "未发送任务" : "文档任务");
  if (session.updated_at) metaParts.push(shortTime(session.updated_at));
  main.append(el("span", "session-item-meta", metaParts.join(" · ") || "空白会话"));
  item.append(main);
  const more = el("span", "row-more", "⋯");
  more.setAttribute("role", "button");
  more.title = "重命名或删除";
  more.addEventListener("click", (event) => {
    event.stopPropagation();
    openSessionMenu(session, event);
  });
  item.append(more);
  item.addEventListener("click", () => openSession(session.session_id));
  return item;
}
function openSessionMenu(session, event) {
  closePopovers();
  const menu = el("div", "popover");
  menu.style.left = `${Math.min(event.clientX, innerWidth - 210)}px`;
  menu.style.top = `${event.clientY + 8}px`;
  menu.style.width = "190px";
  const rename = el("button", "popover-row"); rename.type = "button";
  rename.append(el("span", "", "重命名"), el("span", "", "✎"));
  rename.addEventListener("click", () => { menu.remove(); openRenameDialog(session); });
  const remove = el("button", "popover-row"); remove.type = "button";
  remove.append(el("span", "", "删除会话"), el("span", "", "⌫"));
  remove.addEventListener("click", async () => {
    menu.remove();
    if (!confirm(`删除会话「${titleForSession(session)}」？运行中任务与待审批 Diff 会阻止删除。`)) return;
    try {
      await request(`/api/sessions/${session.session_id}`, { method: "DELETE" });
      if (state.currentSessionId === session.session_id) { state.currentSessionId = null; resetSessionView(); }
      await loadSessions();
      toast("会话已删除", "ok");
    } catch (err) { toast(errorText(err), "error"); }
  });
  menu.append(rename, remove);
  document.body.append(menu);
  state.workspaceMenuOpen = true;
}

/* ---------- session lifecycle ---------- */
async function loadSessions() {
  try {
    const data = await request("/api/sessions?summary=true");
    state.sessions = data.sessions || [];
    renderWorkspaces();
  } catch (err) {
    $("workspaceList").replaceChildren(el("div", "workspace-muted", `会话读取失败：${errorText(err)}`));
  }
}
function resetSessionView() {
  state.sessionDetail = null; state.task = null; state.taskId = null;
  state.planView = null; state.planId = null; state.references = [];
  state.errorLog = []; state.pendingApproval = null;
  $("sessionTitle").textContent = "新会话";
  $("sessionMeta").textContent = "空白会话";
  $("workspaceChipText").textContent = currentWorkspaceValue() ? workspaceLabel(currentWorkspaceValue()) : "尚未选择工作区";
  show($("renameSessionBtn"), false);
  renderMessages();
  renderPlanPanel();
  renderDiffPanel();
  renderLogs();
  show($("emptyState"), true);
  show($("messageList"), false);
  show($("stopBtn"), false);
  updateComposerState();
}
async function openSession(sessionId, { silent = false } = {}) {
  if (!sessionId) return;
  try {
    const data = await request(`/api/sessions/${sessionId}`);
    const changed = state.currentSessionId !== sessionId;
    state.currentSessionId = sessionId;
    state.sessionEpoch = (state.sessionEpoch || 0) + 1;
    state.sessionDetail = data;
    state.references = data.references || [];
    if (changed) {
      state.errorLog = [];
      state.planView = null; state.planId = null;
      state.task = null; state.taskId = null;
    }
    const session = data.session;
    $("sessionTitle").textContent = session.title || "未命名会话";
    show($("renameSessionBtn"), true);
    $("workspaceChipText").textContent = session.project_root ? workspaceLabel(session.project_root) : "尚未选择工作区";
    const lastTask = [...(data.tasks || [])].reverse().find(t => t.task_id);
    if (lastTask?.task_id) {
      state.taskId = lastTask.task_id;
      state.task = { ...(state.task || {}), ...lastTask };
    } else {
      state.taskId = data.turns?.length ? null : state.taskId;
    }
    const plans = data.plans || [];
    if (plans.length) {
      const plan = plans[0];
      state.planId = plan.plan_id;
      await loadPlan(plan.plan_id, { silent: true });
    } else {
      state.planView = null; state.planId = null;
    }
    if (state.taskId) await refreshTask({ silent: true });
    renderSessionMeta();
    renderMessages();
    renderPlanPanel();
    renderDiffPanel();
    renderLogs();
    renderReferences();
    await loadSessions();
    await refreshReview();
    // Restored pending work raises a non-interrupting attention dot; it never
    // force-switches the panel the user is reading.
    updateContextAttention();
    schedulePolling();
    loadWorkspaceFileRoot();
    if (!silent) {
      const url = new URL(location.href);
      url.searchParams.set("session_id", sessionId);
      url.searchParams.delete("task_id"); url.searchParams.delete("plan_id");
      history.replaceState(null, "", url);
    }
  } catch (err) {
    if (!silent) toast(`无法打开会话：${errorText(err)}`, "error");
  }
}
/* The desktop launcher loads the app, then reloads it after setting the
 * instance cookie. The first load can finish after the second has already
 * restored a session; that late bootstrap must not reset the newer view. */
function renderSessionMeta() {
  const detail = state.sessionDetail;
  if (!detail) return;
  const turns = detail.turns || [];
  const last = turns[turns.length - 1];
  const status = last?.status;
  const chip = $("sessionRunChip");
  const taskStatus = state.task?.status;
  const displayStatus = (taskStatus && !FINAL_TASK_STATES.has(taskStatus)) || (status && RUNNING_TURN_STATES.has(status))
    ? (taskStatus === "awaiting_approval" ? "awaiting_approval" : (taskStatus || status))
    : (taskStatus || status);
  if (displayStatus) {
    chip.textContent = STATUS_LABEL[displayStatus] || displayStatus;
    chip.className = `run-state-chip ${displayStatus}`;
    show(chip, true);
  } else show(chip, false);
  const metaParts = [];
  if (detail.session.mode === "coding") metaParts.push("Build 就绪");
  else metaParts.push("文档任务");
  if (turns.length) metaParts.push(`${turns.length} 轮对话`);
  if (state.task?.model_identity?.model) metaParts.push(state.task.model_identity.model);
  $("sessionMeta").textContent = metaParts.join(" · ");
  const running = Boolean((state.task && ["queued", "running"].includes(state.task.status))
    || (status && RUNNING_TURN_STATES.has(status)));
  show($("stopBtn"), running);
  updateComposerState();
}
function newSession(projectRoot = null) {
  const root = projectRoot || currentWorkspaceValue() || null;
  openNewSession(root);
}
function openNewSession(root) {
  // A coding session starts in Build so the very first task can actually
  // produce a reviewable candidate Diff; Plan remains one click away and is
  // still enforced server-side. Office sessions never write files.
  createSession({ title: "新会话", mode: root ? "coding" : "office", project_root: root })
    .then(() => {
      if (root) { state.planMode = "build"; updateComposerState(); }
    })
    .catch(err => toast(errorText(err), "error"));
}
async function createSession(payload, { deferTitle = null } = {}) {
  const body = { ...payload };
  if (state.provider && state.modelId) {
    body.provider = state.provider;
    body.model = state.modelId;
  }
  const record = await request("/api/sessions", { method: "POST", body: JSON.stringify(body) });
  // Carry any draft typed before the session existed into the new Composer.
  const draft = $("composerInput").value;
  await openSession(record.session_id, { silent: true });
  if (draft) { $("composerInput").value = draft; autoGrowComposer(); }
  if (deferTitle) state.pendingFirstTitle = { sessionId: record.session_id, message: deferTitle };
  $("composerInput").focus();
  setNotice("新会话已创建。描述任务后按 Enter 发送。");
  return record;
}
/* Deterministic local title extraction: no extra LLM request, no first-letter
   truncation, and never derived from a tool call. */
function deriveSessionTitle(message) {
  let text = String(message || "")
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/`[^`]*`/g, " ")
    .replace(/https?:\/\/\S+/g, " ")
    .replace(/项目在\s*\S+/gu, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!text) return "新会话";
  text = text.replace(/^(请|麻烦|帮我|帮忙|劳驾|需要你|我想让你|我想请你)\s*/u, "")
    .replace(/^(你|您)(能|可以)?\s*/u, "");
  const clauses = text.split(/[。；;！!？?\n]/).map(part => part.trim()).filter(Boolean);
  const actionStart = /^(排查|修复|重构|实现|新增|添加|删除|移除|分析|检查|定位|优化|总结|解释|梳理|读取|生成|更新|整理|测试|review|fix|refactor|implement|add|remove|analyze|inspect|summarize)/iu;
  const chosen = clauses.find(part => actionStart.test(part))
    || clauses.find(part => part.length >= 4) || clauses[0] || text;
  let title = (chosen.split(/(?:，|,|并且|然后|同时)/)[0] || chosen).trim();
  title = title.replace(/^包位于\s*\S+\s*/u, "").trim();
  const match = title.match(/^(排查|修复|重构|实现|新增|添加|删除|移除|分析|检查|定位|优化|总结|解释|梳理|读取|生成|更新|整理|测试)[^。；;！!？?]{2,40}/u)
    || title.match(/^(review|fix|refactor|implement|add|remove|analyze|inspect|summarize)\b.{2,48}/i)
    || title.match(/^(排查|修复|重构|实现|新增|添加|删除|移除|分析|检查|定位|优化|总结|解释|梳理|读取|生成|更新|整理|测试).{0,40}/u);
  if (match) title = match[0];
  title = title.replace(/[，,。；;：:、\s]+$/u, "").trim();
  if (title.length > 36) title = title.slice(0, 36).replace(/[，,。；;：:、\s]+$/u, "") + "…";
  // Never hand back a bare token like "新会话" when the user typed real text.
  if (title === "新会话" || !title) title = chosen.trim().slice(0, 36) || "新会话";
  return title;
}
async function maybeAutoTitle(message) {
  const sessionId = state.currentSessionId;
  if (!sessionId) return;
  const record = state.sessionDetail?.session;
  const pending = state.pendingFirstTitle;
  const isPlaceholder = !record?.title || isPlaceholderTitle(record.title);
  if (!isPlaceholder && !(pending && pending.sessionId === sessionId)) return;
  const title = deriveSessionTitle(message);
  if (!title || title === "新会话") return;
  try {
    await request(`/api/sessions/${sessionId}`, { method: "PATCH", body: JSON.stringify({ title }) });
    state.pendingFirstTitle = null;
  } catch { /* title is cosmetic; never block the task */ }
}
async function renameCurrentSession() {
  if (!state.sessionDetail) return;
  openRenameDialog(state.sessionDetail.session);
}
function openRenameDialog(session) {
  $("renameInput").value = session.title || "";
  show($("renameDialog"), true);
  setTimeout(() => { $("renameInput").focus(); $("renameInput").select(); }, 30);
}
async function saveRename() {
  const sessionId = state.sessionDetail?.session?.session_id;
  const title = $("renameInput").value.trim();
  if (!sessionId || !title) return;
  try {
    await request(`/api/sessions/${sessionId}`, { method: "PATCH", body: JSON.stringify({ title }) });
    show($("renameDialog"), false);
    await openSession(sessionId, { silent: true });
    toast("会话已重命名", "ok");
  } catch (err) { toast(errorText(err), "error"); }
}

/* ---------- task polling ---------- */
async function refreshTask({ silent = false } = {}) {
  if (!state.taskId) return;
  try {
    const task = await request(`/api/tasks/${state.taskId}`);
    state.task = task;
    if (!task.model_identity?.model) state.modelId = state.modelId || "";
    renderTask();
    if (FINAL_TASK_STATES.has(task.status)) stopPolling();
  } catch (err) {
    if (!silent) setNotice(`任务状态读取失败：${errorText(err)}`, "error");
  }
}
function renderTask() {
  const task = state.task;
  if (!task) { renderSessionMeta(); return; }
  renderMessages();
  renderPlanPanel();
  renderDiffPanel();
  renderLogs();
  renderSessionMeta();
  if (task.status === "awaiting_approval") {
    // Keep the review OBJECT; a review id is not enough to render a Diff.
    if (task.preview) state.pendingApproval = task.preview;
    if (state.contextTab === "diff" && contextIsOpen()) refreshReview();
  } else {
    state.pendingApproval = null;
  }
  updateContextAttention();
}
function schedulePolling() {
  stopPolling();
  const shouldPoll = () => {
    const taskLive = state.task && !FINAL_TASK_STATES.has(state.task.status);
    const turnLive = (state.sessionDetail?.turns || []).some(t => RUNNING_TURN_STATES.has(t.status));
    return Boolean(taskLive || turnLive || (state.sentAt && Date.now() - state.sentAt < 15000));
  };
  if (!shouldPoll()) return;
  state.pollTimer = setInterval(async () => {
    if (state.taskId) await refreshTask({ silent: true });
    // The background turn persists assistant/tool messages AFTER the initial
    // session fetch, so refresh the transcript too while a run is live.
    if (state.currentSessionId) await refreshConversation();
    if (!shouldPoll()) stopPolling();
  }, 1800);
}
async function refreshConversation() {
  if (!state.currentSessionId) return;
  try {
    const data = await request(`/api/sessions/${state.currentSessionId}`);
    // Ignore a response that arrived after the user switched sessions.
    if (data.session?.session_id !== state.currentSessionId) return;
    state.sessionDetail = data;
    renderMessages();
    renderSessionMeta();
  } catch { /* transient; the task poll keeps the UI honest */ }
}
function stopPolling() {
  if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
}

/* ---------- conversation render ---------- */
function messageTimeline() {
  const detail = state.sessionDetail;
  const task = state.task;
  const items = [];
  const messages = detail?.messages || [];
  const turns = detail?.turns || [];
  const turnByFirstMessage = new Map();
  for (const turn of turns) {
    turnByFirstMessage.set(turn.turn_id, turn);
  }
  // Pair each tool result with the originating call so a call renders once.
  const calls = new Map();
  for (const message of messages) {
    for (const call of message.tool_calls || []) {
      if (call?.id) calls.set(call.id, { name: call.function?.name || "tool",
        args: safeJson(call.function?.arguments) });
    }
  }
  // Anchor each turn with the session store's user_message even when the
  // background runner has persisted tool/assistant rows but not the user row
  // yet (or when replaying a truncated transcript).
  const seenTurns = new Set();
  for (const turn of turns) {
    if (!turn.user_message) continue;
    if (messages.some(m => m.turn_id === turn.turn_id && m.role === "user")) continue;
    items.push({ type: "user", message: { role: "user", content: turn.user_message,
      turn_id: turn.turn_id, created_at: turn.created_at } });
    seenTurns.add(turn.turn_id);
  }
  let lastTurn = null;
  for (const message of messages) {
    if (message.turn_id !== lastTurn) {
      lastTurn = message.turn_id;
      const turn = turnByFirstMessage.get(lastTurn);
      if (turn?.sequence > 1) items.push({ type: "divider", label: `第 ${turn.sequence} 轮` });
    }
    if (message.role === "user") {
      if (seenTurns.has(message.turn_id)) continue;
      items.push({ type: "user", message });
    }
    else if (message.role === "assistant") items.push({ type: "assistant", message });
    else if (message.role === "tool") {
      const call = calls.get(message.tool_call_id) || {};
      items.push({ type: "tool", message, call });
    }
  }
  if (task?.events?.length) {
    items.push({ type: "task-events", events: task.events, status: task.status });
  }
  if (task?.error) items.push({ type: "error", text: task.error });
  return items;
}
function renderMessages() {
  const list = $("messageList");
  list.replaceChildren();
  const items = messageTimeline();
  const hasContent = items.length > 0;
  show($("emptyState"), !hasContent);
  show(list, hasContent);
  if (!hasContent) return;
  const seenToolEvents = new Set();
  const seenErrors = new Set();
  for (const item of items) {
    if (item.type === "divider") {
      list.append(el("div", "turn-divider", item.label));
    } else if (item.type === "user") {
      list.append(renderUserMessage(item.message));
    } else if (item.type === "assistant") {
      list.append(renderAssistantMessage(item.message));
    } else if (item.type === "tool") {
      const key = `${item.message.tool_call_id}:${item.message.sequence}`;
      if (seenToolEvents.has(key)) continue;
      seenToolEvents.add(key);
      list.append(renderToolMessage(item.message, item.call));
    } else if (item.type === "task-events") {
      for (const event of item.events) {
        if (event.kind === "tool" || event.kind === "model" || event.kind === "session") continue;
        if (event.kind === "error") {
          const key = `error:${event.message}:${event.time}`;
          if (seenErrors.has(key)) continue;
          seenErrors.add(key);
          list.append(renderAgentEvent(event));
        }
      }
      const running = !["completed", "awaiting_approval", "rejected", "cancelled"].includes(item.status);
      if (running) {
        const lastAssistant = [...(state.sessionDetail?.messages || [])].reverse()
          .find(m => m.role === "assistant");
        for (const call of lastAssistant?.tool_calls || []) {
          const resultSeen = (state.sessionDetail?.messages || []).some(
            m => m.role === "tool" && m.tool_call_id === call.id);
          if (!resultSeen) {
            list.append(renderToolCard({ name: call.function?.name || "tool",
              args: safeJson(call.function?.arguments), status: "running" }));
          }
        }
        list.append(renderThinking(item.status));
      }
      if (item.status === "awaiting_approval" && state.task?.preview) {
        list.append(renderApprovalCard(state.task.preview));
      }
    } else if (item.type === "error") {
      const key = `error:${item.text}`;
      if (seenErrors.has(key)) continue;
      seenErrors.add(key);
      const card = el("div", "error-card");
      card.append(el("strong", "", "执行失败"));
      card.append(document.createTextNode(item.text));
      list.append(card);
    }
  }
  scrollConversationToBottom();
}
function renderUserMessage(message) {
  const wrap = el("div", "message user");
  const head = el("div", "message-head");
  head.append(el("span", "message-avatar", "你"));
  head.append(el("span", "", clock(message.created_at ? new Date(message.created_at * 1000).toISOString() : "")));
  wrap.append(head);
  const body = el("div", "message-body", truncate(message.content, 12000));
  wrap.append(body);
  return wrap;
}
function renderAssistantMessage(message) {
  const wrap = el("div", "message assistant");
  const head = el("div", "message-head");
  head.append(el("span", "message-avatar", "✦"), el("span", "", "TaskBuddy"));
  wrap.append(head);
  // Tool calls are rendered from their tool RESULT rows (paired in
  // messageTimeline); painting them here would duplicate every call.
  if (message.content) wrap.append(el("div", "message-body", truncate(message.content, 20000)));
  return wrap;
}
function renderToolMessage(message, call = {}) {
  const parsed = safeJson(message.content);
  const ok = parsed && parsed.ok !== false;
  const args = call.args || message.args;
  const desc = toolDescription(call.name || message.name, args, parsed);
  return renderToolCard({ name: call.name || message.name || "tool", args, result: parsed, ok,
    raw: message.content, desc });
}
function toolDescription(name, args, result) {
  if (result?.error?.message) return result.error.message;
  if (name === "read_file") return args?.path || result?.path || "";
  if (name === "edit_file" || name === "write_file") return args?.path || "";
  if (name === "glob_files") return args?.pattern || "";
  if (name === "grep_code") return args?.pattern || "";
  if (name === "run_tests") return args?.phase ? `phase ${args.phase}` : "";
  if (name === "preview_diff") return "生成待审 Diff";
  if (name === "get_plan") return "读取计划";
  return "";
}
function renderToolCard({ name, args, result, ok = true, raw, status, desc }) {
  const details = el("details", "tool-card" + (ok === false ? " warn" : ""));
  const summary = el("summary");
  const icon = el("span", "tool-icon", ok === false ? "!" : "›");
  summary.append(icon);
  summary.append(el("span", "tool-name", name));
  const description = desc || result?.error?.message || result?.summary
    || (args ? truncate(JSON.stringify(args), 80) : "") || "";
  if (description) summary.append(el("span", "tool-desc", description));
  if (status) summary.append(el("span", "tool-tag", status));
  details.append(summary);
  const detail = el("div", "tool-detail");
  const payload = raw
    ? JSON.stringify({ input: args || undefined, result }, null, 2)
    : JSON.stringify({ input: args, result }, null, 2);
  detail.append(el("pre", "", truncate(payload, 12000)));
  details.append(detail);
  return details;
}
function renderAgentEvent(event) {
  const card = el("div", "error-card");
  card.append(el("strong", "", event.kind === "recovery" ? "恢复提示" : "Agent 提示"));
  card.append(document.createTextNode(event.message));
  return card;
}
function renderThinking(status) {
  const node = el("div", "thinking");
  node.append(el("span", "", status === "queued" ? "排队中" : "Agent 正在工作"));
  const dots = el("span", "thinking-dots");
  dots.append(el("i"), el("i"), el("i"));
  node.append(dots);
  return node;
}
function renderApprovalCard(preview) {
  const card = el("div", "tool-card");
  card.style.marginLeft = "27px";
  const summary = el("summary");
  summary.append(el("span", "tool-icon", "±"));
  summary.append(el("span", "tool-name", "待审批 Diff"));
  summary.append(el("span", "tool-desc", preview.files
    ? `${preview.files.length} 个文件 · ${preview.conflict ? "存在冲突" : "版本检查通过"}` : "等待审核"));
  card.append(summary);
  const detail = el("div", "tool-detail");
  detail.append(el("pre", "", (preview.diff || "").slice(0, 4000)));
  const actions = el("div", "approval-row");
  const review = el("button", "secondary-button compact", "在 Diff 面板审核");
  review.type = "button";
  review.addEventListener("click", () => selectContextTab("diff"));
  actions.append(review);
  detail.append(actions);
  card.append(detail);
  return card;
}
function safeJson(text) {
  if (text === undefined || text === null || text === "") return null;
  if (typeof text === "object") return text;
  try { return JSON.parse(text); } catch { return null; }
}
function scrollConversationToBottom() {
  const box = $("conversation");
  if (!box) return;
  // Never yank a user who is reading history back to the bottom on every poll.
  const distanceFromBottom = box.scrollHeight - box.scrollTop - box.clientHeight;
  const nearBottom = distanceFromBottom < 140;
  if (nearBottom || state.sentAt) {
    box.scrollTop = box.scrollHeight;
    state.sentAt = 0;
  }
}

/* ---------- composer ---------- */
function updateComposerState() {
  const task = state.task;
  const running = Boolean(task && ["queued", "running"].includes(task.status));
  $("sendBtn").disabled = state.sending;
  $("composerInput").disabled = running;
  const mode = state.planMode === "build" ? "Build" : "Plan";
  $("planModeText").textContent = mode;
  $("composerModeText").textContent = mode;
  $("planModeToggle").setAttribute("aria-pressed", String(state.planMode === "build"));
  $("permissionHint").querySelector("span").textContent = state.planMode === "build" ? "写入需审批" : "只读模式";
  const ident = task?.model_identity || state.sessionDetail?.session?.meta?.model_identity || {};
  const label = ident.model ? ident.model : (state.modelId || "继承配置");
  $("modelPillText").textContent = label;
  $("modelDot").style.background = ident.provider || state.provider ? "var(--green)" : "var(--text-faint)";
  $("settingsModel").textContent = label;
  $("settingsProvider").textContent = ident.provider || state.provider || "现有配置";
}
function setPlanMode(mode) {
  state.planMode = mode === "build" ? "build" : "plan";
  updateComposerState();
  if (state.planId) {
    request(`/api/plans/${state.planId}/mode/${state.planMode}`, { method: "POST" })
      .then(() => loadPlan(state.planId, { silent: true }))
      .catch(err => toast(errorText(err), "error"));
  }
  setNotice(state.planMode === "build"
    ? "Build 模式：可执行写入型步骤，Diff 仍必须人工批准后才写回。"
    : "Plan 模式：只读探索，不会执行写入型步骤。", state.planMode === "build" ? "warn" : "");
}
async function sendMessage() {
  if (state.composing || state.sending) return;
  const message = $("composerInput").value.trim();
  if (!message) { $("composerInput").focus(); return; }
  if (!state.currentSessionId) {
    await createSession({ title: "新会话", mode: currentWorkspaceValue() ? "coding" : "office",
      project_root: currentWorkspaceValue() }, { deferTitle: message });
  }
  const session = state.sessionDetail?.session;
  const coding = session?.mode === "coding";
  if (coding) {
    const root = currentWorkspaceValue();
    if (!root) {
      toast("编程会话需要先打开 Workspace。", "error");
      openSideDrawer("advancedDrawer");
      return;
    }
    if (!$("codeDisclosure").checked) {
      openSideDrawer("advancedDrawer");
      $("codingRoot").focus();
      toast("发送前需要在高级设置中明确勾选代码片段发送授权。", "error");
      return;
    }
  }
  const payload = { message, references: $("refSession").value ? [$("refSession").value] : [] };
  if (coding) {
    // The server still enforces Plan/Build; this is the per-turn choice sent
    // with the message. A new workspace opens in Build so it can produce a
    // candidate Diff, while Plan can be selected explicitly.
    payload.authorized_directory = currentWorkspaceValue();
    payload.allow_model_code_context = true;
    payload.mode = state.planMode;
    const target = $("targetTests").value.split(",").map(s => s.trim()).filter(Boolean);
    const regression = $("regressionTests").value.split(",").map(s => s.trim()).filter(Boolean);
    if (target.length && regression.length) payload.verification = { target_tests: target, regression_tests: regression };
  }
  state.sending = true;
  state.sentAt = Date.now();
  $("sendBtn").disabled = true;
  setNotice("");
  // The draft is cleared only after the server accepts the turn, so a failed
  // request always leaves the user's text intact.
  try {
    const out = await request(`/api/sessions/${state.currentSessionId}/turns`,
      { method: "POST", body: JSON.stringify(payload) });
    state.taskId = out.task_id || null;
    state.task = null;
    $("composerInput").value = "";
    autoGrowComposer();
    await maybeAutoTitle(message);
    await openSession(state.currentSessionId, { silent: true });
    schedulePolling();
    renderMessages();
  } catch (err) {
    const messageText = errorText(err);
    setNotice(messageText, "error");
    toast(messageText, "error");
  } finally {
    state.sending = false;
    updateComposerState();
  }
}
function autoGrowComposer() {
  const input = $("composerInput");
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 220)}px`;
}

/* ---------- plan ---------- */
async function loadPlan(planId, { silent = false } = {}) {
  if (!planId) return null;
  try {
    const view = await request(`/api/plans/${planId}`);
    state.planView = view;
    state.planId = view.plan?.plan_id || planId;
    state.planMode = view.plan?.mode === "build" ? "build" : "plan";
    renderPlanPanel();
    updateComposerState();
    if (!silent) toast("计划已更新");
    return view;
  } catch (err) {
    if (!silent) toast(`计划读取失败：${errorText(err)}`, "error");
    return null;
  }
}
function renderPlanPanel() {
  const view = state.planView;
  show($("planEmpty"), !view);
  show($("planContent"), Boolean(view));
  if (!view) { $("planBadge").textContent = "未创建"; renderDiffPanel(); return; }
  const plan = view.plan || {};
  $("planBadge").textContent = PLAN_STATE_LABEL[plan.state] || plan.state || "—";
  $("planBadge").className = `run-badge ${plan.state || ""}`;
  $("planGoal").textContent = plan.goal || "";
  $("deliveryHelp").textContent = plan.delivery_stage
    ? `交付：${DELIVERY_LABEL[plan.delivery_stage] || plan.delivery_stage}${plan.delivery?.note ? " · " + plan.delivery.note : ""}`
    : "交付：未开始（计划完成不等于代码已写回）";
  $("deliveryHelp").className = "panel-note" + (plan.delivery_stage === "APPLIED" ? " ok" : "");
  const steps = view.steps || [];
  $("planStepCount").textContent = steps.length;
  const tree = $("planTree");
  tree.replaceChildren();
  if (!steps.length) tree.append(el("div", "panel-empty small", "计划尚无步骤。"));
  for (const step of steps) {
    const row = el("div", `plan-step state-${step.state}`);
    row.append(el("span", "step-seq", String(step.sequence ?? "")));
    const main = el("div", "step-main");
    main.append(el("div", "step-title", `${step.role ? `[${step.role}] ` : ""}${step.title}`));
    const meta = [STEP_LABEL[step.state] || step.state];
    if (step.depends_on?.length) meta.push(`依赖 ${step.depends_on.length}`);
    if (step.file_scope?.length) meta.push(truncate(step.file_scope.join(", "), 90));
    main.append(el("div", "step-meta", meta.join(" · ")));
    row.append(main);
    row.append(el("span", "step-state", STEP_LABEL[step.state] || step.state));
    tree.append(row);
  }
  const runs = view.runs || [];
  $("planAgentCount").textContent = runs.length;
  const agents = $("planAgents");
  agents.replaceChildren();
  if (!runs.length) agents.append(el("div", "panel-empty small", "尚无子 Agent 运行。"));
  for (const run of runs) {
    const card = el("div", "plan-agent");
    const top = el("div", "plan-agent-top");
    top.append(el("span", "agent-role", run.role));
    top.append(el("span", `agent-state ${run.state}`, RUN_LABEL[run.state] || run.state));
    const ms = run.started_at && run.finished_at ? ((run.finished_at - run.started_at) * 1000).toFixed(1) + "s" : "";
    if (ms) top.append(el("span", "agent-state", ms));
    card.append(top);
    if (run.model_identity?.model) card.append(el("div", "agent-summary", `模型：${run.model_identity.model}`));
    if (run.result?.summary) card.append(el("div", "agent-summary", truncate(run.result.summary, 240)));
    if (run.error) card.append(el("div", "agent-summary danger", run.error));
    agents.append(card);
  }
  const revisions = (view.revisions || []).map(r => `revision ${r.revision}: ${r.reason}`).join("\n");
  const events = (view.events || []).slice(-30).map(e =>
    `${new Date(e.created_at * 1000).toLocaleTimeString()} ${e.kind}`).join("\n");
  $("planEvents").textContent = [revisions, events].filter(Boolean).join("\n\n") || "尚无事件。";
  $("planHelp").textContent = plan.error ? `错误：${plan.error}` : "";
  const stateName = plan.state;
  $("approvePlanBtn").disabled = !["DRAFT", "AWAITING_APPROVAL"].includes(stateName);
  $("runPlanBtn").disabled = !["ACTIVE", "BLOCKED"].includes(stateName);
  $("pausePlanBtn").disabled = !["ACTIVE"].includes(stateName);
  $("resumePlanBtn").disabled = !["PAUSED", "BLOCKED"].includes(stateName);
  $("cancelPlanBtn").disabled = !["DRAFT", "AWAITING_APPROVAL", "ACTIVE", "PAUSED", "BLOCKED"].includes(stateName);
  $("integratePlanBtn").disabled = !["ACTIVE", "COMPLETED", "BLOCKED"].includes(stateName);
  renderDiffPanel();
}
async function createPlan({ auto = false } = {}) {
  const goal = $("composerInput").value.trim() || state.task?.goal || "";
  const root = currentWorkspaceValue();
  if (goal.length < 8) { toast("请先输入至少 8 个字的目标。", "error"); return; }
  if (!root) { toast("请先打开一个 Workspace。", "error"); selectContextTab("files"); return; }
  setNotice(auto ? "主 Agent 正在读取 Repo Map 并自主规划…" : "正在生成计划草稿…");
  try {
    let view;
    if (auto) {
      view = await request("/api/plans/auto", { method: "POST", body: JSON.stringify({
        goal, authorized_directory: root, session_id: state.currentSessionId || undefined,
        max_concurrent: 2, mode: state.planMode }) });
    } else {
      view = await request("/api/plans", { method: "POST", body: JSON.stringify({
        goal, authorized_directory: root, session_id: state.currentSessionId || undefined,
        max_concurrent: 2, steps: [
          { title: "探索核心实现文件", role: "explore", detail: goal },
          { title: "探索测试与调用方", role: "explore" },
        ] }) });
    }
    state.planView = view; state.planId = view.plan.plan_id;
    renderPlanPanel();
    updateComposerState();
    selectContextTab("plan");
    setNotice("计划已生成，批准后才会执行。");
  } catch (err) {
    setNotice(errorText(err), "error");
    toast(errorText(err), "error");
  }
}
async function planAction(action, body) {
  if (!state.planId) return;
  try {
    const view = await request(`/api/plans/${state.planId}/${action}`,
      { method: "POST", body: body ? JSON.stringify(body) : undefined });
    if (view.plan) { state.planView = view; renderPlanPanel(); }
    else await loadPlan(state.planId, { silent: true });
    if (action === "run") schedulePlanPolling();
  } catch (err) { toast(errorText(err), "error"); }
}
async function integratePlan() {
  if (!state.planId) return;
  setNotice("正在整合候选补丁…");
  try {
    const view = await request(`/api/plans/${state.planId}/integrate`,
      { method: "POST", body: JSON.stringify({ run_tests: false }) });
    await loadPlan(state.planId, { silent: true });
    if (view.review) {
      setNotice("整合 Diff 已生成，原项目未改动，等待人工审批。");
      selectContextTab("diff");
    } else {
      const reason = view.conflicts || view.provenance_errors || view.baseline_errors || view;
      setNotice(`整合未完成：${truncate(JSON.stringify(reason), 240)}`, "error");
    }
  } catch (err) {
    setNotice(errorText(err), "error");
  }
}
function schedulePlanPolling() {
  if (state.planPollTimer) clearInterval(state.planPollTimer);
  state.planPollTimer = setInterval(async () => {
    if (!state.planId) { clearInterval(state.planPollTimer); state.planPollTimer = null; return; }
    await loadPlan(state.planId, { silent: true });
    if (PLAN_ENDED.has(state.planView?.plan?.state)) {
      clearInterval(state.planPollTimer); state.planPollTimer = null;
    }
  }, 2400);
}

/* ---------- diff review ---------- */
async function refreshReview() {
  if (!state.planId && !state.taskId) { renderDiffPanel(); return; }
  // A plan integration review takes precedence; otherwise use the single-agent
  // task preview already embedded in the task payload.
  if (state.planId) {
    const plan = state.planView?.plan;
    if (plan && ["AWAITING_APPROVAL", "TESTS_PASSED"].includes(plan.delivery_stage)) {
      try {
        const review = await request(`/api/plans/${state.planId}/review`);
        state.pendingApproval = review;
      } catch { /* no review is a normal state */ }
    }
  }
  if (!state.pendingApproval && state.task?.preview) state.pendingApproval = state.task.preview;
  renderDiffPanel();
}
function renderDiffPanel() {
  const review = state.pendingApproval || (state.task?.status === "awaiting_approval" ? state.task.preview : null)
    || (state.planView?.plan?.delivery_stage && ["AWAITING_APPROVAL", "TESTS_PASSED"].includes(state.planView.plan.delivery_stage) ? state.pendingApproval : null);
  show($("diffEmpty"), !review);
  show($("diffContent"), Boolean(review));
  if (!review) return;
  const isPlan = Boolean(state.planId && review.delivery_stage);
  const stage = review.delivery_stage || "AWAITING_APPROVAL";
  $("diffBadge").textContent = DELIVERY_LABEL[stage] || stage;
  $("diffBadge").className = `run-badge ${stage}`;
  const files = review.files || [];
  $("diffSummary").textContent = `${files.length} 个文件 · ${review.conflict ? "存在冲突，禁止批准" : "基线哈希检查通过"} · ${isPlan ? "多 Agent 整合候选" : "单 Agent 候选修改"}`;
  const list = $("diffFiles");
  list.replaceChildren();
  for (const file of files) {
    const row = el("div", "diff-file");
    row.append(el("span", "path", file.path || file.name || ""));
    row.append(el("span", "add", `+${file.added_lines ?? ""}`));
    row.append(el("span", "del", `-${file.deleted_lines ?? ""}`));
    list.append(row);
  }
  renderDiffText(review.diff || "");
  const conflict = $("diffConflict");
  if (review.conflict) {
    conflict.textContent = "原项目文件已变化或候选版本冲突；审批已禁用。请重新执行或人工核查。";
    show(conflict, true);
  } else show(conflict, false);
  $("approveDiffBtn").disabled = Boolean(review.conflict);
  $("rejectDiffBtn").disabled = false;
  $("approveDiffBtn").textContent = isPlan ? "批准整合并写回" : "批准并写回";
}
function renderDiffText(diff) {
  const body = $("diffBody");
  body.replaceChildren();
  if (!diff) { body.textContent = "Diff 内容为空。"; return; }
  const fragment = document.createDocumentFragment();
  for (const line of diff.split("\n")) {
    let cls = "diff-line";
    if (line.startsWith("+++") || line.startsWith("---")) cls += " meta";
    else if (line.startsWith("@@")) cls += " hunk";
    else if (line.startsWith("+")) cls += " add";
    else if (line.startsWith("-")) cls += " del";
    const span = el("span", cls, line || " ");
    fragment.append(span);
  }
  body.append(fragment);
}
async function approveDiff(approved) {
  if (!state.pendingApproval) return;
  const review = state.pendingApproval;
  $("approveDiffBtn").disabled = true;
  $("rejectDiffBtn").disabled = true;
  try {
    if (state.planId && review.delivery_stage) {
      await request(`/api/plans/${state.planId}/integration/approve`, {
        method: "POST", body: JSON.stringify({ review_id: review.review_id, approved }) });
      await loadPlan(state.planId, { silent: true });
    } else if (state.taskId) {
      if (approved && state.task?.verification) {
        // Verification evidence is required for coding approvals; the backend
        // still enforces the gate. Send the approval without bypassing it.
        await request(`/api/coding/tasks/${state.taskId}/approve`, {
          method: "POST", body: JSON.stringify({ review_id: review.review_id,
            approved: true, allow_unverified_tests: false }) });
      } else if (approved) {
        await request(`/api/coding/tasks/${state.taskId}/approve`, {
          method: "POST", body: JSON.stringify({ review_id: review.review_id, approved: true }) });
      } else {
        await request(`/api/tasks/${state.taskId}/reject`, { method: "POST" });
      }
      await refreshTask();
    }
    state.pendingApproval = null;
    renderDiffPanel();
    toast(approved ? "已批准。" : "已拒绝，未写回任何文件。", "ok");
  } catch (err) {
    toast(errorText(err), "error");
  } finally {
    $("approveDiffBtn").disabled = false;
    $("rejectDiffBtn").disabled = false;
  }
}

/* ---------- activity log ---------- */
function renderLogs() {
  const list = $("logList");
  list.replaceChildren();
  const task = state.task;
  const events = task?.events || [];
  state.errorLog = events.filter(e => !e.ok || e.kind === "error");
  const filter = state.logFilter;
  const filtered = events.filter(event => {
    if (filter === "tool") return event.kind === "tool";
    if (filter === "error") return !event.ok || event.kind === "error";
    return true;
  });
  if (!filtered.length) {
    list.append(el("div", "panel-empty small", events.length ? "当前筛选没有事件。" : "Agent 事件将在这里显示。"));
  }
  for (const event of filtered.slice(-80)) {
    const row = el("div", "log-entry" + (!event.ok ? " warn" : ""));
    row.append(el("span", "log-time", clock(event.time)));
    row.append(el("span", "log-kind", event.kind));
    if (event.details) {
      const details = document.createElement("details");
      details.append(el("summary", "", event.message));
      details.append(el("pre", "", truncate(JSON.stringify(event.details, null, 2), 6000)));
      row.append(details);
    } else {
      row.append(el("span", "log-message", event.message));
    }
    list.append(row);
  }
  const verification = task?.verification;
  $("verificationBlock").textContent = verification
    ? JSON.stringify({
      real_code_execution: verification.real_code_execution,
      status: verification.status,
      sufficient: verification.verification_sufficient,
      batches: `${verification.batches_used}/${verification.max_batches}`,
      repairs: `${verification.repairs_started}/${verification.max_repairs}`,
    }, null, 2)
    : "尚无验证记录。";
  const git = task?.preview?.git;
  $("gitBlock").textContent = git
    ? (git.is_git ? `分支 ${git.branch} @ ${(git.head || "").slice(0, 10)}\n未暂存：${(git.unstaged || []).join(", ") || "无"}\n未跟踪：${(git.untracked || []).join(", ") || "无"}` : (git.note || "非 Git 目录"))
    : "尚未读取。";
}
function filterLogs(filter) {
  state.logFilter = filter;
  $$("#logFilters .filter-chip").forEach(b => b.classList.toggle("active", b.dataset.filter === filter));
  renderLogs();
}

/* ---------- workspace files ---------- */
function currentWorkspaceValue() {
  return state.sessionDetail?.session?.project_root || state.task?.preview?.root
    || state.planView?.plan?.limits?.project_root || state.fileRoot || null;
}
function loadWorkspaceFileRoot() {
  const root = currentWorkspaceValue();
  if (root) { state.fileRoot = root; $("fileRoot").textContent = root; }
}
async function refreshFileTree() {
  const root = currentWorkspaceValue();
  const box = $("fileTree");
  if (!root) {
    box.replaceChildren(el("div", "panel-empty small", "打开 Workspace 后可浏览项目文件。"));
    $("fileRoot").textContent = "尚未选择 Workspace";
    return;
  }
  state.fileRoot = root;
  $("fileRoot").textContent = state.activeFile?.dir || root;
  try {
    const data = await request(`/api/workspace/tree?directory=${encodeURIComponent(root)}&path=${encodeURIComponent(state.activeFile?.dir || "")}`);
    box.replaceChildren();
    if (state.activeFile?.dir) {
      const up = el("button", "file-row dir");
      up.type = "button";
      up.append(el("span", "file-icon", "↰"), el("span", "file-name", ".."));
      up.addEventListener("click", () => {
        const parts = state.activeFile.dir.split("/");
        parts.pop();
        state.activeFile.dir = parts.join("/");
        refreshFileTree();
      });
      box.append(up);
    }
    if (!data.entries.length) box.append(el("div", "panel-empty small", "目录为空，或所有条目都不可读取。"));
    for (const entry of data.entries) {
      const row = el("button", `file-row ${entry.type === "dir" ? "dir" : ""}`);
      row.type = "button";
      row.append(el("span", "file-icon", entry.type === "dir" ? "▸" : "·"));
      row.append(el("span", "file-name", entry.name));
      if (entry.type === "file" && entry.size !== null) row.append(el("span", "file-size", formatBytes(entry.size)));
      row.addEventListener("click", () => {
        if (entry.type === "dir") {
          state.activeFile = { ...(state.activeFile || {}), dir: entry.path };
          refreshFileTree();
        } else {
          openFilePreview(entry.path);
        }
      });
      box.append(row);
    }
  } catch (err) {
    box.replaceChildren(el("div", "panel-empty small", errorText(err)));
  }
}
function formatBytes(bytes) {
  if (bytes === null || bytes === undefined) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}
async function openFilePreview(path) {
  const root = currentWorkspaceValue();
  if (!root) return;
  try {
    const data = await request(`/api/workspace/file?directory=${encodeURIComponent(root)}&path=${encodeURIComponent(path)}`);
    state.activeFile = { ...(state.activeFile || {}), path, dir: path.split("/").slice(0, -1).join("/") };
    show($("filePreview"), true);
    $("filePreviewPath").textContent = `${data.path} · ${data.line_count} 行${data.truncated ? " · 已截断" : ""}`;
    $("filePreviewBody").textContent = data.content;
  } catch (err) { toast(errorText(err), "error"); }
}
function openWorkspaceMenu() {
  closePopovers();
  $("workspaceMenuCurrent").textContent = currentWorkspaceValue() || "尚未选择";
  $("workspacePathInput").value = currentWorkspaceValue() || "";
  const menu = $("workspaceMenu");
  const anchor = $("workspaceChip").getBoundingClientRect();
  menu.style.left = `${Math.max(12, Math.min(innerWidth - 340, anchor.left))}px`;
  menu.style.top = `${anchor.bottom + 6}px`;
  show(menu, true);
  state.workspaceMenuOpen = true;
  setTimeout(() => $("workspacePathInput").focus(), 30);
}
async function applyWorkspace(path) {
  const root = (path || "").trim();
  if (!root) return;
  if (!state.currentSessionId) {
    await createSession({ title: `新会话`,
      mode: "coding", project_root: root });
    state.planMode = "build";
    updateComposerState();
    show($("workspaceMenu"), false);
    state.workspaceMenuOpen = false;
    setNotice("Workspace 已打开。描述任务后按 Enter 发送。");
    selectContextTab("files");
    return;
  }
  try {
    await request(`/api/sessions/${state.currentSessionId}`, {
      method: "PATCH", body: JSON.stringify({ project_root: root, mode: "coding" }) });
    $("codingRoot").value = root;
    show($("workspaceMenu"), false);
    state.workspaceMenuOpen = false;
    await openSession(state.currentSessionId, { silent: true });
    selectContextTab("files");
    toast(`Workspace 已打开：${workspaceLabel(root)}`, "ok");
  } catch (err) { toast(errorText(err), "error"); }
}

/* ---------- model menu ---------- */
function openModelMenu() {
  const menu = $("modelMenu");
  if (!menu.classList.contains("hidden")) { closePopovers(); return; }
  closePopovers();
  const rect = $("modelPill").getBoundingClientRect();
  menu.style.left = `${Math.max(12, Math.min(innerWidth - 310, rect.left))}px`;
  // The composer sits at the bottom of the window: anchor the menu above it
  // and clamp into the viewport instead of letting it run off the edge.
  show(menu, true);
  const height = menu.offsetHeight;
  menu.style.top = `${Math.max(10, rect.top - height - 8)}px`;
  $("modelPill").setAttribute("aria-expanded", "true");
  renderModelMenu();
}
function renderModelMenu() {
  const list = $("modelMenuList");
  list.replaceChildren();
  if (!state.providers.length) {
    list.append(el("div", "side-muted", "读取 Provider…"));
    return;
  }
  if (!state.provider) {
    const inherit = el("button", "popover-row selected"); inherit.type = "button";
    inherit.append(el("span", "model-name", "继承现有配置"));
    inherit.append(el("span", "model-check", "✓"));
    inherit.addEventListener("click", () => applyModelSelection("", ""));
    list.append(inherit);
  }
  for (const provider of state.providers) {
    const header = el("div", "popover-section-label", provider.label + (provider.key_configured ? "" : " · 未配置密钥"));
    list.append(header);
    if (state.provider !== provider.provider) {
      const open = el("button", "popover-row"); open.type = "button";
      open.append(el("span", "model-name", "浏览模型目录…"));
      open.addEventListener("click", () => { loadProvider(provider.provider); });
      list.append(open);
      continue;
    }
    if (!state.modelCatalog.length) {
      list.append(el("div", "side-muted", "读取模型目录…"));
    }
    for (const model of state.modelCatalog) {
      const row = el("button", "popover-row" + (model.model_id === state.modelId ? " selected" : ""));
      row.type = "button";
      row.append(el("span", "model-name", model.model_id));
      if (model.protocol && model.protocol !== "chat-completions") row.append(el("span", "tag", model.protocol));
      if (model.state === "UNTESTED") row.append(el("span", "tag", "未验证"));
      if (model.tools_supported === false) row.append(el("span", "tag", "无工具"));
      if (model.model_id === state.modelId) row.append(el("span", "model-check", "✓"));
      row.addEventListener("click", () => applyModelSelection(state.provider, model.model_id));
      list.append(row);
    }
  }
}
async function loadProviders() {
  try {
    const data = await request("/api/models/providers");
    state.providers = data.providers || [];
    const select = $("providerSelect");
    select.replaceChildren(new Option("（使用现有配置）", ""));
    for (const provider of state.providers) {
      select.append(new Option(`${provider.label}${provider.key_configured ? "" : " · 未配置"}`, provider.provider));
    }
    renderModelMenu();
  } catch (err) {
    toast(`Provider 读取失败：${errorText(err)}`, "error");
  }
}
async function loadProvider(provider, { refresh = false } = {}) {
  state.provider = provider;
  $("providerSelect").value = provider;
  if ($("modelSelect")) $("modelSelect").disabled = false;
  $("modelStatus").textContent = "读取模型目录…";
  try {
    const data = await request(`/api/models?provider=${encodeURIComponent(provider)}${refresh ? "&refresh=true" : ""}`);
    state.modelCatalog = data.models || [];
    $("modelStatus").textContent = `${provider}：${state.modelCatalog.length} 个模型${data.error ? " · " + data.error : ""}`;
    // Only touch the model control that actually exists in this layout.
    if ($("modelSelect")) $("modelSelect").disabled = false;
    renderModelMenu();
    renderModelOptions();
  } catch (err) {
    $("modelStatus").textContent = `模型目录读取失败：${errorText(err)}`;
    renderModelMenu();
  }
}
function renderModelOptions() {
  const modelSelect = $("modelSelect");
  if (!modelSelect) return;
  const previous = modelSelect.value;
  const provider = $("providerSelect").value;
  modelSelect.replaceChildren(new Option(provider ? "（继承现有模型）" : "（选择 Provider 后可选模型）", ""));
  modelSelect.disabled = !provider;
  for (const model of state.modelCatalog) modelSelect.append(new Option(model.model_id, model.model_id));
  modelSelect.value = previous;
  for (const id of ["rolePlanner", "roleExplore", "roleImplement", "roleReview"]) {
    const select = $(id);
    if (!select) continue;
    const keep = select.value;
    select.replaceChildren(new Option("（继承主模型）", ""));
    for (const model of state.modelCatalog) {
      select.append(new Option(model.model_id, `${model.provider}::${model.model_id}`));
    }
    select.value = keep;
  }
}
async function applyModelSelection(provider, model) {
  if (!provider) {
    state.provider = ""; state.modelId = ""; state.modelProtocol = null;
    if (state.currentSessionId) {
      try {
        await request(`/api/sessions/${state.currentSessionId}/model`, { method: "POST",
          body: JSON.stringify({ provider: null, model: null, role_models: {} }) });
        await openSession(state.currentSessionId, { silent: true });
      } catch (err) { toast(errorText(err), "error"); }
    }
    closePopovers(); updateComposerState(); return;
  }
  state.provider = provider;
  state.modelId = model;
  // Persist the selection to the current session before closing, so the next
  // turn actually uses it (the backend freezes identity per AgentRun).
  if (state.currentSessionId) {
    try {
      const roleModels = currentRoleModels();
      await request(`/api/sessions/${state.currentSessionId}/model`, {
        method: "POST", body: JSON.stringify({ provider, model, role_models: roleModels }) });
      await openSession(state.currentSessionId, { silent: true });
    } catch (err) { toast(errorText(err), "error"); }
  }
  closePopovers();
  updateComposerState();
  toast(`模型已设为 ${provider}/${model}（仅影响后续回合）`, "ok");
}
function currentRoleModels() {
  const roles = [["rolePlanner", "planner"], ["roleExplore", "explore"],
    ["roleImplement", "implement"], ["roleReview", "review"]];
  const result = {};
  for (const [id, role] of roles) {
    const value = $(id)?.value;
    if (value) {
      const [provider, model] = value.split("::");
      result[role] = { provider, model };
    }
  }
  return result;
}
async function applyModelToSession() {
  if (!state.currentSessionId) { toast("先打开或新建会话。", "error"); return; }
  const provider = $("providerSelect").value || null;
  const model = $("modelSelect")?.value || state.modelId || null;
  try {
    await request(`/api/sessions/${state.currentSessionId}/model`, {
      method: "POST", body: JSON.stringify({ provider, model, role_models: currentRoleModels() }) });
    await openSession(state.currentSessionId, { silent: true });
    $("modelStatus").textContent = "已应用到会话（仅影响后续回合）。";
    toast("模型设置已应用", "ok");
  } catch (err) {
    $("modelStatus").textContent = `应用失败：${errorText(err)}`;
  }
}
async function testModelConnection() {
  const provider = $("providerSelect").value;
  if (!provider) { $("modelStatus").textContent = "先选择 Provider。"; return; }
  $("modelStatus").textContent = "测试连接中…";
  try {
    const data = await request("/api/models/test", { method: "POST",
      body: JSON.stringify({ provider, model: $("modelSelect")?.value || null }) });
    $("modelStatus").textContent = data.ok ? `连接正常${data.model ? "，" + data.model.model_id : ""}。`
      : `连接失败：${data.kind}`;
  } catch (err) { $("modelStatus").textContent = `测试失败：${errorText(err)}`; }
}

/* ---------- references / plugins / health ---------- */
function renderReferences() {
  const select = $("refSession");
  const keep = select.value;
  select.replaceChildren(new Option("不引用", ""));
  for (const session of state.sessions) {
    if (session.session_id === state.currentSessionId) continue;
    select.append(new Option(session.title || session.session_id.slice(0, 8), session.session_id));
  }
  select.value = keep;
  $("refStatus").textContent = state.references.length
    ? `已授权引用：${state.references.map(id => id.slice(0, 8)).join(", ")}`
    : "尚未授权引用任何其他会话。";
}
async function grantReference() {
  const source = $("refSession").value;
  if (!state.currentSessionId || !source) { toast("请选择要引用的会话。", "error"); return; }
  try {
    await request(`/api/sessions/${state.currentSessionId}/references`, {
      method: "POST", body: JSON.stringify({ source_session: source, approved: true }) });
    state.references.push(source);
    renderReferences();
    toast("引用已授权", "ok");
  } catch (err) { toast(errorText(err), "error"); }
}
async function revokeReference() {
  const source = $("refSession").value;
  if (!state.currentSessionId || !source) return;
  try {
    await request(`/api/sessions/${state.currentSessionId}/references/${source}`, { method: "DELETE" });
    state.references = state.references.filter(id => id !== source);
    renderReferences();
    toast("引用已撤销");
  } catch (err) { toast(errorText(err), "error"); }
}
/* ---------- provider credentials ---------- */
const credState = { profiles: [], activeId: null, providers: [], editingId: null };

async function loadCredentials() {
  try {
    const data = await request("/api/credentials");
    credState.profiles = data.profiles || [];
    credState.activeId = data.active_id || null;
    credState.providers = data.providers || [];
    renderCredentialProviderOptions();
    renderCredentials();
  } catch (err) {
    $("credentialList").replaceChildren(el("div", "panel-empty small", errorText(err)));
  }
}
function renderCredentialProviderOptions() {
  const select = $("credProvider");
  if (!select) return;
  const keep = select.value;
  select.replaceChildren();
  for (const provider of credState.providers) {
    select.append(new Option(`${provider.label}`, provider.provider));
  }
  if (keep) select.value = keep;
}
function renderCredentials() {
  const box = $("credentialList");
  box.replaceChildren();
  if (!credState.profiles.length) {
    box.append(el("div", "panel-empty small",
      "尚未保存凭据。当前使用 .env 或环境变量中的配置。"));
    return;
  }
  for (const profile of credState.profiles) {
    const card = el("div", "credential-item" + (profile.active ? " active" : ""));
    const top = el("div", "credential-top");
    top.append(el("span", "credential-name", profile.label || profile.provider));
    if (profile.active) top.append(el("span", "credential-badge active", "使用中"));
    if (!profile.has_key) top.append(el("span", "credential-badge missing", "无密钥"));
    card.append(top);
    const meta = [
      profile.provider,
      profile.model || "默认模型",
      profile.key_hint || "",
      profile.base_url || "",
    ].filter(Boolean).join(" · ");
    card.append(el("div", "credential-meta", meta));
    const actions = el("div", "credential-actions");
    if (!profile.active) {
      const use = el("button", "secondary-button compact", "使用");
      use.type = "button";
      use.addEventListener("click", () => activateCredential(profile.id));
      actions.append(use);
    }
    const test = el("button", "text-button compact", "测试");
    test.type = "button";
    test.addEventListener("click", () => testCredential(profile.id));
    const edit = el("button", "text-button compact", "编辑");
    edit.type = "button";
    edit.addEventListener("click", () => beginCredentialEdit(profile));
    const remove = el("button", "text-button compact", "删除");
    remove.type = "button";
    remove.addEventListener("click", () => deleteCredential(profile));
    actions.append(test, edit, remove);
    card.append(actions);
    box.append(card);
  }
}
function beginCredentialEdit(profile) {
  credState.editingId = profile.id;
  $("credentialFormTitle").textContent = "编辑凭据";
  show($("credentialCancelEdit"), true);
  $("credLabel").value = profile.label || "";
  $("credProvider").value = profile.provider;
  $("credModel").value = profile.model || "";
  $("credBaseUrl").value = profile.base_url || "";
  // Never repopulate a secret into the DOM: leave blank to keep the stored key.
  $("credKey").value = "";
  $("credKey").placeholder = "留空保持现有密钥";
  $("credStatus").textContent = "留空 API Key 表示沿用已保存的密钥。";
  $("credLabel").focus();
}
function resetCredentialForm() {
  credState.editingId = null;
  $("credentialFormTitle").textContent = "添加凭据";
  show($("credentialCancelEdit"), false);
  $("credLabel").value = "";
  $("credModel").value = "";
  $("credKey").value = "";
  $("credBaseUrl").value = "";
  $("credKey").placeholder = "API Key";
  $("credStatus").textContent = "";
}
async function saveCredential() {
  const editing = credState.editingId;
  const payload = {
    label: $("credLabel").value.trim(),
    provider: $("credProvider").value,
    model: $("credModel").value.trim(),
    base_url: $("credBaseUrl").value.trim(),
  };
  const key = $("credKey").value.trim();
  if (!editing && !key) {
    $("credStatus").textContent = "API Key 不能为空。";
    return;
  }
  if (key) payload.key = key;
  $("credSaveBtn").disabled = true;
  try {
    if (editing) {
      await request(`/api/credentials/${editing}`, {
        method: "PATCH", body: JSON.stringify(payload) });
    } else {
      await request("/api/credentials", { method: "POST", body: JSON.stringify(payload) });
    }
    resetCredentialForm();
    await loadCredentials();
    await loadProviders();
    await loadHealth();
    $("credStatus").textContent = "已保存。点击「使用」才会切换到该凭据。";
  } catch (err) {
    $("credStatus").textContent = `保存失败：${errorText(err)}`;
  } finally {
    $("credSaveBtn").disabled = false;
  }
}
async function activateCredential(profileId) {
  try {
    await request(`/api/credentials/${profileId}/activate`, { method: "POST" });
    await loadCredentials();
    await loadProviders();
    await loadHealth();
    $("credStatus").textContent = "已切换。新配置在后续回合生效；运行中的 AgentRun 保持原身份。";
    toast("凭据已切换", "ok");
  } catch (err) {
    $("credStatus").textContent = `切换失败：${errorText(err)}`;
  }
}
async function testCredential(profileId) {
  $("credStatus").textContent = "测试连接中…";
  try {
    const result = await request(`/api/credentials/${profileId}/test`, { method: "POST" });
    $("credStatus").textContent = result.ok
      ? `连接正常（${result.provider}）`
      : `连接失败：${result.kind}`;
  } catch (err) {
    $("credStatus").textContent = `测试失败：${errorText(err)}`;
  }
}
async function deleteCredential(profile) {
  if (!confirm(`删除凭据「${profile.label || profile.provider}」？`)) return;
  try {
    await request(`/api/credentials/${profile.id}`, { method: "DELETE" });
    if (credState.editingId === profile.id) resetCredentialForm();
    await loadCredentials();
  } catch (err) {
    $("credStatus").textContent = `删除失败：${errorText(err)}`;
  }
}

async function loadPlugins() {
  try {
    const data = await request("/api/plugins");
    const box = $("pluginList");
    box.replaceChildren();
    $("pluginCount").textContent = data.installed.length;
    if (!data.installed.length) box.append(el("div", "panel-empty small", "尚未安装插件。"));
    for (const plugin of data.installed) {
      const card = el("div", "plugin-item");
      card.append(el("div", "plugin-name", `${plugin.name} @${plugin.version}`));
      card.append(el("div", "plugin-meta", `${plugin.plugin_id} · ${plugin.state}`));
      const actions = el("div", "plugin-actions");
      const toggle = el("button", "text-button compact", plugin.state === "enabled" ? "禁用" : "启用");
      toggle.type = "button";
      toggle.addEventListener("click", async () => {
        try {
          if (plugin.state === "enabled") await request(`/api/plugins/${plugin.plugin_id}/disable`, { method: "POST" });
          else await request(`/api/plugins/${plugin.plugin_id}/enable`, { method: "POST",
            body: JSON.stringify({ approved_permissions: plugin.permissions || [] }) });
          await loadPlugins();
        } catch (err) { toast(errorText(err), "error"); }
      });
      const remove = el("button", "text-button compact", "移除");
      remove.type = "button";
      remove.addEventListener("click", async () => {
        if (!confirm("移除该插件？")) return;
        try { await request(`/api/plugins/${plugin.plugin_id}`, { method: "DELETE" }); await loadPlugins(); }
        catch (err) { toast(errorText(err), "error"); }
      });
      actions.append(toggle, remove);
      card.append(actions);
      box.append(card);
    }
  } catch (err) { $("pluginList").replaceChildren(el("div", "panel-empty small", errorText(err))); }
}
async function installTrustedEcho() {
  try {
    const { manifest } = await request("/api/plugins/taskbuddy.echo/trusted-manifest");
    await request("/api/plugins/install", { method: "POST", body: JSON.stringify({ manifest }) });
    await loadPlugins();
    toast("可信 Echo 插件已安装", "ok");
  } catch (err) { toast(errorText(err), "error"); }
}
async function loadHealth() {
  try {
    const health = await request("/api/health");
    $("serviceDot").className = `status-dot ${health.model_configured ? "online" : "offline"}`;
    $("serviceText").textContent = health.model_configured
      ? `${health.model || "已配置"} · 本地服务在线` : "尚未配置模型";
  } catch (err) {
    $("serviceDot").className = "status-dot offline";
    $("serviceText").textContent = "本地服务不可用";
  }
  const health = await request("/api/health").catch(() => ({ model_configured: false }));
  try {
    const status = await request("/api/coding/execution-status");
    const text = status.real_code_execution === "TRUSTED-SYNTHETIC-ACCEPTED"
      ? "可信合成项目可真实执行" : "BLOCKED（仅受信任项目）";
    $("settingsExecution").textContent = text;
    $("advancedExecution").textContent = text;
  } catch {
    $("settingsExecution").textContent = "不可用";
    $("advancedExecution").textContent = "不可用";
  }
}

/* ---------- popovers ---------- */
function closePopovers() {
  show($("modelMenu"), false);
  show($("workspaceMenu"), false);
  $("modelPill").setAttribute("aria-expanded", "false");
  state.workspaceMenuOpen = false;
  $$(".popover").forEach(node => {
    if (node.id !== "modelMenu" && node.id !== "workspaceMenu") node.remove();
  });
}

/* ---------- events ---------- */
function bindEvents() {
  $("newSessionBtn").addEventListener("click", () => newSession());
  $("collapseSidebarBtn").addEventListener("click", () => toggleSidebar());
  $("openSidebarBtn").addEventListener("click", () => toggleSidebar(false));
  $("toggleContextBtn").addEventListener("click", () => toggleContext());
  $("closeContextBtn").addEventListener("click", () => toggleContext(false));
  $("searchSessionsBtn").addEventListener("click", () => {
    show($("sessionSearchWrap"), true);
    $("sessionSearch").focus();
  });
  $("closeSearchBtn").addEventListener("click", () => {
    show($("sessionSearchWrap"), false);
    $("sessionSearch").value = "";
    renderWorkspaces();
  });
  $("sessionSearch").addEventListener("input", renderWorkspaces);
  $("renameSessionBtn").addEventListener("click", renameCurrentSession);
  $("renameCancelBtn").addEventListener("click", () => show($("renameDialog"), false));
  $("renameSaveBtn").addEventListener("click", saveRename);
  $("renameInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter") saveRename();
    if (event.key === "Escape") show($("renameDialog"), false);
  });
  $("composerForm").addEventListener("submit", (event) => { event.preventDefault(); sendMessage(); });
  $("composerInput").addEventListener("input", autoGrowComposer);
  $("composerInput").addEventListener("keydown", (event) => {
    // IME composition (Chinese/Japanese) must never submit on the Enter that
    // confirms a candidate. keyCode 229 covers older Chromium/Edge behavior.
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      sendMessage();
    }
  });
  $("composerInput").addEventListener("compositionstart", () => { state.composing = true; });
  $("composerInput").addEventListener("compositionend", () => { state.composing = false; });
  $("planModeToggle").addEventListener("click", () => setPlanMode(state.planMode === "plan" ? "build" : "plan"));
  $("composerModeBtn").addEventListener("click", () => setPlanMode(state.planMode === "plan" ? "build" : "plan"));
  $("advancedToggle").addEventListener("click", () => {
    const open = $("advancedDrawer").classList.contains("hidden");
    if (open) openSideDrawer("advancedDrawer");
    else closeSideDrawers();
  });
  $("closeAdvancedBtn").addEventListener("click", closeSideDrawers);
  $("advancedBackdrop").addEventListener("click", closeSideDrawers);
  $("closeSettingsBtn").addEventListener("click", closeSideDrawers);
  $("closePluginsBtn").addEventListener("click", closeSideDrawers);
  $("modelPill").addEventListener("click", openModelMenu);
  $("workspaceChip").addEventListener("click", openWorkspaceMenu);
  $("openWorkspaceBtn").addEventListener("click", openWorkspaceMenu);
  $("workspaceCancelBtn").addEventListener("click", closePopovers);
  $("workspaceOpenBtn").addEventListener("click", () => applyWorkspace($("workspacePathInput").value));
  $("workspacePathInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); applyWorkspace($("workspacePathInput").value); }
  });
  $("applyWorkspaceBtn").addEventListener("click", () => applyWorkspace($("codingRoot").value));
  $("modelSettingsLink").addEventListener("click", () => {
    closePopovers();
    openSideDrawer("advancedDrawer");
    $("providerSelect").focus();
  });
  $("attachBtn").addEventListener("click", openAttachDialog);
  $("closeAttachBtn").addEventListener("click", () => show($("attachDialog"), false));
  $("stopBtn").addEventListener("click", async () => {
    if (!state.taskId) return;
    try {
      await request(`/api/tasks/${state.taskId}/cancel`, { method: "POST" });
      setNotice("已请求停止；Agent 将在当前步骤结束后终止。", "warn");
    } catch (err) { toast(errorText(err), "error"); }
  });
  $("approveDiffBtn").addEventListener("click", () => approveDiff(true));
  $("rejectDiffBtn").addEventListener("click", () => approveDiff(false));
  $("autoPlanBtn").addEventListener("click", () => createPlan({ auto: true }));
  $("approvePlanBtn").addEventListener("click", () => planAction("approve"));
  $("runPlanBtn").addEventListener("click", () => planAction("run", { parallel: true }));
  $("integratePlanBtn").addEventListener("click", integratePlan);
  $("pausePlanBtn").addEventListener("click", () => planAction("pause"));
  $("resumePlanBtn").addEventListener("click", () => planAction("resume"));
  $("cancelPlanBtn").addEventListener("click", () => planAction("cancel"));
  $("fileRefreshBtn").addEventListener("click", refreshFileTree);
  $("fileUpBtn").addEventListener("click", () => {
    if (!state.activeFile?.dir) return;
    const parts = state.activeFile.dir.split("/"); parts.pop();
    state.activeFile.dir = parts.join("/"); refreshFileTree();
  });
  $("closeFilePreviewBtn").addEventListener("click", () => show($("filePreview"), false));
  $$(".context-tab").forEach(tab => tab.addEventListener("click", () => selectContextTab(tab.dataset.tab)));
  $("pluginsBtn").addEventListener("click", () => { selectContextTab("plugins"); loadPlugins(); });
  $("settingsBtn").addEventListener("click", () => selectContextTab("settings"));
  $("credSaveBtn").addEventListener("click", saveCredential);
  $("credentialCancelEdit").addEventListener("click", resetCredentialForm);
  $("credKey").addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); saveCredential(); }
  });
  $$("#themeSelect button").forEach(button => button.addEventListener("click", () => applyTheme(button.dataset.themeValue)));
  $$("#logFilters .filter-chip").forEach(button => button.addEventListener("click", () => filterLogs(button.dataset.filter)));
  $$(".starter-card").forEach(button => button.addEventListener("click", () => {
    $("composerInput").value = button.dataset.goal;
    autoGrowComposer(); $("composerInput").focus();
  }));
  $("providerSelect").addEventListener("change", () => {
    const provider = $("providerSelect").value;
    if (provider) loadProvider(provider);
    else { state.provider = ""; state.modelCatalog = []; renderModelOptions(); renderModelMenu(); }
  });
  $("refreshModelsBtn").addEventListener("click", () => state.provider ? loadProvider(state.provider, { refresh: true }) : toast("先选择 Provider。"));
  $("testModelBtn").addEventListener("click", testModelConnection);
  $("applyModelBtn").addEventListener("click", applyModelToSession);
  $("grantRefBtn").addEventListener("click", grantReference);
  $("revokeRefBtn").addEventListener("click", revokeReference);
  $("installTrustedBtn").addEventListener("click", installTrustedEcho);
  $("settingsBtn").addEventListener("dblclick", () => {});
  document.addEventListener("click", (event) => {
    if (event.target.closest(".popover") || event.target.closest("#modelPill")
      || event.target.closest("#workspaceChip") || event.target.closest("#openWorkspaceBtn")) return;
    closePopovers();
  });
  document.addEventListener("keydown", (event) => {
    if (event.ctrlKey && event.key.toLowerCase() === "b") { event.preventDefault(); toggleSidebar(); }
    if (event.ctrlKey && event.key.toLowerCase() === "n") { event.preventDefault(); newSession(); }
    if (event.ctrlKey && event.shiftKey && event.key.toLowerCase() === "p") { event.preventDefault(); selectContextTab("plan"); }
    if (event.key === "Escape") {
      closePopovers();
      closeSideDrawers();
      show($("renameDialog"), false);
      show($("attachDialog"), false);
    }
  });
  window.addEventListener("resize", () => {
    if (innerWidth > 820) $("appShell").classList.remove("sidebar-open");
  });
  // Failed requests are visible to the UI (console + network), matching the
  // existing E2E harness contract.
  const originalFetch = window.fetch.bind(window);
  window.__tbErrors = state.pageErrors;
  window.addEventListener("error", event => state.pageErrors.push(String(event.message)));
  window.addEventListener("unhandledrejection", event => state.pageErrors.push(String(event.reason)));
  window.fetch = async (...args) => {
    try {
      const response = await originalFetch(...args);
      if (!response.ok) state.pageErrors.push(`HTTP ${response.status} ${args[0]}`);
      return response;
    } catch (err) {
      state.pageErrors.push(`NETWORK ${args[0]}`);
      throw err;
    }
  };
  // Injected only by the desktop launcher; never persisted by the page.
  if (window.__taskbuddyInstanceToken) {
    document.documentElement.dataset.desktop = "1";
  }
}
async function openAttachDialog() {
  const root = currentWorkspaceValue();
  if (!root) { toast("先打开 Workspace。", "error"); return; }
  show($("attachDialog"), true);
  const box = $("attachTree");
  box.replaceChildren(el("div", "panel-empty small", "读取文件…"));
  try {
    const data = await request(`/api/workspace/tree?directory=${encodeURIComponent(root)}`);
    box.replaceChildren();
    for (const entry of data.entries.filter(e => e.type === "file")) {
      const row = el("button", "file-row"); row.type = "button";
      row.append(el("span", "file-icon", "·"), el("span", "file-name", entry.path));
      row.addEventListener("click", () => {
        const input = $("composerInput");
        input.value = `${input.value}${input.value && !input.value.endsWith(" ") ? " " : ""}@${entry.path} `;
        autoGrowComposer(); input.focus();
        show($("attachDialog"), false);
      });
      box.append(row);
    }
    if (!data.entries.length) box.append(el("div", "panel-empty small", "该目录没有可读取的顶层文件。"));
  } catch (err) { box.replaceChildren(el("div", "panel-empty small", errorText(err))); }
}

/* ---------- boot ---------- */
async function initialize() {
  applyTheme(state.theme);
  bindEvents();
  autoGrowComposer();
  await Promise.allSettled([loadHealth(), loadProviders(), loadSessions(), loadPlugins()]);
  const params = new URLSearchParams(location.search);
  const sessionId = params.get("session_id");
  const taskId = params.get("task_id");
  const planId = params.get("plan_id");
  if (sessionId) {
    await openSession(sessionId);
  } else {
    // Bootstrapping must never wipe a session the user opened while the slow
    // initial health/provider/session requests were still in flight.
    if (state.currentSessionId || state.sessionDetail) {
      if (innerWidth <= 820) toggleSidebar(true);
      return;
    }
    resetSessionView();
    if (taskId) {
      state.taskId = taskId;
      await refreshTask();
      schedulePolling();
    }
    if (planId) await loadPlan(planId, { silent: true });
  }
  if (innerWidth <= 820) toggleSidebar(true);
}

initialize();
window.state = state;
window.currentSessionId = () => state.currentSessionId;
window.currentPlanId = () => state.planId;
window.setNotice = setNotice;
