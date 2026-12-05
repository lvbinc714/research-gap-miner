/* ============================================================
   研究缺口挖掘助手 MVP v0.1 — 前端逻辑
   数据源：/api/*（演示批次来自 POST /api/demo）
   localStorage 仅保存批次 id、步骤、模式与操作记录；不上传。
   ============================================================ */

const FIELD_LABELS = {
  rq: "研究问题",
  method: "方法",
  sample: "样本/数据",
  conclusion: "主要结论",
  limitation: "局限"
};
const FIELD_KEYS = ["rq", "method", "sample", "conclusion", "limitation"];
const GAP_TYPES = [
  { key: "conflict", label: "结论冲突", desc: "不同文献对同一问题结论不一致（至少 2 篇、2 条 verified 证据）" },
  { key: "method", label: "方法局限", desc: "识别、测量或样本选择存在局限" },
  { key: "sample", label: "样本/情境空白", desc: "特定人群、地区、行业、时期或制度未覆盖" },
  { key: "mechanism", label: "机制/变量未检验", desc: "中介、调节或边界条件尚未检验" }
];
const STATUS_LABELS = {
  pending: ["blue", "待处理"],
  accepted: ["green", "已采纳"],
  rejected: ["gray", "已剔除"],
  needs_review: ["orange", "需复核"],
  stale: ["gray", "已过期"]
};
const BATCH_STATUS_LABELS = {
  uploaded: ["blue", "待分析"],
  parsing: ["blue", "解析中"],
  extracting: ["blue", "抽取证据"],
  ready: ["green", "分析就绪"],
  failed: ["red", "未完成"]
};
const ERROR_MESSAGES = {
  TOO_FEW_FILES: "文件数量不足：主线要求 31–60 篇 PDF。",
  TOO_MANY_FILES: "文件数量超过 60 篇：请移除多余文件。",
  INVALID_FILE: "文件无法接受：请确认均为有效 PDF，且单文件 ≤50MB、单批 ≤500MB。",
  NO_LLM_KEY: "未配置 LLM：真实分析不可用。请设置 LLM_API_KEY / LLM_API_BASE / LLM_MODEL，或使用演示模式。",
  DEMO_ONLY: "演示批次为内置样例，不支持该操作。",
  ANALYSIS_RUNNING: "分析正在进行，请等待完成或先取消。",
  BAD_STATE: "当前状态不允许该操作。",
  EXPORT_EMPTY: "没有已采纳缺口，无法导出。",
  UPLOAD_INTERRUPTED: "上传中断：未收到完整文件。已选文件清单仍保留在本页，请检查网络后重试，不会静默丢失。",
  COST_LIMIT: "本批累计费用已达到/超过 LLM_BUDGET_CNY，后续模型调用已停止。",
  UNAUTHORIZED: "需要访问口令：请在 URL 后加 ?token=... 后重试。",
  NETWORK: "无法连接服务器，请确认服务已启动。"
};
const SNAPSHOT_KEY = "gapMinerMVP_v01";
const TOKEN_KEY = "gapMinerMVP_token_v01";

class AppError extends Error {
  constructor(code, message, details) {
    super(message || code);
    this.code = code || "ERROR";
    this.details = details || null;
  }
}

const state = {
  config: null,
  configError: "",
  token: "",
  batchId: null,
  batch: null,
  demo: false,
  papers: [],
  evidence: [],
  themes: [],
  gaps: [],
  gapMeta: { type_candidates: {}, type_counts: {}, status_counts: {} },
  topics: [],
  topicMeta: { accepted_gaps: 0, accepted_topics: 0, below_target: false },
  step: 1,
  maxStep: 1,
  mode: "quick",
  pendingFiles: [],
  uploading: false,
  uploadInterrupted: false,
  polling: null,
  toastTimer: null,
  modalResolve: null,
  confirmed: false,
  exported: false,
  exportMarkdown: "",
  exportFilename: "",
  exportError: "",
  exportLoading: false,
  pendingLocation: "",
  confirmWarnings: [],
  log: [],
  pendingSnapshot: null,
  storageAvailable: true,
  lastAction: null
};

/* ------------------------------------------------------------ utilities */

function escapeHtml(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}
function truncate(text, n) {
  const s = String(text || "");
  return s.length > n ? s.slice(0, n) + "…" : s;
}
function statusBadge(status) {
  const item = STATUS_LABELS[status] || ["gray", status || "未知"];
  return `<span class="badge ${item[0]}">${escapeHtml(item[1])}</span>`;
}
function batchStatusBadge(status) {
  const item = BATCH_STATUS_LABELS[status] || ["gray", status || "未知"];
  return `<span class="badge ${item[0]}">${escapeHtml(item[1])}</span>`;
}
function verificationBadge(status) {
  if (status === "verified") return `<span class="badge green">verified</span>`;
  if (status === "user_edited") return `<span class="badge orange">user_edited</span>`;
  if (status === "unverified") return `<span class="badge amber">unverified</span>`;
  return `<span class="badge gray">无证据</span>`;
}
function toast(message, type, duration) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = message;
  el.className = "toast " + (type || "");
  el.classList.remove("hidden");
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => el.classList.add("hidden"), duration || (type === "error" ? 5200 : 3000));
}
function openModal(title, bodyHtml) {
  document.getElementById("modalTitle").textContent = title;
  document.getElementById("modalBody").innerHTML = bodyHtml;
  document.getElementById("modal").classList.remove("hidden");
}
function closeModal() {
  if (state.modalResolve) {
    const resolve = state.modalResolve;
    state.modalResolve = null;
    resolve(false);
  }
  const modal = document.getElementById("modal");
  if (modal) modal.classList.add("hidden");
  const body = document.getElementById("modalBody");
  if (body) body.innerHTML = "";
}
function askConfirm(title, messageHtml, confirmLabel, danger) {
  return new Promise(resolve => {
    openModal(title, `
      <div>${messageHtml}</div>
      <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
        <button class="btn ${danger ? "danger" : "primary"}" id="confirmDialogOk">${escapeHtml(confirmLabel || "确认")}</button>
        <button class="btn ghost" id="confirmDialogCancel">取消</button>
      </div>`);
    state.modalResolve = resolve;
    const done = value => {
      if (!state.modalResolve) return;
      state.modalResolve = null;
      closeModal();
      resolve(value);
    };
    document.getElementById("confirmDialogOk").addEventListener("click", () => done(true));
    document.getElementById("confirmDialogCancel").addEventListener("click", () => done(false));
  });
}
function errorMessage(err) {
  const code = err && err.code;
  let message = (code && ERROR_MESSAGES[code]) || (err && err.message) || "操作失败";
  if (["BAD_STATE", "COST_LIMIT", "UPLOAD_INTERRUPTED"].includes(code) && err && err.message) {
    message = err.message;
  }
  if (err && Array.isArray(err.details) && err.details.length) {
    message += "\n" + err.details.map(item => "· " + (item.filename || "") + "：" + (item.reason || "")).join("\n");
  }
  return message;
}
function showError(err) {
  console.error(err);
  if (err && err.code === "UNAUTHORIZED") {
    const notice = document.getElementById("configNotice");
    if (notice) {
      notice.innerHTML = escapeHtml(ERROR_MESSAGES.UNAUTHORIZED);
      notice.classList.remove("hidden");
    }
  }
  toast(errorMessage(err), "error");
}
function authHeaders(extra) {
  const headers = Object.assign({}, extra || {});
  if (state.token) headers["X-App-Token"] = state.token;
  return headers;
}
async function api(path, options) {
  const opts = options || {};
  const headers = authHeaders(opts.headers);
  let body = opts.body;
  if (opts.json !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(opts.json);
  }
  let response;
  try {
    response = await fetch(path, { method: opts.method || "GET", headers, body });
  } catch (err) {
    throw new AppError("NETWORK", ERROR_MESSAGES.NETWORK);
  }
  if (!response.ok) {
    let payload = null;
    try { payload = await response.json(); } catch (err) {}
    const error = (payload && payload.error) || {};
    throw new AppError(error.code || ("HTTP_" + response.status), error.message || ("请求失败（HTTP " + response.status + "）"), error.details);
  }
  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) return response.json();
  return response.text();
}
function formatBytes(size) {
  if (!size) return "—";
  return (size / 1024 / 1024).toFixed(1) + " MB";
}
function formatTime(iso) {
  if (!iso) return "";
  try { return new Date(iso).toLocaleString("zh-CN", { hour12: false }); } catch (err) { return iso; }
}
function coverageOf(batch) {
  return {
    uploaded: batch ? batch.uploaded || 0 : 0,
    valid: batch ? batch.valid || 0 : 0,
    unique: batch ? batch.unique_count || 0 : 0,
    analyzed: batch ? batch.analyzed || 0 : 0,
    failed: batch ? batch.failed || 0 : 0,
    duplicate: batch ? batch.duplicate || 0 : 0
  };
}
function isBusy() {
  return !!(state.batch && ["parsing", "extracting"].includes(state.batch.status));
}
function isConfigured() {
  return !!(state.config && state.config.llm_configured);
}
function acceptedGaps() {
  return state.gaps.filter(gap => gap.status === "accepted");
}
function acceptedTopics() {
  return state.topics.filter(topic => topic.status === "accepted");
}
function nonStaleTopics() {
  return state.topics.filter(topic => topic.status !== "stale");
}
function paperById(id) {
  return state.papers.find(paper => paper.id === id);
}
function evidenceById(id) {
  return state.evidence.find(ev => ev.id === id);
}
function gapById(id) {
  return state.gaps.find(gap => gap.id === id);
}
function topicById(id) {
  return state.topics.find(topic => topic.id === id);
}

/* ------------------------------------------------------ auto record */

function snapshotPayload() {
  return {
    version: "v0.1",
    savedAt: new Date().toISOString(),
    batchId: state.batchId,
    demo: state.demo,
    step: state.step,
    maxStep: state.maxStep,
    mode: state.mode,
    log: state.log.slice(0, 60)
  };
}
function saveSnapshot() {
  try {
    localStorage.setItem(SNAPSHOT_KEY, JSON.stringify(snapshotPayload()));
    state.storageAvailable = true;
  } catch (err) {
    state.storageAvailable = false;
  }
}
function readSnapshot() {
  try {
    const raw = localStorage.getItem(SNAPSHOT_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && (parsed.batchId || (Array.isArray(parsed.log) && parsed.log.length)) ? parsed : null;
  } catch (err) {
    return null;
  }
}
function logAction(action, detail) {
  if (state.pendingSnapshot) {
    const oldLog = Array.isArray(state.pendingSnapshot.log) ? state.pendingSnapshot.log : [];
    if (!state.log.length && oldLog.length) state.log = oldLog.slice();
    state.pendingSnapshot = null;
    const banner = document.getElementById("resumeBanner");
    if (banner) banner.classList.add("hidden");
  }
  const now = new Date();
  const entry = {
    ts: now.toISOString(),
    time: now.toLocaleString("zh-CN", { hour12: false }),
    action: action,
    detail: detail || "",
    step: state.step
  };
  state.log.unshift(entry);
  if (state.log.length > 60) state.log = state.log.slice(0, 60);
  state.lastAction = entry;
  saveSnapshot();
}
function maybeShowResumeBanner() {
  const saved = readSnapshot();
  if (!saved) return;
  state.pendingSnapshot = saved;
  const banner = document.getElementById("resumeBanner");
  if (!banner) return;
  const last = saved.log && saved.log[0];
  banner.innerHTML = `
    <div><b>上次操作：</b>${last ? escapeHtml(last.action) + (last.detail ? " · " + escapeHtml(last.detail) : "") + " · " + escapeHtml(last.time) : (saved.batchId ? "有未完成的批次" : "有操作记录")}</div>
    <div class="resume-actions">
      <button class="btn small primary" onclick="restoreSnapshot()">恢复上次进度</button>
      <button class="btn small ghost" onclick="openHistory()">查看记录</button>
      <button class="btn small ghost" onclick="confirmStartFresh()">重新开始</button>
    </div>`;
  banner.classList.remove("hidden");
}
async function restoreSnapshot() {
  const saved = state.pendingSnapshot || readSnapshot();
  if (!saved) { toast("没有可恢复的记录", "warning"); return; }
  state.mode = saved.mode === "fine" ? "fine" : "quick";
  state.log = Array.isArray(saved.log) ? saved.log.slice() : [];
  state.pendingSnapshot = null;
  const banner = document.getElementById("resumeBanner");
  if (banner) banner.classList.add("hidden");
  if (saved.batchId) {
    try {
      await loadBatch(saved.batchId, { step: saved.step, maxStep: saved.maxStep });
      if (isBusy()) startPolling();
      logAction("恢复上次进度", `步骤 ${state.step} · ${state.papers.length} 个文件`);
      toast("已恢复上次进度", "success");
      return;
    } catch (err) {
      console.error(err);
      toast("上次批次不存在或已过期，已清除批次记录；操作记录保留。", "warning");
      state.batchId = null;
      state.batch = null;
      state.demo = false;
      state.papers = [];
      state.evidence = [];
      state.themes = [];
      state.gaps = [];
      state.topics = [];
    }
  }
  state.step = 1;
  state.maxStep = 1;
  saveSnapshot();
  renderAll();
  logAction("恢复操作记录", "没有可恢复的批次");
  toast("已恢复上次操作记录；请重新选择文件或载入演示批次", "success");
}
async function confirmStartFresh() {
  const savedBatch = (state.pendingSnapshot && state.pendingSnapshot.batchId) || null;
  const ok = await askConfirm(
    "重新开始",
    "将清空本地进度与操作记录" + (savedBatch ? "；服务器上的上次批次也会删除（已下载的导出文件不受影响）" : "") + "。是否继续？",
    "确认重新开始", true
  );
  if (!ok) return;
  if (savedBatch) {
    try { await api("/api/batches/" + encodeURIComponent(savedBatch), { method: "DELETE" }); }
    catch (err) { console.warn("删除上次批次失败（可能仍在分析）", err); }
  }
  resetLocalState();
  try { localStorage.removeItem(SNAPSHOT_KEY); } catch (err) {}
  renderAll();
  toast("已重新开始", "success");
}

/* ------------------------------------------------------------- init */

function initToken() {
  const params = new URLSearchParams(window.location.search);
  const urlToken = params.get("token");
  if (urlToken) {
    state.token = urlToken;
    try { localStorage.setItem(TOKEN_KEY, urlToken); } catch (err) {}
  } else {
    try { state.token = localStorage.getItem(TOKEN_KEY) || ""; } catch (err) { state.token = ""; }
  }
}

async function init() {
  initToken();
  renderAll();
  try {
    state.config = await api("/api/config");
    state.configError = "";
  } catch (err) {
    state.config = null;
    state.configError = errorMessage(err);
  }
  renderAll();
  maybeShowResumeBanner();
  document.addEventListener("keydown", event => { if (event.key === "Escape") closeModal(); });
  window.addEventListener("beforeunload", event => {
    if (!state.batchId || state.exported) return;
    const work = acceptedGaps().length > 0 || acceptedTopics().length > 0;
    if (isBusy() || work) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
}

/* ----------------------------------------------------------- loading */

async function loadBatch(batchId, options) {
  const opts = options || {};
  const [status, papersRes, evidenceRes, gapsRes, topicsRes] = await Promise.all([
    api("/api/batches/" + encodeURIComponent(batchId) + "/status"),
    api("/api/batches/" + encodeURIComponent(batchId) + "/papers"),
    api("/api/batches/" + encodeURIComponent(batchId) + "/evidence"),
    api("/api/batches/" + encodeURIComponent(batchId) + "/gaps"),
    api("/api/batches/" + encodeURIComponent(batchId) + "/topics")
  ]);
  state.batchId = batchId;
  state.batch = status;
  state.demo = !!status.demo;
  state.papers = papersRes.papers || [];
  state.evidence = evidenceRes.evidence || [];
  state.themes = evidenceRes.themes || [];
  state.gaps = gapsRes.gaps || [];
  state.gapMeta = gapsRes;
  state.topics = topicsRes.topics || [];
  state.topicMeta = topicsRes;
  state.confirmed = !!status.confirmed;
  if (opts.resetExport !== false) {
    state.exportMarkdown = "";
    state.exportError = "";
    state.exportFilename = "";
  }
  let derived = 1;
  if (status.status === "ready") derived = 3;
  else if ((status.analyzed || 0) > 0) derived = 2;
  if (nonStaleTopics().length) derived = Math.max(derived, 4);
  if (state.confirmed) derived = 5;
  state.maxStep = Math.max(derived, Number(opts.maxStep) || 1);
  state.maxStep = Math.min(state.maxStep, 5);
  if (typeof opts.step === "number") {
    state.step = Math.max(1, Math.min(opts.step, state.maxStep));
  } else {
    state.step = Math.max(1, Math.min(state.step, state.maxStep));
  }
  renderAll();
  if (state.step === 5 && state.confirmed) ensureExportPreview();
}

async function refreshData() {
  if (!state.batchId) return;
  try {
    await loadBatch(state.batchId, { step: state.step, maxStep: state.maxStep });
  } catch (err) {
    showError(err);
  }
}

/* ------------------------------------------------------------ header */

function renderHeader() {
  const modeBadge = document.getElementById("modeBadge");
  if (modeBadge) modeBadge.textContent = state.mode === "quick" ? "快速模式" : "精细模式";
  const engine = document.getElementById("engineBadge");
  if (engine) {
    engine.className = "mode-badge engine-badge";
    if (state.demo) {
      engine.textContent = "演示数据 · 不解析正文";
      engine.classList.add("demo");
    } else if (!state.config && state.configError) {
      engine.textContent = "服务器配置不可用";
      engine.classList.add("warn");
    } else if (!state.config) {
      engine.textContent = "检查环境…";
    } else if (state.config.llm_mode === "mock") {
      engine.textContent = "mock 测试模式";
    } else if (state.config.llm_mode === "off") {
      engine.textContent = "LLM 已关闭 · 仅演示";
      engine.classList.add("warn");
    } else if (state.config.llm_configured) {
      engine.textContent = "真实模型 · " + (state.config.model || "已配置");
    } else {
      engine.textContent = "未配置 LLM · 仅演示";
      engine.classList.add("warn");
    }
  }
  const progress = document.getElementById("progressBar");
  if (progress) progress.style.width = (state.step / 5 * 100) + "%";
}

function renderConfigNotice() {
  const el = document.getElementById("configNotice");
  if (!el) return;
  let message = "";
  if (state.configError) {
    message = state.configError;
  } else if (state.config && !state.demo) {
    if (state.config.llm_mode === "off") {
      message = "LLM_MODE=off：真实分析已禁用；可以加载演示批次体验完整主线，或修改环境变量后重启服务。";
    } else if (state.config.llm_mode === "real" && !state.config.llm_configured) {
      message = "未配置 LLM：真实分析被阻止。请设置 LLM_API_KEY / LLM_API_BASE / LLM_MODEL 后重启服务，或使用演示模式。使用真实模型时，仅当前任务所需文本块会发送给模型服务商。";
    }
  }
  if (message) {
    el.innerHTML = escapeHtml(message);
    el.className = "notice warning";
    el.classList.remove("hidden");
  } else {
    el.classList.add("hidden");
  }
}

/* ---------------------------------------------------------- stepper */

function renderStepper() {
  const labels = ["上传文献", "证据矩阵", "筛选缺口", "选题定稿", "导出报告"];
  const el = document.getElementById("stepper");
  if (!el) return;
  el.innerHTML = labels.map((label, index) => {
    const n = index + 1;
    const cls = n === state.step ? "active" : (n < state.step || n < state.maxStep ? "done" : "");
    const disabled = n > state.maxStep;
    return `<button class="${cls}" ${disabled ? "disabled" : ""} onclick="goStep(${n})" title="${disabled ? "请先完成当前步骤" : "进入第 " + n + " 步"}">
      <span class="num">${n}</span><span>${label}</span>
    </button>`;
  }).join("");
  document.querySelectorAll(".panel").forEach(panel => panel.classList.remove("active"));
  const names = ["upload", "evidence", "gaps", "topics", "export"];
  const active = document.getElementById("step-" + names[state.step - 1]);
  if (active) active.classList.add("active");
}

function goStep(n) {
  if (n > state.maxStep) {
    if (n === 3 && state.batchId && (state.batch.status === "ready" || state.batch.analyzed > 0)) {
      state.maxStep = 3;
    } else {
      toast(n === 4 ? "请先在缺口页采纳缺口并生成选题" : "请先完成当前步骤", "warning");
      return;
    }
  }
  if (n === 5 && !state.confirmed) {
    toast("请先确认定稿后再进入导出", "warning");
    return;
  }
  state.step = n;
  saveSnapshot();
  renderAll();
  if (n === 5) ensureExportPreview();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function setMode(mode) {
  state.mode = mode === "fine" ? "fine" : "quick";
  renderAll();
  saveSnapshot();
  logAction("切换模式", state.mode === "quick" ? "快速模式" : "精细模式");
  toast(state.mode === "quick" ? "已切换快速模式：可批量操作，导出前仍需确认" : "已切换精细模式：可逐条查看与编辑证据", "success");
}

function renderMode() {
  const quick = document.getElementById("modeQuick");
  const fine = document.getElementById("modeFine");
  if (quick) quick.classList.toggle("selected", state.mode === "quick");
  if (fine) fine.classList.toggle("selected", state.mode === "fine");
}

/* ------------------------------------------------------------ upload */

function validPendingCount() {
  return state.pendingFiles.filter(file => /\.pdf$/i.test(file.name)).length;
}

function handleFileSelect(event) {
  const fileList = Array.from(event.target.files || []);
  if (!fileList.length) return;
  const startFreshSelection = async () => {
    if (state.batchId) {
      const ok = await askConfirm("新建批次", "选择新文件将离开当前批次（服务器上的当前批次仍保留，可在「记录」中查看操作）。是否继续？", "继续选择");
      if (!ok) { event.target.value = ""; return; }
      state.batchId = null;
      state.batch = null;
      state.demo = false;
      state.papers = [];
      state.evidence = [];
      state.themes = [];
      state.gaps = [];
      state.topics = [];
      state.confirmed = false;
      state.maxStep = 1;
      state.step = 1;
      stopPolling();
    }
    const existing = new Set(state.pendingFiles.map(file => file.name + "|" + file.size));
    let skipped = 0;
    fileList.forEach(file => {
      const isPdf = /\.pdf$/i.test(file.name) || file.type === "application/pdf";
      if (!isPdf) { skipped += 1; return; }
      const key = file.name + "|" + file.size;
      if (existing.has(key)) return;
      existing.add(key);
      state.pendingFiles.push(file);
    });
    event.target.value = "";
    state.uploadInterrupted = false;
    renderAll();
    logAction("选择自备文件", `${state.pendingFiles.length} 个`);
    toast("已加入文件清单" + (skipped ? `；已忽略 ${skipped} 个非 PDF 文件` : "") + "。点击「上传并开始分析」继续。", skipped ? "warning" : "success");
  };
  startFreshSelection();
}

function clearPendingFiles() {
  if (state.batchId) {
    confirmReset();
    return;
  }
  if (!state.pendingFiles.length) {
    toast("文件清单已是空的", "warning");
    return;
  }
  state.pendingFiles = [];
  state.uploadInterrupted = false;
  renderAll();
  logAction("清空文件清单");
  toast("已清空文件清单", "success");
}

function removePendingFile(index) {
  state.pendingFiles.splice(index, 1);
  renderAll();
  logAction("移除待上传文件", "剩余 " + state.pendingFiles.length + " 个");
}

function renderUpload() {
  const stats = document.getElementById("uploadStats");
  const hint = document.getElementById("uploadHint");
  const parseBtn = document.getElementById("parseBtn");
  const nextBtn = document.getElementById("nextToEvidence");
  if (!stats || !hint || !parseBtn) return;
  const batch = state.batch;
  const demoNote = document.getElementById("demoNote");
  if (demoNote) demoNote.classList.toggle("hidden", !state.demo);

  if (batch) {
    const c = coverageOf(batch);
    const costText = state.demo ? "" :
      ` · 费用 <b>¥${Number(batch.cost_cny || 0).toFixed(4)}</b> / 预算 ¥${Number(batch.cost_limit_cny || 0).toFixed(2)}` +
      (batch.cost_limit_hit ? ' <span class="badge red">COST_LIMIT</span>' : "");
    stats.innerHTML = `上传 <b>${c.uploaded}</b> · 有效 <b>${c.valid}</b> · 唯一 <b>${c.unique}</b> · 已分析 <b>${c.analyzed}</b> · 失败 <b>${c.failed}</b> · 重复 <b>${c.duplicate}</b>${costText} ${batchStatusBadge(batch.status)}${state.demo ? ' <span class="badge blue">演示批次</span>' : ""}`;
  } else {
    const count = state.pendingFiles.length;
    stats.innerHTML = `已选择 <b>${count}</b> 个 PDF（待上传）。`;
  }

  let hintClass = "notice warning";
  let hintText = "";
  if (state.demo) {
    hintClass = "notice success";
    hintText = "演示批次已就绪：28 篇成功示例 + 2 篇重复 + 2 篇失败；证据、四类缺口已预生成，不解析正文、不调用模型。";
  } else if (batch && isBusy()) {
    hintClass = "notice";
    hintText = "分析进行中：解析 PDF → 抽取证据 → 运行时校验 → 主题聚类 → 识别缺口。单篇失败不会阻塞整批。";
  } else if (batch && batch.status === "ready") {
    hintClass = "notice success";
    hintText = `分析完成：已分析 ${batch.analyzed || 0} 篇；失败 ${batch.failed || 0} 篇、重复 ${batch.duplicate || 0} 篇。${batch.warning ? " " + batch.warning : ""}`;
  } else if (batch && batch.status === "failed") {
    hintClass = "notice danger";
    hintText = batch.error || "分析未完成；请查看失败清单并重试，或重新分析批次。";
  } else if (batch) {
    hintClass = "notice";
    hintText = "批次已上传，尚未开始分析。检查 LLM 配置后点击「开始分析」。";
  } else {
    const count = validPendingCount();
    if (count >= 31 && count <= 60) {
      hintClass = "notice success";
      hintText = `数量符合 31–60 篇，可以上传并开始分析。`;
    } else if (count < 31) {
      hintClass = "notice warning";
      hintText = `当前 ${count} 篇，少于 31 篇：主线要求 31–60 篇，已阻止分析。可继续选择文件或载入演示批次。`;
    } else {
      hintClass = "notice danger";
      hintText = `当前 ${count} 篇，超过 60 篇：请移除多余文件后再分析。`;
    }
    if (state.uploadInterrupted && state.pendingFiles.length) {
      hintClass = "notice danger";
      hintText = `上次上传中断：已选 ${state.pendingFiles.length} 个文件仍保留在本页，没有静默丢失。请检查网络后点击「重试上传并分析」。`;
    }
    if (state.config && state.config.llm_mode === "real" && !state.config.llm_configured) {
      hintText += " 当前未配置 LLM，真实分析不可用，可先载入演示批次。";
    }
  }
  hint.className = hintClass;
  hint.textContent = hintText;

  const configured = state.config ? state.config.llm_configured : false;
  let analyzeLabel = state.uploadInterrupted && state.pendingFiles.length ? "重试上传并分析" : "上传并开始分析";
  let analyzeDisabled = false;
  let analyzeTitle = "选择 31–60 篇 PDF 后上传并分析";
  if (state.uploading) {
    analyzeDisabled = true;
    analyzeLabel = "上传中…";
  } else if (state.demo) {
    analyzeDisabled = true;
    analyzeLabel = "演示批次无需分析";
    analyzeTitle = "演示数据已预生成；如需真实分析请重新开始并上传 PDF";
  } else if (batch) {
    if (isBusy()) {
      analyzeDisabled = true;
      analyzeLabel = "分析进行中…";
      analyzeTitle = "请等待完成或先取消";
    } else {
      analyzeLabel = batch.status === "uploaded" ? "开始分析" : "重新分析本批次";
      analyzeDisabled = !configured;
      analyzeTitle = configured ? "重新解析全部文件；现有缺口/选题会标记为已过期" : ERROR_MESSAGES.NO_LLM_KEY;
      if (batch.status === "uploaded") analyzeTitle = configured ? "开始解析与证据抽取" : ERROR_MESSAGES.NO_LLM_KEY;
    }
  } else {
    const count = validPendingCount();
    if (count < 31 || count > 60) {
      analyzeDisabled = true;
      analyzeTitle = count < 31 ? ERROR_MESSAGES.TOO_FEW_FILES : ERROR_MESSAGES.TOO_MANY_FILES;
    } else if (!configured) {
      analyzeDisabled = true;
      analyzeTitle = ERROR_MESSAGES.NO_LLM_KEY;
    }
  }
  parseBtn.textContent = analyzeLabel;
  parseBtn.disabled = analyzeDisabled;
  parseBtn.title = analyzeTitle;

  if (nextBtn) {
    const canNext = !!batch && (batch.status === "ready" || (batch.analyzed || 0) > 0);
    nextBtn.disabled = !canNext;
    nextBtn.title = canNext ? "进入证据矩阵" : "请先完成分析或载入演示批次";
  }

  renderFileList();
  renderAnalysis();
  renderFailureBox();
}

function renderFileList() {
  const list = document.getElementById("fileList");
  const countEl = document.getElementById("fileCount");
  if (!list) return;
  if (state.batch) {
    const papers = state.papers;
    countEl.textContent = papers.length ? `${papers.length} 个文件` : "";
    if (!papers.length) {
      list.innerHTML = `<div class="empty"><strong>批次中没有文件</strong>重新开始并选择新的 PDF。</div>`;
      return;
    }
    list.innerHTML = `<div class="table-wrap"><table class="file-table"><thead><tr>
        <th>文件名</th><th style="width:80px">大小</th><th style="width:110px">状态</th><th style="width:150px">操作</th>
      </tr></thead><tbody>` + papers.map(paper => {
      const status = paper.parse_status;
      let badge = `<span class="badge blue">待解析</span>`;
      if (status === "success") badge = `<span class="badge green">成功</span>`;
      else if (status === "partial") badge = `<span class="badge amber">部分抽取</span>`;
      else if (status === "failed") badge = `<span class="badge red">失败</span>`;
      else if (status === "duplicate") badge = `<span class="badge amber">重复</span>`;
      else if (status === "invalid") badge = `<span class="badge red">非 PDF</span>`;
      if (paper.garbled) badge += ` <span class="badge red">疑似乱码</span>`;
      const actions = [];
      if (status === "failed" && !state.demo && !isBusy() && isConfigured()) {
        actions.push(`<button class="btn small ghost" onclick="retryPaper('${paper.id}')">重试</button>`);
      }
      if (!state.demo && !isBusy()) {
        actions.push(`<button class="btn small ghost danger" onclick="removePaper('${paper.id}')" title="移除文件并标记依赖项需复核">移除</button>`);
      }
      return `<tr>
        <td class="file-name">${escapeHtml(paper.original_name || paper.filename)}
          ${paper.error ? `<div class="row-error">${escapeHtml(paper.error)}</div>` : ""}
          ${paper.garbled ? `<div class="row-error">${escapeHtml(paper.quality_note || "疑似乱码，证据按 unverified 处理")}</div>` : ""}
          ${paper.duplicate_of ? `<div class="small muted">重复于：${escapeHtml((paperById(paper.duplicate_of) || {}).title || paper.duplicate_of)}</div>` : ""}
        </td>
        <td class="muted">${formatBytes(paper.size_bytes)}</td>
        <td>${badge}${paper.theme && paper.theme !== "未分类" ? `<div class="small muted">${escapeHtml(paper.theme)}</div>` : ""}</td>
        <td><div class="file-actions">${actions.join("") || '<span class="small muted">—</span>'}</div></td>
      </tr>`;
    }).join("") + `</tbody></table></div>`;
    return;
  }
  const files = state.pendingFiles;
  countEl.textContent = files.length ? `${files.length} 个文件` : "";
  if (!files.length) {
    list.innerHTML = `<div class="empty"><strong>还没有文件</strong>选择 31–60 篇 PDF，或载入演示批次。</div>`;
    return;
  }
  list.innerHTML = `<div class="table-wrap"><table class="file-table"><thead><tr>
      <th>文件名</th><th style="width:80px">大小</th><th style="width:110px">状态</th><th style="width:80px">操作</th>
    </tr></thead><tbody>` + files.map((file, index) => `<tr>
      <td class="file-name">${escapeHtml(file.name)}</td>
      <td class="muted">${formatBytes(file.size)}</td>
      <td><span class="badge blue">待上传</span></td>
      <td><button class="btn small ghost" onclick="removePendingFile(${index})">移除</button></td>
    </tr>`).join("") + `</tbody></table></div>`;
}

function renderAnalysis() {
  const card = document.getElementById("analysisCard");
  if (!card) return;
  const batch = state.batch;
  if (!batch || state.demo || !(isBusy() || batch.status === "failed" || batch.status === "uploaded")) {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  const percent = Math.max(0, Math.min(100, Math.round(Number(batch.progress) || 0)));
  document.getElementById("analysisPercent").textContent = percent + "%";
  document.getElementById("analysisBar").style.width = percent + "%";
  const stageParts = [];
  stageParts.push(`阶段：${escapeHtml(batch.stage || (isBusy() ? "分析中" : batch.error ? "分析未完成" : "等待分析"))}`);
  if (batch.current_file) stageParts.push(`当前文件：${escapeHtml(batch.current_file)}`);
  if (batch.error) stageParts.push(`<span style="color:#a83a3a">${escapeHtml(batch.error)}</span>`);
  if (batch.warning) stageParts.push(`<span style="color:#a86b16">${escapeHtml(batch.warning)}</span>`);
  document.getElementById("analysisStage").innerHTML = stageParts.join("<br>");
  const c = coverageOf(batch);
  document.getElementById("analysisMeta").innerHTML = `
    <span>上传 ${c.uploaded}</span><span>有效 ${c.valid}</span><span>已分析 ${c.analyzed}</span>
    <span>失败 ${c.failed}</span><span>重复 ${c.duplicate}</span>
    <span>费用 ¥${Number(batch.cost_cny || 0).toFixed(4)} / 预算 ¥${Number(batch.cost_limit_cny || 0).toFixed(2)}</span>
    ${batch.cost_limit_hit ? `<span class="badge red">COST_LIMIT</span>` : ""}
    ${batch.updated_at ? `<span>更新：${escapeHtml(formatTime(batch.updated_at))}</span>` : ""}`;
  const actions = document.getElementById("analysisActions");
  const buttons = [];
  if (isBusy()) {
    buttons.push(`<button class="btn danger small" onclick="cancelAnalysis()" ${batch.canceled ? "disabled" : ""}>${batch.canceled ? "正在取消…" : "取消分析"}</button>`);
    buttons.push(`<span class="small muted">取消后保留已完成结果；之后可重试失败文件或重新分析。</span>`);
  } else if (batch.status === "failed") {
    if (isConfigured()) {
      buttons.push(`<button class="btn primary small" onclick="startAnalyze()">重新分析本批次</button>`);
    }
    if ((batch.failed_papers || []).length && isConfigured()) {
      buttons.push(`<button class="btn ghost small" onclick="retryAllFailed()">重试全部失败文件</button>`);
    }
    if (!isConfigured()) buttons.push(`<span class="small muted">${ERROR_MESSAGES.NO_LLM_KEY}</span>`);
  } else if (batch.status === "uploaded") {
    buttons.push(`<button class="btn primary small" onclick="startAnalyze()" ${isConfigured() ? "" : "disabled"}>开始分析</button>`);
  }
  actions.innerHTML = buttons.join("");
}

function renderFailureBox() {
  const box = document.getElementById("failureBox");
  if (!box) return;
  const batch = state.batch || {};
  const failed = batch.failed_papers || [];
  const duplicates = batch.duplicate_papers || [];
  const partial = batch.partial_papers || [];
  const groups = batch.duplicate_groups || [];
  const garbled = batch.garbled_papers || [];
  if (!state.batch || (!failed.length && !duplicates.length && !partial.length && !groups.length && !garbled.length)) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  document.getElementById("failureCount").textContent = (failed.length + duplicates.length + partial.length + garbled.length) + " 个";
  let html = "";
  if (failed.length) {
    html += `<h3>失败文件</h3><div class="table-wrap"><table class="file-table"><thead><tr>
      <th>文件</th><th>原因</th><th>建议处理</th><th style="width:90px">操作</th></tr></thead><tbody>` +
      failed.map(paper => {
        const actions = [];
        if (!state.demo && !isBusy() && isConfigured()) {
          actions.push(`<button class="btn small ghost" onclick="retryPaper('${paper.id}')">重试</button>`);
        }
        return `<tr><td class="file-name">${escapeHtml(paper.original_name || paper.filename)}</td>
          <td>${escapeHtml(paper.error || "解析失败")}</td>
          <td class="muted">${escapeHtml(paper.suggestion || "检查文件后重试或替换")}</td>
          <td>${actions.join("") || '<span class="small muted">—</span>'}</td></tr>`;
      }).join("") + `</tbody></table></div>
      ${failed.length > 1 && !state.demo ? `<div class="actions-row"><button class="btn small ghost" onclick="retryAllFailed()" ${isBusy() || !isConfigured() ? "disabled" : ""}>重试全部失败文件</button></div>` : ""}`;
  }
  if (groups.length) {
    html += `<h3 style="margin-top:14px">重复文献组（默认建议保留最新；可切换保留版本）</h3>`;
    html += groups.map(group => {
      const rows = (group.members || []).map(member => {
        const badges = [];
        if (member.is_keeper) badges.push('<span class="badge green">当前保留</span>');
        if (member.id === group.recommended_id) badges.push('<span class="badge blue">建议保留（最新）</span>');
        if (!member.has_evidence) badges.push('<span class="badge amber">暂无证据</span>');
        const action = member.is_keeper
          ? '<span class="small muted">当前版本</span>'
          : `<button class="btn small primary" onclick="keepDuplicate('${member.id}')" ${isBusy() ? "disabled" : ""} title="切换为该版本，证据将迁移/复核">选择保留此版本</button>`;
        return `<tr>
          <td class="file-name">${escapeHtml(member.filename)}<div class="small muted">${escapeHtml(member.title || "")}</div></td>
          <td class="muted">${escapeHtml(member.year || "年份未知")} · ${Math.round((member.size_bytes || 0) / 1024)} KB · ${member.evidence_count || 0} 条证据</td>
          <td>${badges.join(" ")}</td>
          <td>${action}</td>
        </tr>`;
      }).join("");
      return `<div class="card" style="margin:8px 0;box-shadow:none">
        <div class="small muted">重复组 · 当前保留：${escapeHtml((group.members.find(m => m.is_keeper) || {}).title || group.keeper_id)}</div>
        <div class="table-wrap"><table class="file-table"><thead><tr><th>文件 / 标题</th><th>年份 / 大小 / 证据</th><th>状态</th><th style="width:150px">操作</th></tr></thead><tbody>${rows}</tbody></table></div>
        <div class="small muted" style="margin-top:6px">切换保留版本会迁移可定位证据，并把依赖缺口/选题标记为「需复核」；不会静默删除历史文件。</div>
      </div>`;
    }).join("");
  } else if (duplicates.length) {
    html += `<h3 style="margin-top:14px">重复对（默认保留最新；重复项不重复计入分析）</h3><div class="table-wrap"><table class="file-table"><thead><tr><th>重复文件</th><th>保留文献</th></tr></thead><tbody>` +
      duplicates.map(item => `<tr><td class="file-name">${escapeHtml(item.filename)}</td><td>${escapeHtml(item.kept_title || item.duplicate_of)}</td></tr>`).join("") +
      `</tbody></table></div>`;
  }
  if (garbled.length) {
    html += `<h3 style="margin-top:14px">疑似乱码文本（保留原文；证据按 unverified 标注，不进入确定结论）</h3><div class="table-wrap"><table class="file-table"><thead><tr><th>文件</th><th>检测说明</th></tr></thead><tbody>` +
      garbled.map(item => `<tr><td class="file-name">${escapeHtml(item.filename)}<div class="small muted">${escapeHtml(item.title || "")}</div></td><td>${escapeHtml(item.quality_note || "疑似乱码")}</td></tr>`).join("") +
      `</tbody></table></div>`;
  }
  if (partial.length) {
    html += `<h3 style="margin-top:14px">部分字段缺失（不阻塞整批）</h3><div class="table-wrap"><table class="file-table"><thead><tr><th>文件</th><th>说明</th></tr></thead><tbody>` +
      partial.map(item => `<tr><td class="file-name">${escapeHtml(item.filename)}</td><td>${escapeHtml(item.error || "部分字段未抽取到")}</td></tr>`).join("") +
      `</tbody></table></div>`;
  }
  html += `<div class="small muted" style="margin-top:8px">单篇失败不会阻塞整批；导出报告会列出失败原因、重复组与建议处理方式。</div>`;
  document.getElementById("failureList").innerHTML = html;
}

async function keepDuplicate(paperId) {
  if (!state.batchId || isBusy()) {
    toast("分析进行中，暂不能切换重复保留版本", "warning");
    return;
  }
  const paper = paperById(paperId);
  const groups = (state.batch && state.batch.duplicate_groups) || [];
  let group = null;
  for (const item of groups) {
    if ((item.members || []).some(member => member.id === paperId)) { group = item; break; }
  }
  const member = group ? group.members.find(item => item.id === paperId) : null;
  const recommended = group ? group.members.find(item => item.id === group.recommended_id) : null;
  const ok = await askConfirm(
    "选择保留此版本",
    `将保留「${escapeHtml(member ? (member.filename || member.title) : paperId)}」作为该重复组版本；可定位证据会迁移，依赖缺口/选题会标记为「需复核」。` +
    (recommended && recommended.id !== paperId ? `<br>系统默认建议保留最新版本：${escapeHtml(recommended.filename || recommended.title)}。` : ""),
    "确认选择保留"
  );
  if (!ok) return;
  try {
    const result = await api("/api/batches/" + encodeURIComponent(state.batchId) + "/duplicates/keep", {
      method: "POST", json: { paper_id: paperId }
    });
    await loadBatch(state.batchId, { step: state.step, maxStep: state.maxStep });
    logAction("切换重复保留版本", (member ? (member.filename || member.title) : paperId));
    toast(
      `已切换保留版本；${result.affected_gaps || 0} 条缺口、${result.affected_topics || 0} 个选题标记需复核`,
      "warning"
    );
  } catch (err) { showError(err); }
}

async function loadDemo() {
  if (state.batchId) {
    const ok = await askConfirm("载入演示批次", "载入演示将离开当前批次（服务器上的当前批次仍保留）。是否继续？", "载入演示");
    if (!ok) return;
    stopPolling();
  }
  try {
    const response = await api("/api/demo", { method: "POST", json: { mode: state.mode } });
    state.pendingFiles = [];
    state.uploadInterrupted = false;
    await loadBatch(response.batch_id, { step: 2, maxStep: 2 });
    state.maxStep = Math.max(state.maxStep, 3);
    state.step = 2;
    renderAll();
    logAction("载入演示批次", "32 条示例 · 9 条缺口");
    toast("演示批次已载入：32 条示例、9 条缺口；不解析正文、不调用模型", "success");
  } catch (err) {
    showError(err);
  }
}

async function startAnalyze() {
  if (state.uploading) return;
  if (state.batchId && state.batch) {
    if (isBusy()) { toast(ERROR_MESSAGES.ANALYSIS_RUNNING, "warning"); return; }
    if (!isConfigured()) { toast(ERROR_MESSAGES.NO_LLM_KEY, "error"); return; }
    const ok = await askConfirm(
      "重新分析本批次",
      "将重新解析全部文件、重新抽取证据并识别缺口；现有缺口/选题会标记为「已过期」（保留历史但不进入导出）。是否继续？",
      "重新分析", true
    );
    if (!ok) return;
    try {
      await api("/api/batches/" + encodeURIComponent(state.batchId) + "/analyze", { method: "POST", json: {} });
      state.step = 1;
      state.maxStep = 1;
      state.confirmed = false;
      state.exported = false;
      state.exportMarkdown = "";
      state.exportError = "";
      state.batch.status = "parsing";
      state.batch.stage = "准备分析";
      state.batch.progress = 0;
      state.batch.error = "";
      renderAll();
      logAction("重新分析批次", "批次 " + state.batchId.slice(0, 8));
      startPolling();
    } catch (err) { showError(err); }
    return;
  }
  const count = validPendingCount();
  if (count < 31) { toast(ERROR_MESSAGES.TOO_FEW_FILES, "error"); return; }
  if (count > 60) { toast(ERROR_MESSAGES.TOO_MANY_FILES, "error"); return; }
  if (!isConfigured()) { toast(ERROR_MESSAGES.NO_LLM_KEY, "error"); return; }
  state.uploading = true;
  renderUpload();
  const form = new FormData();
  state.pendingFiles.forEach(file => form.append("files", file, file.name));
  form.append("mode", state.mode);
  try {
    const response = await api("/api/batches", { method: "POST", body: form });
    state.uploading = false;
    state.uploadInterrupted = false;
    state.pendingFiles = [];
    state.batchId = response.batch_id;
    state.batch = response.batch;
    state.demo = false;
    logAction("上传批次", `${count} 篇 PDF · 批次 ${response.batch_id.slice(0, 8)}`);
    const analyzeResponse = await api("/api/batches/" + encodeURIComponent(response.batch_id) + "/analyze", { method: "POST", json: {} });
    state.batch.status = "parsing";
    state.batch.stage = "准备分析";
    state.batch.progress = 0;
    state.step = 1;
    state.maxStep = 1;
    renderAll();
    logAction("启动分析", analyzeResponse.status || "parsing");
    toast("上传成功，分析已启动；进度每 2.5 秒更新", "success");
    startPolling();
  } catch (err) {
    state.uploading = false;
    if (!state.batchId && state.pendingFiles.length) {
      state.uploadInterrupted = true;
    }
    renderAll();
    showError(err);
    if (!state.batchId && state.pendingFiles.length) {
      toast("上传中断：已选 " + state.pendingFiles.length + " 个文件仍保留在本页，请检查网络后重试上传。", "warning", 6500);
    }
    if (state.batchId) {
      try { await loadBatch(state.batchId, { step: 1, maxStep: 1 }); } catch (loadErr) { console.error(loadErr); }
    }
  }
}

function startPolling() {
  stopPolling();
  state.polling = setInterval(pollStatus, 2500);
  pollStatus();
}
function stopPolling() {
  if (state.polling) {
    clearInterval(state.polling);
    state.polling = null;
  }
}
async function pollStatus() {
  if (!state.batchId) { stopPolling(); return; }
  try {
    const status = await api("/api/batches/" + encodeURIComponent(state.batchId) + "/status");
    const previousStatus = state.batch ? state.batch.status : null;
    state.batch = status;
    state.demo = !!status.demo;
    if (status.active && (status.status === "parsing" || status.status === "extracting")) {
      renderHeader();
      renderUpload();
      return;
    }
    stopPolling();
    await loadBatch(state.batchId, { step: 1, maxStep: 1 });
    if (status.status === "ready") {
      state.maxStep = Math.max(state.maxStep, 3);
      state.step = 1;
      renderAll();
      logAction("分析完成", `已分析 ${status.analyzed || 0} · 失败 ${status.failed || 0} · 重复 ${status.duplicate || 0}`);
      toast(`分析完成：已分析 ${status.analyzed || 0} 篇；失败 ${status.failed || 0}、重复 ${status.duplicate || 0}`, "success");
    } else {
      state.step = 1;
      state.maxStep = Math.max(1, (status.analyzed || 0) > 0 ? 2 : 1);
      renderAll();
      logAction("分析未完成", status.error || previousStatus || "unknown");
      toast(status.error || "分析未完成，请查看失败清单", "error");
    }
  } catch (err) {
    stopPolling();
    showError(err);
  }
}
async function cancelAnalysis() {
  if (!state.batchId) return;
  try {
    await api("/api/batches/" + encodeURIComponent(state.batchId) + "/cancel", { method: "POST", json: {} });
    state.batch.canceled = true;
    state.batch.stage = "正在取消…";
    renderUpload();
    logAction("取消分析");
    toast("已请求取消：当前文件完成后停止，并保留已完成结果", "warning");
  } catch (err) { showError(err); }
}
async function retryPaper(paperId) {
  if (!state.batchId) return;
  if (state.demo) { toast(ERROR_MESSAGES.DEMO_ONLY, "warning"); return; }
  try {
    await api("/api/batches/" + encodeURIComponent(state.batchId) + "/retry", { method: "POST", json: { paper_id: paperId } });
    state.step = 1;
    state.maxStep = 1;
    state.batch.status = "extracting";
    state.batch.stage = "重试失败文件";
    state.batch.progress = 5;
    renderAll();
    logAction("重试失败文件", paperId);
    toast("已开始重试失败文件", "success");
    startPolling();
  } catch (err) { showError(err); }
}
async function retryAllFailed() {
  if (!state.batchId) return;
  if (state.demo) { toast(ERROR_MESSAGES.DEMO_ONLY, "warning"); return; }
  try {
    await api("/api/batches/" + encodeURIComponent(state.batchId) + "/retry", { method: "POST", json: {} });
    state.step = 1;
    state.maxStep = 1;
    state.batch.status = "extracting";
    state.batch.stage = "重试失败文件";
    state.batch.progress = 5;
    renderAll();
    logAction("重试全部失败文件");
    toast("已开始重试失败文件", "success");
    startPolling();
  } catch (err) { showError(err); }
}
async function removePaper(paperId) {
  if (!state.batchId) return;
  const paper = paperById(paperId);
  const ok = await askConfirm(
    "移除文件",
    `确认移除「${escapeHtml(paper ? (paper.original_name || paper.filename) : paperId)}」？<br>该文件的证据会被删除，依赖缺口/选题会标记为「需复核」。此操作不可撤销。`,
    "移除文件", true
  );
  if (!ok) return;
  try {
    const result = await api("/api/papers/" + encodeURIComponent(paperId), { method: "DELETE" });
    await loadBatch(state.batchId, { step: state.step, maxStep: state.maxStep });
    logAction("移除文件", paper ? (paper.original_name || paper.filename) : paperId);
    toast(`已移除文件；${result.affected_gaps || 0} 条缺口、${result.affected_topics || 0} 个选题标记为需复核`, "warning");
  } catch (err) { showError(err); }
}

/* ---------------------------------------------------------- evidence */

function renderCoverage() {
  const el = document.getElementById("coverageStats");
  if (!el) return;
  const c = coverageOf(state.batch);
  el.innerHTML = [
    ["上传", c.uploaded], ["有效 PDF", c.valid], ["唯一文献", c.unique],
    ["已分析", c.analyzed], ["失败", c.failed], ["重复", c.duplicate]
  ].map(pair => `<div class="stat"><div class="stat-value">${pair[1]}</div><div class="stat-label">${pair[0]}</div></div>`).join("");
}

function renderEvidence() {
  const themeSel = document.getElementById("themeFilter");
  const langSel = document.getElementById("langFilter");
  const yearSel = document.getElementById("yearFilter");
  const verSel = document.getElementById("verFilter");
  const body = document.getElementById("matrixBody");
  const countEl = document.getElementById("matrixCount");
  if (!themeSel || !langSel || !yearSel || !verSel || !body) return;
  const currentTheme = themeSel.value || "all";
  const currentLang = langSel.value || "all";
  const currentYear = yearSel.value || "all";
  const currentVer = verSel.value || "all";
  const themes = Array.from(new Set(state.papers.map(paper => paper.theme).filter(Boolean)));
  const langs = Array.from(new Set(state.papers.map(paper => paper.language).filter(Boolean)));
  const years = Array.from(new Set(state.papers.map(paper => paper.year).filter(year => year != null)))
    .sort((a, b) => Number(b) - Number(a));
  themeSel.innerHTML = `<option value="all">全部主题</option>` + themes.map(name =>
    `<option value="${escapeHtml(name)}" ${name === currentTheme ? "selected" : ""}>${escapeHtml(name)}</option>`).join("");
  langSel.innerHTML = `<option value="all">全部语言</option>` + langs.map(name =>
    `<option value="${escapeHtml(name)}" ${name === currentLang ? "selected" : ""}>${escapeHtml(name)}</option>`).join("");
  yearSel.innerHTML = `<option value="all" ${currentYear === "all" ? "selected" : ""}>全部年份</option>` + years.map(year =>
    `<option value="${escapeHtml(year)}" ${String(year) === currentYear ? "selected" : ""}>${escapeHtml(year)}</option>`).join("");
  verSel.innerHTML = `<option value="all" ${currentVer === "all" ? "selected" : ""}>全部校验状态</option>
    <option value="verified" ${currentVer === "verified" ? "selected" : ""}>含 verified</option>
    <option value="unverified" ${currentVer === "unverified" ? "selected" : ""}>含 unverified</option>
    <option value="user_edited" ${currentVer === "user_edited" ? "selected" : ""}>含 user_edited</option>`;
  if (!state.batchId) {
    body.innerHTML = `<tr><td colspan="7"><div class="empty"><strong>还没有证据矩阵</strong>先上传并分析 31–60 篇 PDF，或载入演示批次。</div></td></tr>`;
    if (countEl) countEl.textContent = "";
    return;
  }
  const analyzed = state.papers.filter(paper => paper.parse_status === "success" || paper.parse_status === "partial");
  const query = (document.getElementById("matrixSearch")?.value || "").trim().toLowerCase();
  const filtered = analyzed.filter(paper => {
    if (currentTheme !== "all" && paper.theme !== currentTheme) return false;
    if (currentLang !== "all" && paper.language !== currentLang) return false;
    if (currentYear !== "all" && String(paper.year) !== currentYear) return false;
    const evs = state.evidence.filter(ev => ev.paper_id === paper.id);
    if (currentVer !== "all" && !evs.some(ev => ev.verification_status === currentVer)) return false;
    if (query) {
      const haystack = [paper.title, paper.authors, paper.original_name, paper.filename]
        .concat(evs.map(ev => (ev.value || "") + " " + (ev.quote || "")))
        .join(" ").toLowerCase();
      if (!haystack.includes(query)) return false;
    }
    return true;
  });
  const statusCounts = { verified: 0, unverified: 0, user_edited: 0 };
  state.evidence.forEach(ev => { statusCounts[ev.verification_status] = (statusCounts[ev.verification_status] || 0) + 1; });
  const totalPages = analyzed.reduce((sum, paper) => sum + (paper.page_count || 0), 0);
  const analyzedPages = analyzed.reduce((sum, paper) => sum + (paper.analyzed_pages || 0), 0);
  if (countEl) countEl.textContent = `当前显示 ${filtered.length} / ${analyzed.length} 篇 · 页面覆盖 ${analyzedPages}/${totalPages} · verified ${statusCounts.verified} · unverified ${statusCounts.unverified} · user_edited ${statusCounts.user_edited}`;
  if (!filtered.length) {
    body.innerHTML = `<tr><td colspan="7"><div class="empty"><strong>没有匹配的文献</strong>调整主题/语言/年份/校验状态筛选或搜索词。</div></td></tr>`;
    return;
  }
  body.innerHTML = filtered.map(paper => {
    const evs = FIELD_KEYS.map(field => state.evidence.find(ev => ev.paper_id === paper.id && ev.field === field));
    const verifiedCount = evs.filter(ev => ev && ev.verification_status === "verified").length;
    const unverifiedCount = evs.filter(ev => ev && ev.verification_status === "unverified").length;
    return `<tr>
      <td><div class="paper-title">${escapeHtml(paper.title || paper.original_name)}</div>
        <div class="paper-meta">${escapeHtml(paper.authors || "作者未知")} · ${escapeHtml(paper.year || "年份未知")} · ${escapeHtml(paper.language || "")} · ${escapeHtml(paper.theme || "未分类")}${paper.garbled ? ' · <span style="color:#a83a3a">疑似乱码</span>' : ""}${paper.parse_status === "partial" ? ' · <span style="color:#a86b16">部分字段缺失</span>' : ""}</div>
        <div class="paper-meta">${escapeHtml(paper.original_name || paper.filename)}</div></td>
      ${FIELD_KEYS.map((field, index) => {
        const ev = evs[index];
        if (!ev) return `<td><span class="small muted">（无证据）</span></td>`;
        return `<td><button class="matrix-cell" onclick="openEvidenceById('${ev.id}')">${escapeHtml(truncate(ev.value, 46))}<span class="ver">${verificationBadge(ev.verification_status)}</span></button></td>`;
      }).join("")}
      <td>${verifiedCount ? `<span class="badge green">${verifiedCount} verified</span>` : `<span class="badge gray">0 verified</span>`}
        ${unverifiedCount ? `<div style="margin-top:4px"><span class="badge amber">${unverifiedCount} unverified</span></div>` : ""}</td>
    </tr>`;
  }).join("");
}

function evidenceHeaderHtml(ev) {
  return `<div class="badge-row">${verificationBadge(ev.verification_status)}
    <span class="badge blue">${escapeHtml(ev.paper_title || "文献")}</span>
    <span class="badge gray">${escapeHtml(ev.field_label || FIELD_LABELS[ev.field] || ev.field)}</span>
    ${ev.theme ? `<span class="badge gray">${escapeHtml(ev.theme)}</span>` : ""}</div>`;
}

function openEvidenceById(evidenceId) {
  const ev = evidenceById(evidenceId);
  if (!ev) { toast("证据不存在或已被移除", "warning"); return; }
  const canEdit = state.mode === "fine";
  openModal("证据详情", `
    ${evidenceHeaderHtml(ev)}
    <div><b>${escapeHtml(ev.paper_title || "")}</b>
      <div class="small muted">${escapeHtml(ev.authors || "作者未知")} · ${escapeHtml(ev.year || "年份未知")} · ${escapeHtml(ev.original_name || ev.filename || "")}</div>
    </div>
    <div class="quote-box">
      <div class="small muted">抽取值（value）</div><div>${escapeHtml(ev.value || "")}</div>
      <div class="small muted" style="margin-top:8px">原文引文（quote，只读）</div><div>“${escapeHtml(ev.quote || "")}”</div>
    </div>
    <div class="small muted">定位：第 ${ev.page_index} 页${ev.page_end && ev.page_end !== ev.page_index ? "–" + ev.page_end : ""}${ev.paragraph_index ? " · 第 " + ev.paragraph_index + " 段" : ""}${ev.printed_page ? " · 印刷页 " + escapeHtml(ev.printed_page) : ""}</div>
    ${ev.garbled ? `<div class="notice danger"><b>疑似乱码来源：</b>该文献被标记为疑似乱码，相关证据按 unverified 处理，不进入确定结论。</div>` : ""}
    ${ev.paper_partial ? `<div class="notice warning"><b>部分字段缺失（E-14）：</b>来源文献标记为 partial；该证据所在缺口/选题需人工复核，缺失字段可在精细模式补录。</div>` : ""}
    ${ev.verification_status === "unverified" ? `<div class="notice warning"><b>unverified：</b>该引文未通过原文匹配（或来源被标记乱码），只能作为待核验线索，不能支撑确定结论。</div>` : ""}
    ${ev.verification_status === "user_edited" ? `<div class="notice warning"><b>user_edited：</b>用户编辑过抽取值，不作为 AI 证据；依赖缺口/选题已标记需复核。</div>` : ""}
    <div class="divider"></div>
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <button class="btn primary" onclick="openEvidencePage('${ev.id}')">打开原文页</button>
      <button class="btn ${canEdit ? "" : "ghost"}" ${canEdit ? "" : "disabled"} title="${canEdit ? "编辑抽取值（引文只读）" : "快速模式不可编辑证据，请切换精细模式"}" onclick="${canEdit ? `openEvidenceEdit('${ev.id}')` : ""}">编辑证据</button>
      <button class="btn ghost" onclick="closeModal()">关闭</button>
    </div>
  `);
}

async function openEvidencePage(evidenceId) {
  const ev = evidenceById(evidenceId);
  if (!ev) { toast("证据不存在", "warning"); return; }
  openModal("原文页", `<div class="empty">正在读取原文页…</div>`);
  try {
    const data = await api("/api/evidence/" + encodeURIComponent(evidenceId) + "/page");
    let pageHtml = "";
    const text = data.page_text || "";
    if (data.page_found) {
      if (data.span_start != null && data.span_end != null && data.span_end > data.span_start) {
        pageHtml = escapeHtml(text.slice(0, data.span_start)) +
          "<mark>" + escapeHtml(text.slice(data.span_start, data.span_end)) + "</mark>" +
          escapeHtml(text.slice(data.span_end));
      } else {
        pageHtml = escapeHtml(text);
      }
    }
    const crossPage = data.page_end && data.page_end !== data.page_index;
    state.pendingLocation = (data.paper.filename || "") + " · 第 " + data.page_index + " 页 · " + (data.quote || "").slice(0, 40);
    const pdfLink = data.pdf_url
      ? `<a class="btn ghost" target="_blank" rel="noopener" href="${escapeHtml(data.pdf_url + (state.token ? "?token=" + encodeURIComponent(state.token) : "") + "#page=" + data.page_index)}">在新标签打开 PDF（第 ${data.page_index} 页）</a>`
      : "";
    openModal("原文页 · 第 " + data.page_index + " 页", `
      <div class="notice ${data.verification_status === "verified" ? "" : "warning"}">
        文件：${escapeHtml(data.paper.filename)} · ${escapeHtml(data.paper.title || "")} · ${escapeHtml(data.paper.authors || "作者未知")} / ${escapeHtml(data.paper.year || "年份未知")}<br>
        定位：第 ${data.page_index} 页${data.printed_page ? "（印刷页 " + escapeHtml(data.printed_page) + "）" : ""}${crossPage ? "；引文跨页至第 " + data.page_end + " 页" : ""} · 状态 ${escapeHtml(data.verification_status)}
      </div>
      ${data.page_found ? `<div class="page-sim">${pageHtml}</div>` : `<div class="notice danger">该页文本不可用（可能超出解析范围）。可复制定位串后到原文核对。</div>`}
      <div class="quote-box"><div class="small muted">引文</div><div>“${escapeHtml(data.quote)}”</div></div>
      ${data.span_start == null ? `<div class="small muted">未能在该页定位高亮（可能为 unverified、跨页或引文不存在）。</div>` : ""}
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px">
        ${pdfLink}
        <button class="btn ghost" onclick="copyPendingLocation()">复制定位串</button>
        <button class="btn ghost" onclick="openEvidenceById('${evidenceId}')">返回证据详情</button>
        <button class="btn ghost" onclick="closeModal()">关闭</button>
      </div>
    `);
  } catch (err) {
    showError(err);
    openEvidenceById(evidenceId);
  }
}

async function copyLocation(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("定位串已复制", "success");
  } catch (err) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast("定位串已复制", "success");
    } catch (err2) {
      toast("复制失败，请手动选择文本", "error");
    }
  }
}
function copyPendingLocation() {
  copyLocation(state.pendingLocation || "");
}

function openEvidenceEdit(evidenceId) {
  if (state.mode !== "fine") {
    toast("快速模式不可编辑证据，请切换精细模式", "warning");
    return;
  }
  const ev = evidenceById(evidenceId);
  if (!ev) return;
  openModal("编辑证据抽取值", `
    <div class="small muted">引文（只读，保证可回溯，不能编辑）：</div>
    <div class="quote-box">“${escapeHtml(ev.quote)}”</div>
    <div class="form-field" style="margin-top:10px">
      <label for="evidenceValueInput">抽取值（value，可编辑）</label>
      <textarea id="evidenceValueInput">${escapeHtml(ev.value)}</textarea>
    </div>
    <div class="notice warning">保存后该证据标记为 <b>user_edited</b>（不作为 AI 证据）；依赖它的缺口/选题会标记为「需复核」，定稿需重新确认。</div>
    <div style="display:flex;gap:8px">
      <button class="btn primary" onclick="saveEvidenceEdit('${ev.id}')">保存</button>
      <button class="btn ghost" onclick="closeModal()">取消</button>
    </div>
  `);
}

async function saveEvidenceEdit(evidenceId) {
  const ev = evidenceById(evidenceId);
  const input = document.getElementById("evidenceValueInput");
  if (!ev || !input) return;
  const value = input.value.trim();
  if (!value) { toast("抽取值不能为空", "warning"); return; }
  try {
    const result = await api("/api/evidence/" + encodeURIComponent(evidenceId), { method: "PATCH", json: { value } });
    closeModal();
    state.confirmed = false;
    await refreshData();
    logAction("编辑证据", `${ev.paper_title || ev.filename || ev.paper_id} · ${ev.field_label || ev.field}`);
    toast(`证据已保存；${result.affected_gaps || 0} 条缺口、${result.affected_topics || 0} 个选题已标记需复核`, "warning");
  } catch (err) { showError(err); }
}

/* -------------------------------------------------------------- gaps */

function gapFilterValues() {
  return {
    type: document.getElementById("gapTypeFilter")?.value || "all",
    status: document.getElementById("gapStatusFilter")?.value || "all",
    q: (document.getElementById("gapSearch")?.value || "").trim().toLowerCase()
  };
}
function filteredGapsForRender() {
  const filter = gapFilterValues();
  const sufficiency = document.getElementById("gapSuffFilter")?.value || "all";
  return state.gaps.filter(gap => {
    if (filter.status === "stale") {
      if (gap.status !== "stale") return false;
    } else {
      if (gap.status === "stale") return false;
      if (filter.status !== "all" && gap.status !== filter.status) return false;
    }
    if (filter.type !== "all" && gap.type !== filter.type) return false;
    if (sufficiency !== "all" && gap.sufficiency !== sufficiency) return false;
    if (filter.q) {
      const text = [gap.title, gap.description, gap.why_gap].join(" ").toLowerCase();
      if (!text.includes(filter.q)) return false;
    }
    return true;
  });
}
function renderGaps() {
  const list = document.getElementById("gapList");
  if (!list) return;
  const typeSel = document.getElementById("gapTypeFilter");
  const statusSel = document.getElementById("gapStatusFilter");
  const suffSel = document.getElementById("gapSuffFilter");
  const previousType = typeSel.value || "all";
  const previousStatus = statusSel.value || "all";
  const previousSuff = suffSel.value || "all";
  typeSel.innerHTML = `<option value="all">全部类型</option>` + GAP_TYPES.map(type =>
    `<option value="${type.key}" ${type.key === previousType ? "selected" : ""}>${type.label}</option>`).join("");
  statusSel.innerHTML = `<option value="all" ${previousStatus === "all" ? "selected" : ""}>全部状态（不含过期）</option>
    <option value="pending" ${previousStatus === "pending" ? "selected" : ""}>待处理</option>
    <option value="accepted" ${previousStatus === "accepted" ? "selected" : ""}>已采纳</option>
    <option value="rejected" ${previousStatus === "rejected" ? "selected" : ""}>已剔除</option>
    <option value="needs_review" ${previousStatus === "needs_review" ? "selected" : ""}>需复核</option>
    <option value="stale" ${previousStatus === "stale" ? "selected" : ""}>已过期</option>`;
  suffSel.innerHTML = `<option value="all" ${previousSuff === "all" ? "selected" : ""}>全部充足性</option>
    <option value="sufficient" ${previousSuff === "sufficient" ? "selected" : ""}>证据充足</option>
    <option value="insufficient" ${previousSuff === "insufficient" ? "selected" : ""}>证据不足</option>`;
  const statement = document.getElementById("gapStatement");
  if (statement) {
    statement.textContent = `缺口新颖性仅相对于本批 ${(state.batch && state.batch.unique_count) || 0} 篇文献，不构成全网查新；四类均评估、允许某类为 0；AI 生成内容需人工核验。`;
  }
  if (!state.batchId) {
    list.innerHTML = `<div class="empty"><strong>还没有缺口</strong>先完成分析或载入演示批次。</div>`;
    document.getElementById("gapStats").innerHTML = "";
    return;
  }
  const nonStale = state.gaps.filter(gap => gap.status !== "stale");
  const counts = {
    total: nonStale.length,
    pending: nonStale.filter(gap => gap.status === "pending").length,
    accepted: nonStale.filter(gap => gap.status === "accepted").length,
    rejected: nonStale.filter(gap => gap.status === "rejected").length,
    review: nonStale.filter(gap => gap.status === "needs_review").length
  };
  document.getElementById("gapStats").innerHTML = [
    ["候选", counts.total], ["待处理", counts.pending], ["已采纳", counts.accepted],
    ["已剔除", counts.rejected], ["需复核", counts.review]
  ].map(pair => `<div class="stat"><div class="stat-value">${pair[1]}</div><div class="stat-label">${pair[0]}</div></div>`).join("");
  const banner = document.getElementById("gapBanner");
  if (banner) {
    if (!nonStale.length) {
      banner.innerHTML = `<div class="notice warning"><b>本批未发现候选缺口。</b>四类均已评估，允许为 0，未凑类生成；可调整批次或重试分析。</div>`;
    } else if (counts.accepted) {
      banner.innerHTML = `<div class="notice success">已采纳 <b>${counts.accepted}</b> 条缺口。点击「生成选题」继续；四类缺口不要求齐全。</div>`;
    } else {
      banner.innerHTML = `<div class="notice">尚未采纳缺口。四类均评估，某类可为 0；至少采纳 1 条才能生成选题。</div>`;
    }
  }
  const hint = document.getElementById("gapNextHint");
  if (hint) hint.textContent = counts.accepted ? `已采纳 ${counts.accepted} 条缺口` : "至少采纳 1 条缺口才能生成选题";
  const generateBtn = document.getElementById("generateTopicsBtn");
  if (generateBtn) {
    generateBtn.disabled = !counts.accepted || !state.batch || state.batch.status !== "ready";
    generateBtn.title = counts.accepted ? "基于已采纳缺口生成选题" : "请先采纳至少 1 条缺口";
  }
  const visible = filteredGapsForRender();
  const staleMode = gapFilterValues().status === "stale";
  if (!visible.length) {
    list.innerHTML = `<div class="empty"><strong>没有匹配的缺口</strong>调整类型/状态筛选或搜索词；某类缺口为 0 是允许的。</div>`;
    return;
  }
  list.innerHTML = GAP_TYPES.map(type => {
    const items = visible.filter(gap => gap.type === type.key);
    const allType = state.gaps.filter(gap => gap.type === type.key && (staleMode ? gap.status === "stale" : gap.status !== "stale"));
    const candidateCount = (state.gapMeta.type_candidates || {})[type.key] || 0;
    let headerCount = "";
    if (!items.length) {
      if (allType.length === 0 && candidateCount === 0 && !staleMode) headerCount = "0 条 · 本批未发现该类缺口（允许为 0）";
      else if (allType.length === 0) headerCount = "0 条匹配 · 该类当前无未过期候选";
      else headerCount = "0 条匹配 · 调整筛选可查看";
    } else {
      headerCount = `${items.length} 条 · ${type.desc}`;
    }
    return `<div class="gap-type"><h3>${type.label}</h3><span class="count">${escapeHtml(headerCount)}</span></div>` +
      (items.length ? `<div class="gap-grid">${items.map(gap => renderGapCard(gap)).join("")}</div>` : "");
  }).join("");
}
function renderGapCard(gap) {
  const cls = gap.status === "accepted" ? "accepted" : gap.status === "rejected" ? "rejected" :
    gap.status === "needs_review" ? "needs_review" : gap.status === "stale" ? "stale" : "";
  const evidenceChips = (gap.evidence_ids || []).map(id => {
    const ev = evidenceById(id);
    if (!ev) return `<span class="evidence-chip missing">证据已移除</span>`;
    const mark = ev.verification_status === "verified" ? "✓" : "⚠";
    return `<span class="evidence-chip" title="${escapeHtml(ev.paper_title || "")}" onclick="openEvidenceById('${ev.id}')">${escapeHtml(truncate(ev.paper_title || ev.filename || "文献", 18))} · ${escapeHtml(ev.field_label || FIELD_LABELS[ev.field])} ${mark}</span>`;
  }).join("");
  const sufficiency = gap.sufficiency === "insufficient"
    ? `<span class="badge red">证据不足</span>` : `<span class="badge green">证据充足</span>`;
  const degraded = gap.degraded
    ? `<span class="badge amber" title="${escapeHtml((gap.partial_papers || []).join("；"))}">部分字段缺失·需复核</span>` : "";
  const novelty = gap.novelty_risk === "new" ? `<span class="badge blue">新颖性：新</span>` :
    gap.novelty_risk === "repeat" ? `<span class="badge amber">新颖性：可能重复</span>` :
    `<span class="badge gray">新颖性：不确定</span>`;
  const actions = [];
  if (gap.status === "pending" || gap.status === "needs_review") {
    actions.push(`<button class="btn small primary" onclick="setGapStatus('${gap.id}','accepted')">采纳</button>`);
    actions.push(`<button class="btn small ghost" onclick="setGapStatus('${gap.id}','rejected')">剔除</button>`);
  } else if (gap.status === "accepted") {
    actions.push(`<button class="btn small ghost" onclick="setGapStatus('${gap.id}','pending')">撤销采纳</button>`);
    actions.push(`<button class="btn small ghost" onclick="setGapStatus('${gap.id}','rejected')">剔除</button>`);
  } else if (gap.status === "rejected") {
    actions.push(`<button class="btn small ghost" onclick="setGapStatus('${gap.id}','pending')">恢复</button>`);
  }
  if (gap.status !== "stale") {
    actions.push(`<button class="btn small ghost" onclick="openGapEdit('${gap.id}')">编辑</button>`);
  }
  actions.push(`<button class="btn small ghost" onclick="openGapEvidence('${gap.id}')">查看证据</button>`);
  const papers = (gap.paper_ids || []).map(id => (paperById(id) || {}).title || "").filter(Boolean);
  return `<div class="gap-card ${cls}">
    <div class="badge-row">${statusBadge(gap.status)} ${sufficiency} ${degraded} ${novelty}</div>
    <h4>${escapeHtml(gap.title)}</h4>
    <p>${escapeHtml(gap.description)}</p>
    <p class="why"><b>为什么是缺口：</b>${escapeHtml(gap.why_gap)}</p>
    ${papers.length ? `<div class="small muted">涉及文献：${escapeHtml(papers.join("；"))}</div>` : ""}
    <div>${evidenceChips || '<span class="small muted">（无证据）</span>'}</div>
    <div class="gap-actions">${actions.join("")}</div>
    <div class="small muted" style="border-top:1px dashed #edf0f4;padding-top:6px">AI 生成，需人工核验；缺口新颖性仅相对于本批文献，不构成全网查新。</div>
  </div>`;
}
async function setGapStatus(gapId, status) {
  const gap = gapById(gapId);
  if (!gap) return;
  try {
    const result = await api("/api/gaps/" + encodeURIComponent(gapId), { method: "PATCH", json: { status } });
    state.gaps = state.gaps.map(item => item.id === gapId ? result.gap : item);
    state.confirmed = false;
    if (status === "rejected" || result.affected_topics > 0) {
      await refreshData();
    } else {
      renderAll();
      saveSnapshot();
    }
    logAction(status === "accepted" ? "采纳缺口" : status === "rejected" ? "剔除缺口" : "恢复缺口", gap.title);
    if (status === "accepted" && gap.sufficiency === "insufficient") {
      toast("已采纳，但该缺口标记证据不足，导出时会标注且不支撑确定结论", "warning");
    } else {
      toast(status === "accepted" ? "已采纳缺口" : status === "rejected" ? "已剔除缺口；依赖选题已标记需复核" : "已恢复为待处理", status === "rejected" ? "warning" : "success");
    }
  } catch (err) { showError(err); }
}
async function bulkSetGaps(status) {
  const targets = filteredGapsForRender().filter(gap => {
    if (status === "accepted") return gap.status === "pending" || gap.status === "needs_review";
    return gap.status === "pending" || gap.status === "needs_review" || gap.status === "accepted";
  });
  if (!targets.length) { toast("当前筛选没有可操作的缺口", "warning"); return; }
  if (status === "rejected") {
    const ok = await askConfirm("批量剔除缺口", `将剔除当前筛选的 ${targets.length} 条缺口；依赖它们的选题会标记「需复核」。是否继续？`, "批量剔除", true);
    if (!ok) return;
  }
  let updated = 0;
  let errors = 0;
  for (const gap of targets) {
    try {
      await api("/api/gaps/" + encodeURIComponent(gap.id), { method: "PATCH", json: { status } });
      updated += 1;
    } catch (err) { errors += 1; }
  }
  state.confirmed = false;
  await refreshData();
  logAction(status === "accepted" ? "批量采纳缺口" : "批量剔除缺口", `${updated} 条`);
  toast(`已更新 ${updated} 条缺口${errors ? `；${errors} 条失败` : ""}`, errors ? "warning" : "success");
}
function resetGapFilters() {
  const typeSel = document.getElementById("gapTypeFilter");
  const statusSel = document.getElementById("gapStatusFilter");
  const suffSel = document.getElementById("gapSuffFilter");
  const search = document.getElementById("gapSearch");
  if (typeSel) typeSel.value = "all";
  if (statusSel) statusSel.value = "all";
  if (suffSel) suffSel.value = "all";
  if (search) search.value = "";
  renderGaps();
  toast("已重置缺口筛选", "success");
}
function openGapEdit(gapId) {
  const gap = gapById(gapId);
  if (!gap) return;
  openModal("编辑缺口", `
    <div class="form-field"><label for="gapTitleInput">标题</label><input id="gapTitleInput" value="${escapeHtml(gap.title)}"></div>
    <div class="form-field"><label for="gapDescInput">描述</label><textarea id="gapDescInput">${escapeHtml(gap.description)}</textarea></div>
    <div class="form-field"><label for="gapWhyInput">为什么是缺口</label><textarea id="gapWhyInput">${escapeHtml(gap.why_gap)}</textarea></div>
    <div class="notice warning">保存后缺口标记为「需复核」，依赖它的选题同步标记「需复核」；定稿需重新确认。</div>
    <div style="display:flex;gap:8px">
      <button class="btn primary" onclick="saveGapEdit('${gap.id}')">保存</button>
      <button class="btn ghost" onclick="closeModal()">取消</button>
    </div>
  `);
}
async function saveGapEdit(gapId) {
  const title = document.getElementById("gapTitleInput").value.trim();
  const description = document.getElementById("gapDescInput").value.trim();
  const whyGap = document.getElementById("gapWhyInput").value.trim();
  if (!title || !description || !whyGap) { toast("标题、描述、为什么是缺口均不能为空", "warning"); return; }
  try {
    await api("/api/gaps/" + encodeURIComponent(gapId), { method: "PATCH", json: { title, description, why_gap: whyGap } });
    closeModal();
    state.confirmed = false;
    await refreshData();
    logAction("编辑缺口", title);
    toast("缺口已保存并标记为「需复核」；依赖选题已同步", "warning");
  } catch (err) { showError(err); }
}
function openGapEvidence(gapId) {
  const gap = gapById(gapId);
  if (!gap) return;
  const rows = (gap.evidence_ids || []).map(id => {
    const ev = evidenceById(id);
    if (!ev) return `<div class="notice warning">有一条证据已被移除，请重新复核该缺口。</div>`;
    return `<div class="card" style="margin:8px 0;box-shadow:none">
      ${evidenceHeaderHtml(ev)}
      <div><b>${escapeHtml(ev.paper_title || "")}</b> <span class="small muted">${escapeHtml(ev.authors || "")} · ${escapeHtml(ev.year || "")} · ${escapeHtml(ev.original_name || ev.filename || "")}</span></div>
      <div class="small">${escapeHtml(ev.field_label || FIELD_LABELS[ev.field])}：${escapeHtml(ev.value)}</div>
      <div class="quote-box" style="margin-top:6px">“${escapeHtml(ev.quote)}”</div>
      <div class="small muted">第 ${ev.page_index}${ev.page_end && ev.page_end !== ev.page_index ? "–" + ev.page_end : ""} 页${ev.paragraph_index ? " · 第 " + ev.paragraph_index + " 段" : ""}</div>
      <button class="btn small ghost" style="margin-top:6px" onclick="openEvidenceById('${ev.id}')">查看证据详情</button>
    </div>`;
  }).join("");
  openModal("缺口证据：" + gap.title, `
    ${gap.sufficiency === "insufficient" ? `<div class="notice warning">该缺口标记证据不足：导出时会标注，不支撑确定结论。</div>` : ""}
    ${rows || `<div class="empty"><strong>没有关联证据</strong>请人工复核该缺口。</div>`}
    <div class="small muted">只有 verified 证据支撑确定结论；unverified/user_edited 仅作待核验线索。</div>
    <button class="btn ghost" onclick="closeModal()">关闭</button>
  `);
}

/* ------------------------------------------------------------ topics */

function renderTopics() {
  const list = document.getElementById("topicList");
  if (!list) return;
  const statusSel = document.getElementById("topicStatusFilter");
  const previousStatus = statusSel.value || "all";
  statusSel.innerHTML = `<option value="all" ${previousStatus === "all" ? "selected" : ""}>全部状态（不含过期）</option>
    <option value="pending" ${previousStatus === "pending" ? "selected" : ""}>待处理</option>
    <option value="accepted" ${previousStatus === "accepted" ? "selected" : ""}>已采纳</option>
    <option value="rejected" ${previousStatus === "rejected" ? "selected" : ""}>已剔除</option>
    <option value="needs_review" ${previousStatus === "needs_review" ? "selected" : ""}>需复核</option>
    <option value="stale" ${previousStatus === "stale" ? "selected" : ""}>已过期</option>`;
  const statement = document.getElementById("topicStatement");
  if (statement) {
    statement.textContent = `选题与缺口均为 AI 生成的研究辅助材料，需人工核验；新颖性仅相对于本批 ${(state.batch && state.batch.unique_count) || 0} 篇文献，不构成全网查新。`;
  }
  if (!state.batchId) {
    list.innerHTML = `<div class="empty"><strong>还没有选题</strong>先完成分析、采纳缺口，再生成选题。</div>`;
    return;
  }
  const nonStale = nonStaleTopics();
  const accepted = acceptedTopics();
  const banner = document.getElementById("topicBanner");
  if (banner) {
    if (!nonStale.length) {
      banner.innerHTML = `<div class="notice">还没有生成选题。返回缺口页采纳至少 1 条缺口，然后点击「生成选题」。</div>`;
    } else if (!accepted.length) {
      banner.innerHTML = `<div class="notice warning">已有 ${nonStale.length} 个候选选题，尚未采纳。可逐条采纳，或确认仅导出缺口清单。</div>`;
    } else if (accepted.length < 3) {
      banner.innerHTML = `<div class="notice warning">已采纳 <b>${accepted.length}</b> 个选题，低于目标 3–5。可在缺口页补充采纳缺口后重新生成，或确认后导出（报告会标注）。</div>`;
    } else {
      banner.innerHTML = `<div class="notice success">已采纳 <b>${accepted.length}</b> 个选题。确认定稿后进入导出。</div>`;
    }
  }
  const hint = document.getElementById("topicNextHint");
  if (hint) hint.textContent = accepted.length ? `已采纳 ${accepted.length} 个选题` : "未采纳选题时可仅导出缺口";
  const confirmBtn = document.getElementById("confirmBtn");
  if (confirmBtn) {
    const gaps = acceptedGaps().length;
    confirmBtn.disabled = !gaps || !state.batch || state.batch.status !== "ready";
    confirmBtn.title = gaps ? "确认定稿并生成报告" : "至少采纳 1 条缺口";
  }
  const regenerate = document.getElementById("regenerateBtn");
  if (regenerate) {
    regenerate.disabled = !acceptedGaps().length || !state.batch || state.batch.status !== "ready";
  }
  const filter = {
    status: statusSel.value || "all",
    q: (document.getElementById("topicSearch")?.value || "").trim().toLowerCase()
  };
  const pool = filter.status === "stale" ? state.topics.filter(topic => topic.status === "stale") : nonStale;
  const visible = pool.filter(topic => {
    if (filter.status !== "all" && filter.status !== "stale" && topic.status !== filter.status) return false;
    if (filter.q) {
      const text = [topic.title, topic.research_question, topic.method_clues, topic.data_clues, topic.risks]
        .join(" ").toLowerCase();
      if (!text.includes(filter.q)) return false;
    }
    return true;
  });
  if (!nonStale.length && filter.status !== "stale") {
    list.innerHTML = `<div class="empty"><strong>还没有选题</strong>返回缺口页采纳缺口后，点击「生成选题」。</div>`;
    return;
  }
  if (!visible.length) {
    list.innerHTML = `<div class="empty"><strong>没有匹配的选题</strong>调整搜索或状态筛选。</div>`;
    return;
  }
  list.innerHTML = visible.map(topic => renderTopicCard(topic)).join("");
}

function renderTopicCard(topic) {
  const cls = topic.status === "accepted" ? "accepted" : topic.status === "rejected" ? "rejected" :
    topic.status === "needs_review" ? "needs_review" : topic.status === "stale" ? "stale" : "";
  const gapTitles = (topic.gap_titles && topic.gap_titles.length)
    ? topic.gap_titles
    : (topic.gap_ids || []).map(id => (gapById(id) || {}).title || "").filter(Boolean);
  const evidenceChips = (topic.evidence_ids || []).map(id => {
    const ev = evidenceById(id);
    if (!ev) return `<span class="evidence-chip missing">证据已移除</span>`;
    return `<span class="evidence-chip" title="${escapeHtml(ev.paper_title || "")}" onclick="openEvidenceById('${ev.id}')">${escapeHtml(truncate(ev.paper_title || ev.filename || "文献", 18))} · ${escapeHtml(ev.field_label || FIELD_LABELS[ev.field])} ${ev.verification_status === "verified" ? "✓" : "⚠"}</span>`;
  }).join("");
  const actions = [];
  if (topic.status === "pending" || topic.status === "needs_review") {
    actions.push(`<button class="btn small primary" onclick="setTopicStatus('${topic.id}','accepted')">采纳</button>`);
    actions.push(`<button class="btn small ghost" onclick="setTopicStatus('${topic.id}','rejected')">剔除</button>`);
  } else if (topic.status === "accepted") {
    actions.push(`<button class="btn small ghost" onclick="setTopicStatus('${topic.id}','pending')">撤销采纳</button>`);
    actions.push(`<button class="btn small ghost" onclick="setTopicStatus('${topic.id}','rejected')">剔除</button>`);
  } else if (topic.status === "rejected") {
    actions.push(`<button class="btn small ghost" onclick="setTopicStatus('${topic.id}','pending')">恢复</button>`);
  }
  if (topic.status !== "stale") {
    actions.push(`<button class="btn small ghost" onclick="openTopicEdit('${topic.id}')">编辑</button>`);
  }
  actions.push(`<button class="btn small ghost" onclick="openTopicEvidence('${topic.id}')">查看证据</button>`);
  return `<div class="topic-card ${cls}">
    <div class="badge-row">${statusBadge(topic.status)}
      ${topic.degraded ? `<span class="badge amber" title="${escapeHtml((topic.partial_papers || []).join("；"))}">部分字段缺失·需复核</span>` : ""}
      ${gapTitles.length ? `<span class="badge blue">来源缺口：${escapeHtml(truncate(gapTitles.join("；"), 60))}</span>` : ""}
    </div>
    <h3>${escapeHtml(topic.title)}</h3>
    <div class="topic-grid">
      <div class="topic-field"><b>研究问题：</b>${escapeHtml(topic.research_question)}</div>
      <div class="topic-field"><b>对应缺口：</b>${escapeHtml(gapTitles.join("；") || "（未关联）")}</div>
      <div class="topic-field"><b>方法与数据线索：</b>${escapeHtml(topic.method_clues)}；${escapeHtml(topic.data_clues)}</div>
      <div class="topic-field"><b>可行性与风险：</b>${escapeHtml(topic.feasibility)}；${escapeHtml(topic.risks)}</div>
      <div class="topic-field"><b>与已有研究区别：</b>${escapeHtml(topic.difference_from_existing)}</div>
    </div>
    <div>${evidenceChips || '<span class="small muted">（无关联证据）</span>'}</div>
    <div class="topic-actions">${actions.join("")}</div>
    <div class="small muted" style="border-top:1px dashed #edf0f4;padding-top:6px">AI 生成，需人工核验；选题新颖性仅相对于本批文献，不构成全网查新。</div>
  </div>`;
}
async function setTopicStatus(topicId, status) {
  const topic = topicById(topicId);
  if (!topic) return;
  try {
    const result = await api("/api/topics/" + encodeURIComponent(topicId), { method: "PATCH", json: { status } });
    state.topics = state.topics.map(item => item.id === topicId ? result.topic : item);
    state.confirmed = false;
    renderAll();
    saveSnapshot();
    logAction(status === "accepted" ? "采纳选题" : status === "rejected" ? "剔除选题" : "恢复选题", topic.title);
    toast(status === "accepted" ? "已采纳选题" : status === "rejected" ? "已剔除选题" : "已恢复为待处理", status === "rejected" ? "warning" : "success");
  } catch (err) { showError(err); }
}
async function generateTopics(force) {
  if (!state.batchId || !state.batch) return;
  if (!acceptedGaps().length) {
    toast("没有已采纳缺口，无法生成选题；请先在缺口页采纳至少 1 条", "error");
    return;
  }
  if (force && nonStaleTopics().length) {
    const ok = await askConfirm("重新生成选题", "重新生成会保留已采纳缺口，并把现有选题标记为「已过期」（不进入导出）。是否继续？", "重新生成", true);
    if (!ok) return;
  }
  try {
    const result = await api("/api/batches/" + encodeURIComponent(state.batchId) + "/topics/generate", { method: "POST", json: {} });
    state.maxStep = Math.max(state.maxStep, 4);
    state.step = 4;
    state.confirmed = false;
    await loadBatch(state.batchId, { step: 4, maxStep: 4 });
    logAction("生成选题", `${result.generated} 个 · 采纳缺口 ${result.accepted_gaps || 0}`);
    let message = `已生成 ${result.generated} 个选题候选`;
    if (result.below_target) message += "；低于目标 3–5，导出前会提示";
    if (result.skipped_gaps) message += `；${result.skipped_gaps} 个采纳缺口缺少 verified 证据，未生成`;
    toast(message, result.below_target || result.skipped_gaps ? "warning" : "success");
  } catch (err) { showError(err); }
}
function openTopicEdit(topicId) {
  const topic = topicById(topicId);
  if (!topic) return;
  openModal("编辑选题", `
    <div class="form-field"><label for="topicTitleInput">题目</label><input id="topicTitleInput" value="${escapeHtml(topic.title)}"></div>
    <div class="form-field"><label for="topicQuestionInput">研究问题</label><textarea id="topicQuestionInput">${escapeHtml(topic.research_question)}</textarea></div>
    <div class="form-field"><label for="topicMethodInput">方法与数据线索</label><textarea id="topicMethodInput">${escapeHtml(topic.method_clues + "；" + topic.data_clues)}</textarea></div>
    <div class="form-field"><label for="topicRiskInput">可行性与风险</label><textarea id="topicRiskInput">${escapeHtml(topic.feasibility + "；" + topic.risks)}</textarea></div>
    <div class="form-field"><label for="topicDiffInput">与已有研究区别</label><textarea id="topicDiffInput">${escapeHtml(topic.difference_from_existing)}</textarea></div>
    <div class="notice warning">保存后该选题标记为「需复核」，须重新采纳并确认定稿。</div>
    <div style="display:flex;gap:8px">
      <button class="btn primary" onclick="saveTopicEdit('${topic.id}')">保存</button>
      <button class="btn ghost" onclick="closeModal()">取消</button>
    </div>
  `);
}
async function saveTopicEdit(topicId) {
  const title = document.getElementById("topicTitleInput").value.trim();
  const question = document.getElementById("topicQuestionInput").value.trim();
  const methodAndData = document.getElementById("topicMethodInput").value.trim();
  const riskText = document.getElementById("topicRiskInput").value.trim();
  const difference = document.getElementById("topicDiffInput").value.trim();
  if (!title || !question || !methodAndData || !riskText || !difference) {
    toast("选题字段均不能为空", "warning");
    return;
  }
  const parts = methodAndData.split("；");
  const method = parts.shift() || "";
  const data = parts.join("；") || "（未单独填写）";
  const riskParts = riskText.split("；");
  const feasibility = riskParts.shift() || "";
  const risks = riskParts.join("；") || "（未单独填写）";
  try {
    await api("/api/topics/" + encodeURIComponent(topicId), {
      method: "PATCH",
      json: {
        title, research_question: question, method_clues: method, data_clues: data,
        feasibility, risks, difference_from_existing: difference
      }
    });
    closeModal();
    state.confirmed = false;
    await refreshData();
    logAction("编辑选题", title);
    toast("选题已保存并标记为「需复核」", "warning");
  } catch (err) { showError(err); }
}
function openTopicEvidence(topicId) {
  const topic = topicById(topicId);
  if (!topic) return;
  const rows = (topic.evidence_ids || []).map(id => {
    const ev = evidenceById(id);
    if (!ev) return `<div class="notice warning">有一条证据已移除，请复核该选题。</div>`;
    return `<div class="card" style="margin:8px 0;box-shadow:none">
      ${evidenceHeaderHtml(ev)}
      <div><b>${escapeHtml(ev.paper_title || "")}</b> <span class="small muted">${escapeHtml(ev.authors || "")} · ${escapeHtml(ev.year || "")} · ${escapeHtml(ev.original_name || ev.filename || "")}</span></div>
      <div class="small">${escapeHtml(ev.field_label || FIELD_LABELS[ev.field])}：${escapeHtml(ev.value)}</div>
      <div class="quote-box" style="margin-top:6px">“${escapeHtml(ev.quote)}”</div>
      <div class="small muted">第 ${ev.page_index}${ev.page_end && ev.page_end !== ev.page_index ? "–" + ev.page_end : ""} 页</div>
      <button class="btn small ghost" style="margin-top:6px" onclick="openEvidenceById('${ev.id}')">查看证据详情</button>
    </div>`;
  }).join("");
  openModal("选题证据：" + topic.title, `
    ${rows || `<div class="empty"><strong>没有关联证据</strong>请人工复核。</div>`}
    <div class="small muted">只有 verified 证据支撑确定结论；unverified/user_edited 仅作待核验线索。</div>
    <button class="btn ghost" onclick="closeModal()">关闭</button>
  `);
}

/* ------------------------------------------------------------ confirm */

async function confirmAndExport() {
  if (!state.batchId || !state.batch) return;
  if (state.batch.status !== "ready") { toast("批次尚未分析完成，无法定稿", "warning"); return; }
  const gaps = acceptedGaps();
  const topics = acceptedTopics();
  if (!gaps.length) { toast("至少采纳 1 条缺口后才能定稿导出", "error"); return; }
  const nonStale = nonStaleTopics();
  let gapsOnly = false;
  if (!nonStale.length || !topics.length) {
    const ok = await askConfirm(
      "仅导出缺口",
      `当前${nonStale.length ? "没有已采纳的选题" : "还没有生成选题"}，将只导出已采纳缺口清单（选题处标注「未定稿选题」）。是否继续？`,
      "仅导出缺口"
    );
    if (!ok) return;
    gapsOnly = true;
  } else if (topics.length < 3) {
    const ok = await askConfirm(
      "低于目标选题数",
      `已采纳 ${topics.length} 个选题，低于目标 3–5。仍要确认定稿并导出吗？报告会标注该情况。`,
      "仍然定稿导出"
    );
    if (!ok) return;
  }
  try {
    const result = await api("/api/batches/" + encodeURIComponent(state.batchId) + "/confirm", {
      method: "POST",
      json: { mode: state.mode, gaps_only: gapsOnly }
    });
    state.confirmed = true;
    state.batch.confirmed = true;
    state.confirmWarnings = result.warnings || [];
    state.maxStep = 5;
    state.step = 5;
    state.exported = false;
    state.exportMarkdown = "";
    state.exportError = "";
    saveSnapshot();
    logAction("确认定稿", `缺口 ${result.accepted_gaps} · 选题 ${result.accepted_topics} · ${state.mode === "quick" ? "快速" : "精细"}模式`);
    renderAll();
    toast("已确认定稿，正在生成 Markdown 报告", "success");
    await fetchExportPreview();
  } catch (err) { showError(err); }
}

/* ------------------------------------------------------------- export */

async function ensureExportPreview() {
  if (!state.confirmed || !state.batchId) return;
  if (state.exportMarkdown || state.exportLoading) return;
  await fetchExportPreview();
}
async function fetchExportPreview() {
  if (!state.batchId || !state.confirmed) return;
  state.exportLoading = true;
  state.exportError = "";
  renderExport();
  try {
    let response;
    try {
      response = await fetch("/api/batches/" + encodeURIComponent(state.batchId) + "/export", { headers: authHeaders() });
    } catch (err) {
      throw new AppError("NETWORK", ERROR_MESSAGES.NETWORK);
    }
    if (!response.ok) {
      let payload = null;
      try { payload = await response.json(); } catch (err) {}
      const error = (payload && payload.error) || {};
      throw new AppError(error.code || ("HTTP_" + response.status), error.message || "导出失败", error.details);
    }
    state.exportMarkdown = await response.text();
    state.exportFilename = "研究缺口与选题报告_" + state.batchId + ".md";
    state.exportError = "";
  } catch (err) {
    state.exportMarkdown = "";
    state.exportError = errorMessage(err);
  } finally {
    state.exportLoading = false;
    renderExport();
  }
}
function renderExport() {
  const preview = document.getElementById("exportPreview");
  const badge = document.getElementById("exportBadge");
  const meta = document.getElementById("exportMeta");
  const status = document.getElementById("exportStatus");
  const download = document.getElementById("downloadBtn");
  const copy = document.getElementById("copyBtn");
  if (!preview) return;
  if (status) {
    status.innerHTML = (state.confirmWarnings || []).map(text => `<div class="notice warning">${escapeHtml(text)}</div>`).join("");
  }
  if (!state.confirmed) {
    preview.textContent = "请先在「选题定稿」页确认定稿，再进入导出。";
    badge.className = "badge blue"; badge.textContent = "待定稿";
    if (download) download.disabled = true;
    if (copy) copy.disabled = true;
    if (meta) meta.innerHTML = "尚未确认定稿。返回第 4 步完成缺口/选题确认。";
    return;
  }
  if (state.exportLoading) {
    preview.textContent = "正在生成 Markdown 报告…";
    badge.className = "badge blue"; badge.textContent = "生成中";
    if (download) download.disabled = true;
    if (copy) copy.disabled = true;
    if (meta) meta.textContent = "正在读取报告…";
    return;
  }
  if (state.exportError) {
    preview.textContent = state.exportError;
    badge.className = "badge red"; badge.textContent = "生成失败";
    if (download) download.disabled = true;
    if (copy) copy.disabled = true;
    if (meta) meta.textContent = "导出失败；页面数据保留，可重试。";
    return;
  }
  if (!state.exportMarkdown) {
    preview.textContent = "报告尚未生成。";
    badge.className = "badge blue"; badge.textContent = "待生成";
    if (download) download.disabled = true;
    if (copy) copy.disabled = true;
    return;
  }
  preview.textContent = state.exportMarkdown;
  badge.className = "badge green"; badge.textContent = "已生成";
  if (download) download.disabled = false;
  if (copy) copy.disabled = false;
  const c = coverageOf(state.batch);
  if (meta) {
    const cost = state.batch.cost || {};
    meta.innerHTML = `批次：上传 ${c.uploaded} / 有效 ${c.valid} / 唯一 ${c.unique} / 已分析 ${c.analyzed} / 失败 ${c.failed} / 重复 ${c.duplicate}<br>
      模式（定稿时）：${state.batch.mode === "fine" ? "精细模式" : "快速模式"}；引擎：${state.demo ? "演示数据" : (state.batch.llm_mode === "mock" ? "mock" : "真实模型")}<br>
      成本：¥${Number(cost.cost_cny || 0).toFixed(4)} / 预算 ¥${Number(cost.budget_cny || 0).toFixed(2)}（${cost.estimated ? "mock/演示估算" : "按 usage 估算"}）<br>
      报告含：缺口、选题、证据引文与位置、矩阵摘要、覆盖统计、失败清单、重复组、乱码标记、学术诚信/新颖性声明。<br>
      服务端已保存导出记录；已下载的文件不会随批次清理删除。`;
  }
}
function downloadMarkdown() {
  if (!state.confirmed || !state.exportMarkdown) { toast("报告尚未生成", "warning"); return; }
  const blob = new Blob([state.exportMarkdown], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = state.exportFilename || "研究缺口与选题报告.md";
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  state.exported = true;
  saveSnapshot();
  logAction("下载 Markdown 报告", `${acceptedGaps().length} 条缺口 · ${acceptedTopics().length} 个选题`);
  toast("Markdown 已开始下载", "success");
}
async function copyMarkdown() {
  if (!state.confirmed || !state.exportMarkdown) { toast("报告尚未生成", "warning"); return; }
  try {
    await navigator.clipboard.writeText(state.exportMarkdown);
    toast("已复制 Markdown", "success");
  } catch (err) {
    try {
      const ta = document.createElement("textarea");
      ta.value = state.exportMarkdown;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast("已复制 Markdown", "success");
    } catch (err2) {
      toast("复制失败，请手动选择预览内容", "error");
    }
  }
}

/* ---------------------------------------------------------- help/reset */

function openHelp() {
  openModal("MVP 使用说明", `
    <div class="notice">这是真实 MVP：解析你上传的 PDF 并调用模型（或 mock/演示数据），不是纯静态原型。</div>
    <div><b>主线：</b>上传 31–60 篇 PDF → 解析/去重 → 提取并校验证据 → 证据矩阵 → 四类缺口筛选 → 生成 1–5 个选题（目标 3–5）→ 确认定稿 → 导出 Markdown。</div>
    <div><b>模式：</b>快速模式支持批量采纳/剔除；精细模式可逐条编辑证据抽取值。两种模式使用同一套 verified 证据标准，切换不会自动改变已有决策。</div>
    <div><b>证据：</b>引文经规范化后必须与所声称页面原文连续匹配；<span class="badge green">verified</span> 才支撑确定结论，<span class="badge amber">unverified</span> 仅作待核验线索，<span class="badge orange">user_edited</span> 不作为 AI 证据。</div>
    <div><b>演示：</b>「载入演示批次」使用内置 32 条示例（28 成功 + 2 重复 + 2 失败）、9 条缺口，不解析正文、不调用模型，报告会明确标注。</div>
    <div><b>重复文献：</b>默认按年份/修改时间建议保留最新；可在重复组中「选择保留此版本」，系统会迁移可定位证据并把依赖缺口/选题标记「需复核」。</div>
    <div><b>乱码/中断：</b>检测到 mojibake 时保留原文、把相关证据标为 unverified；上传中断时保留已选清单并提示重试。</div>
    <div><b>成本：</b>按模型 usage（mock 为估算）累计 token 与费用；<code>LLM_BUDGET_CNY</code> 默认 50，超限返回 <code>COST_LIMIT</code> 并停止后续模型调用。</div>
    <div><b>配置：</b>真实分析需在启动前设置 <code>LLM_API_BASE</code>、<code>LLM_API_KEY</code>、<code>LLM_MODEL</code>；<code>LLM_MODE=mock</code> 用于离线测试；无 key 时真实分析会被阻止。</div>
    <div><b>限制：</b>不支持扫描件 OCR、联网检索、账号/协作；单批 31–60 篇，单文件 ≤50MB、≤300 页，单批 ≤500MB。</div>
    <div><b>声明：</b>AI 生成的研究辅助材料需人工核验；缺口新颖性仅相对于本批文献，不构成全网查新。</div>
    <button class="btn primary" onclick="closeModal()">知道了</button>
  `);
}
function openPrivacy() {
  openModal("数据处理说明", `
    <div class="notice warning">本工具默认在本机运行；使用第三方 LLM 时，当前任务所需文本块会发送给模型服务商，完整 PDF 不上传。</div>
    <div><b>存储：</b>PDF 与解析结果保存在服务端 <code>DATA_DIR</code>（默认 <code>06-MVP/data</code>）；批次 7 天后在服务启动时清理，用户可提前删除。</div>
    <div><b>操作记录：</b>批次 id、步骤、模式与操作日志保存在本机浏览器 localStorage，不上传；可随时清空。</div>
    <div><b>导出：</b>Markdown 由浏览器下载；服务端 <code>data/exports/</code> 保留生成记录，不随批次清理删除，需用户自行管理。</div>
    <div><b>公网：</b>如设置 <code>APP_TOKEN</code>，API 需要 <code>X-App-Token</code> 请求头（浏览器页面可在 URL 加 <code>?token=...</code> 一次性载入）。</div>
    <div><b>声明：</b>本产品不承诺「数据绝不离开本机」；使用第三方模型时按服务商条款处理。</div>
    <button class="btn primary" onclick="closeModal()">关闭</button>
  `);
}
function openHistory() {
  const log = (state.log && state.log.length) ? state.log : ((state.pendingSnapshot && state.pendingSnapshot.log) || []);
  const rows = log.length ? log.map(entry => `<div class="history-row">
      <div class="small muted">${escapeHtml(entry.time)} · 步骤 ${entry.step || "-"}</div>
      <div><b>${escapeHtml(entry.action)}</b>${entry.detail ? " · " + escapeHtml(entry.detail) : ""}</div>
    </div>`).join("") : `<div class="empty"><strong>还没有操作记录</strong>完成上传、筛选、生成或导出后会出现在这里。</div>`;
  openModal("操作记录（仅本机）", `${rows}
    <div class="small muted">记录保存在浏览器 localStorage，不上传；不上传不代表结果已验收。</div>
    <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
      <button class="btn danger" onclick="clearHistory()">清空记录</button>
      <button class="btn ghost" onclick="closeModal()">关闭</button>
    </div>`);
}
function clearHistory() {
  state.log = [];
  if (state.pendingSnapshot) state.pendingSnapshot.log = [];
  state.lastAction = null;
  saveSnapshot();
  closeModal();
  toast("操作记录已清空", "success");
}
async function confirmReset() {
  const targetBatch = state.batchId || (state.pendingSnapshot && state.pendingSnapshot.batchId) || null;
  if (state.batchId && isBusy()) {
    toast("分析进行中，请先取消并等待停止后再重新开始", "warning");
    return;
  }
  const ok = await askConfirm(
    "重新开始",
    "将删除服务器上的当前批次与上传文件（已下载的 Markdown 不受影响），并清空本机进度与操作记录。是否继续？",
    "确认重新开始", true
  );
  if (!ok) return;
  if (targetBatch) {
    try { await api("/api/batches/" + encodeURIComponent(targetBatch), { method: "DELETE" }); }
    catch (err) {
      if (err.code !== "BAD_STATE") { showError(err); return; }
    }
  }
  resetLocalState();
  try { localStorage.removeItem(SNAPSHOT_KEY); } catch (err) {}
  renderAll();
  toast("已清空本机进度；可重新上传或载入演示批次", "success");
}
function resetLocalState() {
  stopPolling();
  state.batchId = null;
  state.batch = null;
  state.demo = false;
  state.papers = [];
  state.evidence = [];
  state.themes = [];
  state.gaps = [];
  state.topics = [];
  state.gapMeta = { type_candidates: {}, type_counts: {}, status_counts: {} };
  state.topicMeta = { accepted_gaps: 0, accepted_topics: 0, below_target: false };
  state.pendingFiles = [];
  state.uploadInterrupted = false;
  state.step = 1;
  state.maxStep = 1;
  state.mode = "quick";
  state.confirmed = false;
  state.exported = false;
  state.exportMarkdown = "";
  state.exportFilename = "";
  state.exportError = "";
  state.exportLoading = false;
  state.confirmWarnings = [];
  state.uploading = false;
  state.log = [];
  state.pendingSnapshot = null;
  state.modalResolve = null;
  const banner = document.getElementById("resumeBanner");
  if (banner) banner.classList.add("hidden");
}

/* -------------------------------------------------------------- render */

function renderAll() {
  renderStepper();
  renderMode();
  renderHeader();
  renderConfigNotice();
  renderUpload();
  renderCoverage();
  renderEvidence();
  renderGaps();
  renderTopics();
  renderExport();
}

document.addEventListener("DOMContentLoaded", init);
