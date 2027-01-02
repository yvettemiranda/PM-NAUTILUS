import { displayStatus, curveSegments, modeSwitchDecision, walletOriginSecure, liveWalletAccountVerified, liveRunSummary, redemptionApprovalAction, panelVisible, setMarkupIfChanged } from "./ui-state.js?v=20261023-ui1";
import { curveTimeBounds, resolveCurveWindow, panCurveWindow, curveWindowPoints } from "./curve-window.js?v=20261023-ui1";

const $ = (selector) => document.querySelector(selector);

const ui = {
  dashboard: null,
  activeTab: "positions",
  dashboardAt: 0,
  dashboardError: null,
  recordLimit: 20,
  recordCursor: null,
  recordHead: null,
  recordChangesCursor: null,
  recordChangesFirstSeq: null,
  recordGeneration: null,
  recordRequest: 0,
  recordView: null,
  performance: null,
  performanceAt: 0,
  performanceLoading: false,
  performanceRequest: 0,
  performanceError: null,
  chartIndex: null,
  curveEnd: null,
  curveDrag: null,
  curveAccountVisible: null,
  portfolioAccountVisible: null,
  curveGranularity: "H",
  wallet: null,
  walletAt: 0,
  walletLoading: false,
  walletPending: false,
  walletError: null,
  walletActionError: null,
  walletEpoch: 0,
  walletRuleKey: null,
  preferences: null,
  strategyStatus: "STOPPED",
  displayMode: "TEST",
  testAccountId: 1,
  events: [],
  candidateCount: 0,
  displayCandidateCount: 0,
  staleCandidateCount: 0,
  visibleCandidateCount: 20,
  positionsExpanded: false,
  positionSnapshot: null,
  tradeRecordsExpanded: false,
  tradeRecordsLoaded: false,
  tradeRecordsLoading: false,
  tradeRecords: [],
  tradeRecordTotalCount: 0,
  tradeRecordsError: null,
  tradeRecordsLoadedAt: 0,
  tradeRecordsLocked: false,
  tradeRecordsRendered: null,
  liveStrategyStatus: null,
  liveStatusAt: 0,
  configDirty: false,
  configRevision: 0,
  viewResponseError: null,
  loading: false,
  dashboardRequest: 0,
  reloadRequested: false,
  mutationVersion: 0,
  controlPending: false,
  controlRequest: 0,
  messageTimer: null,
};

const POSITION_PREVIEW_LIMIT = 20;
const WALLET_REFRESH_MS = 15_000;
const WALLET_ACTION_TIMEOUT_MS = 90_000;
const BACKUP_ACTION_TIMEOUT_MS = 1_800_000;
const MAX_BACKUP_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024;

const TRADE_RECORD_REFRESH_MS = 3_000;
const CATEGORY_LABELS_ZH = {
  Politics: "政治",
  Sports: "体育",
  Crypto: "加密",
  Esports: "电竞",
  Iran: "伊朗",
  Finance: "财务",
  Geopolitics: "地缘政治",
  Tech: "科技",
  Culture: "文化",
  Economy: "经济",
  Weather: "天气",
  Mentions: "提及",
  Elections: "选举",
  Art: "艺术",
};
const REJECTION_LABELS_ZH = {
  SCOPE: "市场范围以外", EVENT_INACTIVE: "事件未开放", INACTIVE: "市场未开放",
  V2_DISABLED: "未启用 V2", UNSUPPORTED_VERSION: "协议版本未知",
  INVALID_IDENTITY: "标识不完整", INVALID_FEES: "费率信息异常", INVALID_TIME: "日期异常",
  UNSUPPORTED_TICK: "不支持的报价步长", INVALID_MINIMUM: "最小订单异常",
  INVALID_METADATA: "资料不完整", SETTLED: "已结算", UNAVAILABLE: "不可交易",
  CLOSED: "已关闭或超出范围",
  RESULT_COUNT: "结果数",
  CATEGORY: "类别",
  GAME_START: "比赛已开始",
  DURATION_MISSING: "时长未知",
  DURATION_BELOW_MIN: "时长过短",
  DURATION_ABOVE_MAX: "时长过长",
  PROGRESS_MISSING: "进度未知",
  PROGRESS_BELOW_ZERO: "尚未开始",
  PROGRESS_ABOVE_MAX: "进度超限",
  BOOK_NOT_READY: "盘口未就绪",
  QUOTE_PASS: "报价通过",
  ASK_MISSING: "无卖盘",
  ASK_BELOW_MIN: "买价过低",
  ASK_ABOVE_MAX: "买价过高",
  BID_MISSING: "无买盘",
  BID_ASK_RATIO: "买卖盘比例不足",
  MIN_ORDER_SIZE: "最小下单量无效",
  TICK_SIZE: "最小价差无效",
  ORDER_BUDGET: "单笔金额不足",
};

let csrfToken = "";

function viewContext() {
  return { mode: ui.displayMode, accountId: ui.displayMode === "TEST" ? ui.testAccountId : null, version: ui.mutationVersion };
}

function sameAccount(target) {
  return target.mode === ui.displayMode && target.accountId === (ui.displayMode === "TEST" ? ui.testAccountId : null);
}

function sameView(target) {
  return sameAccount(target) && target.version === ui.mutationVersion;
}

function responseForView(data, target = viewContext()) {
  return Boolean(data) && (!data.executionMode || data.executionMode === target.mode) &&
    (target.mode !== "TEST" || Number(data.accountId ?? 1) === target.accountId);
}

function accountLabel(target = viewContext()) {
  return target.mode === "TEST" ? `TEST 账户 ${target.accountId}` : "LIVE";
}

function acceptViewResponse(data, target) {
  if (!sameView(target)) return false;
  if (responseForView(data, target)) return true;
  const message = "账户或版本不兼容，请刷新页面。";
  clearCurrentView({ responseError: message });
  showMessage(message, true);
  return false;
}

// A proxy may return an empty page, HTML or an error object with HTTP 200.
// Validate before acknowledging writes or replacing any confirmed snapshot.
function validApiResult(path, body) {
  if (!body || typeof body !== "object" || Array.isArray(body)) return false;
  const endpoint = path.split("?")[0];
  if (endpoint.startsWith("/api/live/wallet")) {
    return typeof body.configured === "boolean" && typeof body.status === "string";
  }
  if (endpoint.endsWith("/trade-records")) {
    return Array.isArray(body.records) && (body.changes == null || Array.isArray(body.changes));
  }
  if (endpoint.endsWith("/performance")) {
    return body.series == null ? Array.isArray(body.points)
      : Array.isArray(body.series.H) && Array.isArray(body.series.D);
  }
  // Dashboard, settings and run controls return the same account snapshot.
  return ["TEST", "LIVE"].includes(body.executionMode) && typeof body.strategy?.status === "string" &&
    Array.isArray(body.preferences?.marketTypes) && Array.isArray(body.positions) &&
    Boolean(body.portfolio) && Array.isArray(body.marketScan?.events);
}

async function api(path, options = {}, target = viewContext()) {
  path = path.replace("/api/test/", `/api/${target.mode.toLowerCase()}/`);
  if (path.startsWith("/api/dashboard")) path += `${path.includes("?") ? "&" : "?"}mode=${target.mode}`;
  if (target.mode === "TEST" && (/^\/api\/test\//i.test(path) || path.startsWith("/api/dashboard"))) {
    path += `${path.includes("?") ? "&" : "?"}account_id=${target.accountId}`;
  }
  options.headers = { ...options.headers, "x-pm-csrf": csrfToken };
  const response = await fetch(path, {
    signal: AbortSignal.timeout(10000),
    ...options,
    headers:
      options.body === undefined
        ? options.headers
        : { "content-type": "application/json", ...options.headers },
  });
  csrfToken = response.headers.get("x-pm-csrf") || csrfToken;
  const rawBody = await response.text();
  let body;
  try {
    body = JSON.parse(rawBody);
  } catch {
    // Keep proxy pages out of account data and user-facing error messages.
  }
  if (!response.ok) {
    throw new Error(body?.error || body?.message || body?.detail || `请求失败（${response.status}）`);
  }
  if (!validApiResult(path, body)) {
    throw new Error(options.method ? "服务器响应不完整，操作结果未确认，请刷新后核对。" : "服务器响应不完整，数据未更新。");
  }
  return body;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => {
    const entities = {
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    };
    return entities[character];
  });
}

function showMessage(message, error = false) {
  const element = $("#message");
  element.textContent = message;
  element.className = error ? "error" : "success";
  if (ui.messageTimer !== null) window.clearTimeout(ui.messageTimer);
  ui.messageTimer = window.setTimeout(() => {
    element.textContent = "";
    element.className = "";
    ui.messageTimer = null;
  }, 4_500);
}

function formatMoney(value, signed = false) {
  if (value === null || value === undefined || value === "") return "—";
  const amount = Number(value);
  if (!Number.isFinite(amount)) return "—";
  const prefix = signed && amount > 0 ? "+" : "";
  return `${prefix}${amount.toFixed(2)}U`;
}

function formatCents(value) {
  if (value === null || value === undefined || value === "") return "—";
  const cents = Number(value) * 100;
  return Number.isFinite(cents) ? `${cents.toFixed(2)}¢` : "—";
}

const quantityFormatter = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 4});
const countFormatter = new Intl.NumberFormat("zh-CN");
const clockFormatter = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
const dateFormatter = new Intl.DateTimeFormat("zh-CN", {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false});

function formatQuantity(value) {
  if (value === null || value === undefined || value === "") return "—";
  const quantity = Number(value);
  if (!Number.isFinite(quantity)) return "—";
  return quantityFormatter.format(quantity);
}

function formatClock(value) {
  if (value === null || value === undefined || value === "") return "—";
  const date = new Date(value);
  return Number.isFinite(date.getTime())
    ? clockFormatter.format(date)
    : "—";
}

function formatDate(value) {
  if (value === null || value === undefined || value === "") return "—";
  const date = new Date(value);
  return Number.isFinite(date.getTime())
    ? dateFormatter.format(date)
    : "—";
}

function formatCount(value) {
  const count = Number(value);
  return Number.isFinite(count) ? countFormatter.format(Math.max(0, count)) : "0";
}

function setMoneyValue(selector, value, signed = false) {
  const element = $(selector);
  const amount = Number(value);
  element.textContent = formatMoney(value, signed);
  element.dataset.tone = amount > 0 ? "positive" : amount < 0 ? "negative" : "neutral";
}

function setButtonPending(button, pending, label = "处理中") {
  if (!button) return;
  if (pending) {
    button.dataset.idleLabel = button.textContent.trim();
    button.classList.add("is-pending");
    button.setAttribute("aria-busy", "true");
    button.textContent = label;
    button.disabled = true;
    return;
  }
  button.classList.remove("is-pending");
  button.removeAttribute("aria-busy");
  if (button.dataset.idleLabel) button.textContent = button.dataset.idleLabel;
  delete button.dataset.idleLabel;
  button.disabled = false;
}

function recordMutation() {
  ui.mutationVersion += 1;
  if (ui.loading) ui.reloadRequested = true;
}

function marketTitleMarkup(item) {
  const title = escapeHtml(item.marketQuestion || item.eventTitle || "未命名市场");
  return item.marketUrl
    ? `<a class="market-link" href="${escapeHtml(item.marketUrl)}" target="_blank" rel="noreferrer">${title}<span aria-hidden="true">↗</span></a>`
    : `<span class="market-link">${title}</span>`;
}

function progressMarkup(progressPercent, label = "市场进度") {
  const progress = Number(progressPercent);
  if (!Number.isFinite(progress)) {
    return '<div class="progress-track is-empty" aria-label="市场进度待更新"><span></span></div>';
  }
  const clamped = Math.min(100, Math.max(0, progress));
  return `<div class="progress-track" role="progressbar" aria-label="${escapeHtml(label)} ${clamped.toFixed(1)}%" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${clamped.toFixed(1)}"><span style="width:${clamped.toFixed(1)}%"></span></div>`;
}

function currentPositions(positions = []) {
  return positions.filter((position) => Number(position.quantity) > 0)
    .sort((a, b) => Number(Boolean(a.belowSellMinimumAfterExit)) - Number(Boolean(b.belowSellMinimumAfterExit)) ||
      Number(positionUnpriced(a)) - Number(positionUnpriced(b)));
}

function positionUnpriced(position) {
  return ["UNAVAILABLE", "NOT_READY", "RECONNECTING", "DISCONNECTED"].includes(position.currentSellPriceStatus);
}

function liveAccountVisible() {
  if (!responseForView(ui.dashboard) || ui.dashboard.executionMode !== ui.displayMode || ui.dashboard.positionsAvailable === false) return false;
  return ui.displayMode !== "LIVE" || liveWalletAccountVerified({
    dashboard: ui.dashboard, wallet: ui.wallet, walletAt: ui.walletAt, error: ui.walletError,
  });
}

function testExecutionSuspended() {
  return ui.displayMode === "TEST" && responseForView(ui.dashboard) && ui.dashboard?.testExecutionSuspended === true;
}

function testAccountReadOnly() {
  return ui.displayMode === "TEST" && responseForView(ui.dashboard) && ui.dashboard?.testAccountReadOnly === true;
}

function testBackgroundRestorable() {
  return testExecutionSuspended() && !testAccountReadOnly() && ui.strategyStatus === "PAUSED" && ui.dashboard.liveExecutionEnabled === false && ui.dashboard.modeSwitchInProgress === false && ui.dashboard.canRestoreTestBackground === true;
}

function testSuspendedNotice() {
  return "TEST后台已停用，历史只读。不再接收行情、模拟交易、退出、结算或更新曲线。";
}

function renderPortfolio(portfolio, positions = []) {
  ui.portfolioAccountVisible = liveAccountVisible();
  if (!ui.portfolioAccountVisible) { portfolio = null; positions = []; }
  if (ui.displayMode === "LIVE") {
    // The read-only balance in settings belongs to the same verified snapshot.
    const cash = ui.portfolioAccountVisible ? ui.dashboard?.strategy?.availableCash : null;
    $("#initial-capital").value = cash == null ? "" : Number(cash).toFixed(2);
  }
  const value = (current, previous) => portfolio && current in portfolio ? portfolio[current] : portfolio?.[previous];
  setMoneyValue("#total-funds", value("estimatedTotalFunds", "totalFunds"));
  setMoneyValue("#available-cash", portfolio?.availableCash);
  const legacyPnl = portfolio?.unrealizedPnl == null || portfolio?.realizedPnl == null ? null : Number(portfolio.realizedPnl) + Number(portfolio.unrealizedPnl);
  const currentPnl = portfolio && "knownTotalPnl" in portfolio ? portfolio.knownTotalPnl : legacyPnl;
  const pnl = currentPnl == null || !Number.isFinite(Number(currentPnl)) ? null : Number(currentPnl);
  setMoneyValue("#net-pnl", pnl, true);
  const initial = Number(ui.dashboard?.strategy?.initialCapital);
  $("#net-return").textContent = ui.displayMode === "TEST" && pnl !== null && initial > 0 ? `${pnl > 0 ? "+" : ""}${(pnl / initial * 100).toFixed(2)}%` : "";
  $("#net-return").dataset.tone = pnl > 0 ? "positive" : pnl < 0 ? "negative" : "neutral";
  setMoneyValue("#realized-pnl", portfolio?.realizedPnl, true);
  setMoneyValue("#unrealized-pnl", value("knownUnrealizedPnl", "unrealizedPnl"), true);
  setMoneyValue("#position-value", value("estimatedPositionValue", "positionValue"));
  setMoneyValue("#known-position-value", portfolio?.knownPositionValue);
  setMoneyValue("#unpriced-position-cost", portfolio?.unpricedPositionCost);
  const unvalued = portfolio?.unvaluedPositionCount ?? 0;
  const failed = portfolio?.failedRedemptionCount ?? 0;
  $("#net-pnl-label").textContent = "累计盈亏估算";
  const summary = $("#valuation-summary");
  summary.textContent = [
    unvalued ? `${formatCount(unvalued)} 笔按成本暂计` : "",
    failed ? `${formatCount(failed)} 笔赎回待核查` : "",
  ].filter(Boolean).join(" · ");
  summary.hidden = !summary.textContent;
  $("#position-value-label").textContent = unvalued ? "持仓估算（含暂计成本）" : portfolio?.residualCount ? "持仓盘口估值（含尾仓）" : "持仓买盘估值";
  $("#unpriced-position-cost-item").hidden = !portfolio || !unvalued;
  $("#known-position-value-item").hidden = !portfolio || !unvalued;
  const valuationNote = $("#valuation-note");
  const notes = [];
  const quoteNext = testExecutionSuspended() ? "TEST后台已停用，行情暂停。" : "恢复报价后重新计算。";
  if (unvalued) notes.push(portfolio && "unpricedPositionCost" in portfolio
    ? `${formatCount(unvalued)} 笔暂无报价，按剩余成本 ${formatMoney(portfolio.unpricedPositionCost)} 计入，浮盈亏暂记 0。${quoteNext}`
    : `${formatCount(unvalued)} 笔暂无报价，浮盈亏暂记 0。${quoteNext}`);
  if (failed) notes.push(`${formatCount(failed)} 笔赎回处置待核查，浮盈亏暂记 0。${formatMoney(portfolio.failedRedemptionCostFallback)} 成本暂计${portfolio.failedRedemptionCashIncludedCount ? `，${formatCount(portfolio.failedRedemptionCashIncludedCount)} 笔已计现金的部分不重复计入` : ""}。`);
  if (notes.length) notes.push("曲线显示历史记录，仅连接完整估值点。");
  valuationNote.hidden = !portfolio || !notes.length;
  valuationNote.textContent = [
    unvalued ? `${formatCount(unvalued)} 笔暂无报价 · 成本暂计${portfolio && "unpricedPositionCost" in portfolio ? ` ${formatMoney(portfolio.unpricedPositionCost)}` : ""} · 浮盈亏暂记 0` : "",
    failed ? `${formatCount(failed)} 笔赎回待核查` : "",
  ].filter(Boolean).join("；");
  $("#valuation-detail").textContent = notes.join(" ");
  $("#valuation-detail").hidden = valuationNote.hidden;
  const positionCount = ui.dashboard?.positionCount ?? currentPositions(positions).length;
  const count = $("#portfolio-position-count");
  count.textContent = liveAccountVisible() ? `${formatCount(positionCount)}单` : "—";
  count.dataset.tone = "neutral";
}

function renderModeControl() {
  const modeToggle = $("#mode-toggle");
  const liveView = ui.displayMode === "LIVE";
  modeToggle.textContent = ui.displayMode;
  modeToggle.dataset.mode = ui.displayMode;
  modeToggle.setAttribute(
    "aria-label",
    liveView
      ? "当前 LIVE 视图，点击切换到 TEST"
      : "当前 TEST 模式，点击切换到 LIVE",
  );
  $("#live-wallet-panel").hidden = !liveView;
  renderLiveWallet();
}

function liveStartAvailable() {
  return Boolean(
    ui.dashboard?.liveExecutionEnabled && liveAccountVisible() &&
    !["BLOCKED", "LOCKED", "ERROR"].includes(ui.wallet?.status)
  );
}

function redemptionApprovalMessage(wallet) {
  const approval = wallet?.redemptionApproval;
  if (!approval) return "";
  let message = typeof approval.errorMessage === "string" ? approval.errorMessage : "";
  if (!message && approval.status === "PENDING") {
    message = approval.networkError
      ? "网络结果暂未确认，请稍后继续核对赎回授权。"
      : "尚待链上确认，请稍后继续核对赎回授权。";
  } else if (!message && approval.status === "FAILED") {
    message = "赎回授权未完成，请核对后重试。";
  }
  if (typeof approval.pendingTxHash === "string" && /^0x[0-9a-fA-F]{64}$/.test(approval.pendingTxHash)) {
    message += ` 交易：${approval.pendingTxHash}`;
  }
  return message;
}

function renderLiveWallet() {
  if (ui.displayMode !== "LIVE") return;
  const wallet = ui.wallet;
  const secure = walletOriginSecure(window.location);
  const status = wallet?.status || "UNCONFIGURED";
  const labels = {
    UNCONFIGURED: "未连接", LOCKED: "已锁定", BLOCKED: "检查未通过",
    READY: "检查通过", PAUSED: "已暂停", RUNNING: "运行中", ERROR: "异常",
  };
  const state = $("#wallet-state");
  state.textContent = ui.walletLoading && !wallet ? "读取中" : ui.walletError && !wallet ? "读取失败" : labels[status] || "待确认";
  state.dataset.tone = ui.walletActionError || ui.walletError || ["BLOCKED", "ERROR"].includes(status) ? "negative" : ["READY", "PAUSED", "RUNNING"].includes(status) ? "positive" : "neutral";

  const messages = {
    UNCONFIGURED: "连接钱包后将检查账户。",
    LOCKED: "解锁后继续检查账户。",
    BLOCKED: "请按下方提示检查账户。",
    READY: "确认交易规则后可启用实盘。",
    PAUSED: "已暂停新买入。已有持仓仍可能卖出、止损或赎回。",
    RUNNING: "实盘正在运行。",
    ERROR: "实盘状态异常，请查看检查结果。",
  };
  const approvalMessage = redemptionApprovalMessage(wallet);
  const walletMessage = [ui.walletError || wallet?.error, ui.walletActionError ? `上次操作：${ui.walletActionError}` : ""].filter(Boolean).join(" ");
  $("#wallet-message").textContent = [walletMessage, approvalMessage].filter(Boolean).join(" ") || (ui.walletLoading && !wallet ? "正在读取钱包…" : messages[status] || "正在确认钱包状态…");
  $("#wallet-transport-warning").hidden = secure;

  const account = $("#wallet-account");
  account.hidden = !wallet?.configured;
  if (wallet?.configured) {
    const address = wallet.funder || wallet.publicAddress || "待确认";
    account.innerHTML = `<strong>Polymarket 账户</strong>${escapeHtml(address)}${wallet.signer && wallet.signer !== address ? `<br>签名钱包：${escapeHtml(wallet.signer)}` : ""}`;
  } else account.replaceChildren();

  $("#wallet-import-form").hidden = wallet?.configured !== false;
  $("#wallet-unlock-form").hidden = !wallet?.configured || wallet.unlocked;
  $("#wallet-actions").hidden = !wallet?.configured || !wallet.unlocked;
  $("#wallet-enable-step").hidden = !wallet?.configured || !wallet.unlocked || wallet.enabled;
  $("#wallet-refresh").disabled = ui.walletPending || ui.walletLoading;
  for (const control of document.querySelectorAll("#wallet-import-form input, #wallet-import-form button, #wallet-unlock-form input, #wallet-unlock-form button")) {
    control.disabled = !secure || ui.walletPending;
  }

  const checks = Array.isArray(wallet?.readiness?.checks) ? wallet.readiness.checks : [];
  $("#wallet-checks").innerHTML = checks.map((check) => {
    const checkStatus = ["pass", "blocked", "unknown"].includes(check.status) ? check.status : "unknown";
    return `<li data-status="${checkStatus}">${escapeHtml(check.message || check.id || "待检查")}</li>`;
  }).join("");
  $("#wallet-check").disabled = !secure || ui.walletPending || ui.walletLoading;
  const approve = $("#wallet-approve-redemption");
  const approvalAction = redemptionApprovalAction(wallet, {
    dashboardReady: Boolean(ui.dashboard), secure, pending: ui.walletPending, loading: ui.walletLoading,
  });
  approve.hidden = !approvalAction.visible;
  approve.disabled = approvalAction.disabled;
  approve.textContent = approvalAction.label;
  $("#wallet-rules-summary").textContent = ui.preferences
    ? `${budgetScopeLabel(ui.preferences.cyclePerMarket)}每轮 ${formatMoney(ui.preferences.orderAmount)} · 主动止损${ui.preferences.stopLossEnabled ? "开启" : "关闭"}`
    : "正在读取交易规则…";
  const ready = wallet?.readiness?.ready === true && status === "READY" && Boolean(ui.dashboard && ui.preferences);
  $("#wallet-confirm-rules").disabled = !secure || !ready || ui.walletPending || ui.configDirty;
  $("#wallet-enable").disabled = !secure || !ready || !$("#wallet-confirm-rules").checked || ui.walletPending || ui.configDirty;
  $("#wallet-backup-form").hidden = !wallet?.configured;
  $("#wallet-restore-form").hidden = wallet?.configured !== false;
  $("#wallet-remove-form").hidden = !wallet?.replaceable;
  for (const control of document.querySelectorAll("#wallet-transfer input, #wallet-transfer button")) {
    control.disabled = !secure || ui.walletPending;
  }
}

function refreshWalletDependentViews() {
  renderLiveWallet();
  drawCurve();
  if (ui.dashboard) {
    renderCashNote();
    renderPortfolio(ui.dashboard.portfolio, ui.dashboard.positions);
    renderPositions(ui.dashboard.positions);
  }
  renderRunControls();
}

function redemptionStatus(claim) {
  if (claim.state === "DEFERRED_SMALL") {
    const amount = claim.amount > 0 ? `${Number(claim.amount) / 1_000_000}U` : "低于 0.000001U";
    return `小额应收 ${amount}，暂缓赎回`;
  }
  if (claim.zero_payout_block && claim.state === "CREDITED") return "零回款已核销";
  if (claim.zero_payout_block && claim.state === "CONFIRMED") return "零回款已确认，等待核销";
  return ({
    IDENTIFIED: "已识别应收",
    SUBMITTED: "已提交赎回",
    CONFIRMED: "已确认，待入账",
    CREDITED: "已入账",
    RETRY: "等待重试",
    FAILED: "赎回失败，待核对",
  })[claim.state] || claim.state;
}

function renderCashNote() {
  const account = liveAccountVisible() ? ui.dashboard?.portfolio : null;
  $("#cash-note").textContent = account
    ? `可用 ${formatMoney(account.availableCash)} · 待成交订单占用 ${formatMoney(account.reservedCash)} · 待赎回 ${formatMoney(account.pendingRedemption)}${Number(account.failedRedemption) > 0 ? ` · 赎回失败待核对 ${formatMoney(account.failedRedemption)}` : ""}`
    : "账户未核对";
  $("#redemption-status").textContent = account
    ? (ui.dashboard?.redemptions || []).map(c => `${c.condition_id.slice(0, 10)}… ${redemptionStatus(c)}${c.error ? `：${c.error}` : ""}`).join(" · ")
    : "";
  $("#redemption-status").hidden = !$("#redemption-status").textContent;
}

async function loadLiveWallet() {
  if (ui.displayMode !== "LIVE" || ui.walletLoading || ui.walletPending) return;
  ui.walletLoading = true;
  const epoch = ui.walletEpoch;
  renderLiveWallet();
  try {
    const wallet = await api("/api/live/wallet");
    if (epoch !== ui.walletEpoch || ui.displayMode !== "LIVE") return;
    ui.wallet = wallet;
    ui.walletAt = Date.now();
    ui.walletError = null;
  } catch (error) {
    if (epoch !== ui.walletEpoch || ui.displayMode !== "LIVE") return;
    ui.walletAt = Date.now();
    ui.walletError = `钱包状态读取失败：${error.message}`;
  } finally {
    ui.walletLoading = false;
    if (ui.displayMode === "LIVE") refreshWalletDependentViews();
  }
}

function clearWalletSecrets() {
  for (const input of document.querySelectorAll("#live-wallet-panel [data-wallet-secret]")) input.value = "";
  for (const input of document.querySelectorAll("#wallet-mnemonic-fields input, #wallet-private-key")) input.type = "password";
  $("#wallet-reveal").setAttribute("aria-pressed", "false");
  $("#wallet-reveal").textContent = "显示输入";
}

async function postLiveWallet(action, payload, button, pendingLabel, successMessage) {
  if (ui.walletPending || ui.displayMode !== "LIVE") return;
  if (!walletOriginSecure(window.location)) { showMessage("请先通过 HTTPS 打开此页面", true); return; }
  ui.walletPending = true;
  ui.walletEpoch += 1;
  setButtonPending(button, true, pendingLabel);
  refreshWalletDependentViews();
  let failed = false;
  try {
    const wallet = await api(`/api/live/wallet/${action}`, {
      method: "POST", body: JSON.stringify(payload), signal: AbortSignal.timeout(WALLET_ACTION_TIMEOUT_MS),
    });
    ui.wallet = wallet;
    ui.walletAt = Date.now();
    ui.walletError = null;
    ui.walletActionError = null;
    recordMutation();
    const approvalMessage = action === "approve-redemption" ? redemptionApprovalMessage(wallet) : "";
    showMessage(approvalMessage || successMessage, Boolean(approvalMessage && (wallet.redemptionApproval?.errorMessage || wallet.redemptionApproval?.networkError || wallet.redemptionApproval?.status === "FAILED")));
    await loadDashboard();
  } catch (error) {
    failed = true;
    const uncertain = error.name === "TimeoutError" || error.name === "AbortError";
    ui.walletActionError = uncertain ? "操作结果暂未确认，请稍后刷新状态" : error.message;
    showMessage(ui.walletActionError, true);
  } finally {
    clearWalletSecrets();
    ui.walletPending = false;
    setButtonPending(button, false);
    refreshWalletDependentViews();
    if (failed) void loadLiveWallet();
  }
}

function setupMnemonicFields() {
  $("#wallet-mnemonic-fields").innerHTML = Array.from({length: 12}, (_, index) =>
    `<label><span>${index + 1}</span><input type="password" data-wallet-word data-wallet-secret aria-label="助记词第 ${index + 1} 个词" autocomplete="off" autocapitalize="none" spellcheck="false" /></label>`
  ).join("");
}

function updateWalletKind() {
  const mnemonic = document.querySelector('input[name="wallet-kind"]:checked')?.value !== "private_key";
  $("#wallet-mnemonic-view").hidden = !mnemonic;
  $("#wallet-key-view").hidden = mnemonic;
  for (const input of document.querySelectorAll("#wallet-mnemonic-fields input, #wallet-private-key")) input.value = "";
}

setupMnemonicFields();
for (const radio of document.querySelectorAll('input[name="wallet-kind"]')) radio.addEventListener("change", updateWalletKind);
$("#wallet-mnemonic-fields").addEventListener("paste", (event) => {
  const input = event.target.closest("[data-wallet-word]");
  if (!input) return;
  const words = event.clipboardData?.getData("text")?.trim().split(/\s+/).filter(Boolean) || [];
  if (words.length < 2) return;
  event.preventDefault();
  const fields = [...document.querySelectorAll("[data-wallet-word]")];
  const start = fields.indexOf(input);
  if (words.length > fields.length - start) { showMessage("粘贴的词数超过剩余输入框", true); return; }
  words.forEach((word, offset) => { fields[start + offset].value = word; });
  fields[Math.min(fields.length - 1, start + words.length)]?.focus();
});
$("#wallet-reveal").addEventListener("click", () => {
  const reveal = $("#wallet-reveal").getAttribute("aria-pressed") !== "true";
  for (const input of document.querySelectorAll("#wallet-mnemonic-fields input, #wallet-private-key")) input.type = reveal ? "text" : "password";
  $("#wallet-reveal").setAttribute("aria-pressed", String(reveal));
  $("#wallet-reveal").textContent = reveal ? "隐藏输入" : "显示输入";
});
$("#wallet-import-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (ui.walletPending) return;
  const kind = document.querySelector('input[name="wallet-kind"]:checked')?.value || "mnemonic";
  const words = [...document.querySelectorAll("[data-wallet-word]")].map((input) => input.value.trim());
  const secret = kind === "mnemonic" ? words.join(" ") : $("#wallet-private-key").value.trim();
  if (kind === "mnemonic" && words.some((word) => !word || /\s/.test(word))) { showMessage("请按顺序填满 12 个助记词", true); return; }
  if (!secret) { showMessage("请填写钱包私钥", true); return; }
  const publicAddress = $("#wallet-public-address").value.trim();
  if (publicAddress && !/^0x[0-9a-fA-F]{40}$/.test(publicAddress)) { showMessage("请填写 Polymarket 页面显示的 0x 钱包地址", true); return; }
  const accountIndex = Number($("#wallet-account-index").value);
  if (!Number.isSafeInteger(accountIndex) || accountIndex < 0) { showMessage("钱包账户序号应为非负整数", true); return; }
  const vaultPassword = $("#wallet-vault-password").value;
  if (vaultPassword !== $("#wallet-vault-confirm").value) { showMessage("两次解锁密码不一致", true); return; }
  void postLiveWallet("import", {
    kind, secret, mnemonicPassphrase: $("#wallet-mnemonic-passphrase").value,
    accountIndex, publicAddress, vaultPassword,
  }, $("#wallet-import"), "连接中", "钱包已保存，请核对检查结果");
});
$("#wallet-unlock-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (ui.walletPending) return;
  void postLiveWallet("unlock", {vaultPassword: $("#wallet-unlock-password").value}, $("#wallet-unlock"), "解锁中", "钱包已解锁");
});
$("#wallet-check").addEventListener("click", () => {
  void postLiveWallet("check", {}, $("#wallet-check"), "检查中", "账户检查已更新");
});
$("#wallet-approve-redemption").addEventListener("click", async () => {
  if (redemptionApprovalAction(ui.wallet, {
    dashboardReady: Boolean(ui.dashboard), secure: walletOriginSecure(window.location),
    pending: ui.walletPending, loading: ui.walletLoading,
  }).disabled) return;
  if (!window.confirm("确认在 Polygon 上签名并支付 gas，授权当前钱包赎回本程序的 CTF 持仓？")) return;
  await postLiveWallet("approve-redemption", {confirmation: "APPROVE REDEMPTION"},
    $("#wallet-approve-redemption"), "处理中", "赎回授权状态已更新");
  void loadLiveWallet();
});
$("#wallet-refresh").addEventListener("click", () => { void loadLiveWallet(); });
$("#wallet-confirm-rules").addEventListener("change", renderLiveWallet);
$("#wallet-open-config").addEventListener("click", () => {
  setConfigOpen(true);
  $("#config-panel").scrollIntoView({behavior: "smooth", block: "start"});
});
$("#wallet-enable").addEventListener("click", () => {
  if (!ui.wallet?.readiness?.ready || !$("#wallet-confirm-rules").checked || ui.walletPending || ui.configDirty) return;
  const address = ui.wallet.funder || "当前钱包";
  if (!window.confirm(`确认启用 ${address} 的实盘交易？启用后将停止 TEST 后台。LIVE 暂停新买入，已有持仓仍可能卖出、止损或赎回。点击右上角 ▶ 才会开始新增买入。`)) return;
  void postLiveWallet("enable", {confirmation: "ENABLE LIVE"}, $("#wallet-enable"), "启用中", "实盘已启用，暂停新买入。已有持仓仍按规则处理。");
});

$("#wallet-backup-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (ui.walletPending || ui.displayMode !== "LIVE" || !walletOriginSecure(window.location)) return;
  ui.walletPending = true;
  const button = $("#wallet-backup");
  setButtonPending(button, true, "打包中");
  renderLiveWallet();
  try {
    const saveHandle = typeof window.showSaveFilePicker === "function"
      ? await window.showSaveFilePicker({
        suggestedName: "pm-nautilus-live.pmnb",
        types: [{description: "加密备份", accept: {"application/octet-stream": [".pmnb"]}}],
      })
      : null;
    const response = await fetch("/api/live/wallet/backup", {
      method: "POST",
      headers: {"content-type": "application/json", "x-pm-csrf": csrfToken},
      body: JSON.stringify({vaultPassword: $("#wallet-backup-password").value}),
      signal: AbortSignal.timeout(BACKUP_ACTION_TIMEOUT_MS),
    });
    csrfToken = response.headers.get("x-pm-csrf") || csrfToken;
    if (!response.ok) {
      const error = await response.json();
      throw new Error(error.error || `备份失败（${response.status}）`);
    }
    const type = response.headers.get("content-type")?.split(";")[0].trim().toLowerCase();
    if (type !== "application/octet-stream" || response.status === 206 || response.headers.get("content-length") === "0") {
      throw new Error("未收到完整的备份文件，请核对服务器状态。");
    }
    if (saveHandle && response.body) {
      const writable = await saveHandle.createWritable();
      await response.body.pipeTo(writable);
    } else {
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = "pm-nautilus-live.pmnb";
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
    }
    showMessage("加密备份已下载，请妥善保存");
  } catch (error) {
    if (error.name !== "AbortError") showMessage(error.message || "备份失败", true);
  } finally {
    clearWalletSecrets();
    ui.walletPending = false;
    setButtonPending(button, false);
    renderLiveWallet();
  }
});

$("#wallet-restore-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (ui.walletPending || ui.displayMode !== "LIVE" || !walletOriginSecure(window.location)) return;
  const file = $("#wallet-restore-file").files[0];
  if (!file || file.size > MAX_BACKUP_UPLOAD_BYTES) { showMessage("请选择有效的加密备份文件", true); return; }
  if (!window.confirm("只会恢复到空白 LIVE 账本。确认从这份备份恢复钱包和真实交易记录？")) return;
  ui.walletPending = true;
  ui.walletEpoch += 1;
  const button = $("#wallet-restore");
  setButtonPending(button, true, "恢复中");
  renderLiveWallet();
  let failed = false;
  try {
    const passwordBytes = new TextEncoder().encode($("#wallet-restore-password").value);
    if (passwordBytes.length < 12 || passwordBytes.length > 16_384) throw new Error("备份密码格式无效");
    const length = Uint8Array.of(passwordBytes.length >> 8, passwordBytes.length & 255);
    const response = await fetch("/api/live/wallet/restore", {
      method: "POST",
      headers: {"content-type": "application/octet-stream", "x-pm-csrf": csrfToken},
      body: new Blob([length, passwordBytes, file], {type: "application/octet-stream"}),
      signal: AbortSignal.timeout(BACKUP_ACTION_TIMEOUT_MS),
    });
    csrfToken = response.headers.get("x-pm-csrf") || csrfToken;
    const wallet = await response.json();
    if (!response.ok) throw new Error(wallet?.error || `恢复失败（${response.status}）`);
    if (!validApiResult("/api/live/wallet/restore", wallet)) throw new Error("恢复结果未确认，请刷新钱包状态");
    ui.wallet = wallet;
    ui.walletAt = Date.now();
    ui.walletError = null;
    ui.walletActionError = null;
    recordMutation();
    showMessage("备份已恢复。请解锁并检查账户，再决定是否启用实盘");
    await loadDashboard();
  } catch (error) {
    failed = true;
    ui.walletActionError = error.name === "TimeoutError" ? "恢复结果暂未确认，请刷新钱包状态" : error.message;
    showMessage(ui.walletActionError, true);
  } finally {
    clearWalletSecrets();
    $("#wallet-restore-file").value = "";
    ui.walletPending = false;
    setButtonPending(button, false);
    refreshWalletDependentViews();
    if (failed) void loadLiveWallet();
  }
});

$("#wallet-remove-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!ui.wallet?.replaceable || ui.walletPending) return;
  if (!window.confirm("确认清除本服务器保存的空白实盘钱包？之后需要重新输入钱包信息。")) return;
  void postLiveWallet("remove", {
    vaultPassword: $("#wallet-remove-password").value,
    confirmation: "REPLACE EMPTY WALLET",
  }, $("#wallet-remove"), "清除中", "空白钱包已清除，可以重新输入");
});

function renderRunControls() {
  const running = ui.strategyStatus === "RUNNING";
  const paused = ui.strategyStatus === "PAUSED";
  const liveView = ui.displayMode === "LIVE";
  const suspended = testExecutionSuspended();
  const readOnly = testAccountReadOnly();
  const readOnlyNotice = readOnly ? `此账户只读，仅开放 TEST ${ui.dashboard.activeTestAccountId}` : "";
  const restorable = testBackgroundRestorable();
  const runToggle = $("#run-toggle");
  if (!runToggle.classList.contains("is-pending")) {
    runToggle.textContent = restorable ? "↺" : running ? "Ⅱ" : "▶";
  }
  const storageBlocked = ui.dashboard?.storage?.canOpen === false;
  runToggle.disabled = readOnly || suspended && !restorable || !ui.dashboard || !ui.dashboardAt || Boolean(ui.dashboardError) || Boolean(ui.viewResponseError) || ui.controlPending || (!running && storageBlocked) || (liveView && !running && (!liveStartAvailable() || ui.walletPending));
  runToggle.title = readOnlyNotice || (restorable ? "恢复TEST后台（保持暂停）" : suspended ? testSuspendedNotice() : !running && storageBlocked ? "存储保护中，暂不能开始新增买入" : runToggle.disabled && liveView ? "请先在下方连接、检查并启用实盘钱包" : "");
  runToggle.setAttribute(
    "aria-label",
    readOnly ? readOnlyNotice : restorable ? "恢复TEST后台（保持暂停）" : suspended ? `${accountLabel()}后台已停用，仅供查看` : liveView && !running && !liveStartAvailable()
      ? "请先连接、检查并启用实盘钱包"
      : running
        ? `暂停 ${accountLabel()} 自动买入`
        : `开始 ${accountLabel()} 自动交易`,
  );

  const capital = $("#initial-capital");
  const capitalEditable = ui.dashboard?.capitalEditable === true;
  capital.disabled = readOnly || suspended || !capitalEditable;
  capital.title = readOnly ? readOnlyNotice : suspended ? "TEST后台已停用，资金与设置仅供查看" : capitalEditable
    ? ""
    : liveView
      ? "实盘余额自动同步，仅供查看"
    : running
      ? "修改总模拟资金前请先暂停TEST"
      : "仅暂停且无交易记录时可改。有记录须先重置 TEST";
  const reset = $("#reset-test");
  reset.disabled = readOnly || suspended || !paused || ui.controlPending || liveView || Boolean(ui.viewResponseError);
  $("#capital-label").textContent = liveView ? "实际账户余额（只读）" : "总模拟资金";
  $("#settings-mode").textContent = `${accountLabel()} 设置${readOnly ? "（只读）" : ""}`;
  if (!reset.classList.contains("is-pending")) reset.textContent = ui.displayMode === "TEST" ? `重置账户 ${ui.testAccountId}` : "重置TEST";
  reset.title = readOnlyNotice || (suspended ? testSuspendedNotice() : paused ? "" : "重置前必须先暂停TEST");
  $("#config-toggle").disabled = !ui.dashboard || Boolean(ui.viewResponseError);
  $("#save-config").disabled = readOnly || suspended || !ui.dashboard || !ui.preferences || ui.controlPending || Boolean(ui.viewResponseError);
  $("#sort-toggle").disabled = readOnly || suspended || !ui.dashboard || !ui.preferences || ui.controlPending || Boolean(ui.viewResponseError);
  for (const fieldset of document.querySelectorAll("#config-form fieldset")) fieldset.disabled = readOnly;
}

function renderPositions(positions = []) {
  const snapshot = ui.positionSnapshot;
  if (!liveAccountVisible() || snapshot && (snapshot.mode !== ui.displayMode || snapshot.accountId !== (ui.displayMode === "TEST" ? ui.testAccountId : null) || snapshot.generation !== ui.dashboard?.generation)) ui.positionSnapshot = null;
  const partial = ["summary", "market"].includes(ui.dashboard?.details);
  if (partial && (!Number.isSafeInteger(ui.dashboard.positionCount) || ui.dashboard.positionCount <= 0)) ui.positionSnapshot = null;
  const retained = partial && ui.positionSnapshot?.positions.length > 0 && ui.dashboard?.generation &&
    ui.positionSnapshot.generation === ui.dashboard.generation &&
    Number.isSafeInteger(ui.dashboard.positionCount) && ui.dashboard.positionCount > 0;
  $("#position-refresh-note").hidden = !retained;
  $("#position-refresh-note").textContent = retained ? "更新中，暂显示上次持仓明细。" : "";
  if (retained) positions = ui.positionSnapshot.positions;
  if (!ui.dashboard || partial && !retained) {
    const count = ui.dashboard?.positionCount;
    $("#tab-position-count").textContent = ui.dashboard?.executionMode === ui.displayMode &&
      liveAccountVisible() && Number.isSafeInteger(count) && count >= 0
      ? formatCount(count)
      : "—";
    $("#position-count").textContent = "读取中";
    $("#position-list-controls").hidden = true;
    setMarkupIfChanged($("#positions"), '<p class="empty-state">正在读取持仓…</p>');
    return;
  }
  if (!liveAccountVisible()) {
    $("#tab-position-count").textContent = "—";
    $("#position-count").textContent = "未核对";
    $("#position-list-controls").hidden = true;
    const message = ui.wallet?.configured ? "钱包锁定或实盘未就绪，持仓未核对" : "钱包未连接，持仓未核对";
    const markup = `<p class="empty-state">${message}</p>`;
    setMarkupIfChanged($("#positions"), markup);
    return;
  }
  if (!partial) ui.positionSnapshot = ui.dashboard.generation
    ? {mode: ui.displayMode, accountId: ui.displayMode === "TEST" ? ui.testAccountId : null, generation: ui.dashboard.generation, positions: [...positions]}
    : null;
  const current = currentPositions(positions);
  const totalCount = ui.dashboard?.positionCount ?? current.length;
  if (totalCount <= POSITION_PREVIEW_LIMIT) ui.positionsExpanded = false;
  const visible = ui.positionsExpanded
    ? current
    : current.slice(0, POSITION_PREVIEW_LIMIT);
  $("#tab-position-count").textContent = formatCount(totalCount);
  const unvaluedCount = ui.dashboard?.unvaluedPositionCount ?? ui.dashboard?.portfolio?.unvaluedPositionCount ?? 0;
  const residualCount = ui.dashboard?.portfolio?.residualCount ?? 0;
  const residualNote = residualCount ? ` · 尾仓 ${formatCount(residualCount)} 笔，剩余成本 ${ui.dashboard.portfolio.residualCost}U` : "";
  $("#position-count").textContent = `${formatCount(totalCount)}单${unvaluedCount ? ` · ${formatCount(unvaluedCount)}笔暂无报价` : ""}${residualNote}`;
  const controls = $("#position-list-controls");
  const toggle = $("#toggle-positions");
  controls.hidden = totalCount <= POSITION_PREVIEW_LIMIT;
  $("#position-display-count").textContent =
    `已显示 ${formatCount(visible.length)} / ${formatCount(totalCount)}`;
  toggle.textContent = ui.positionsExpanded
    ? "收起"
    : `查看其余 ${formatCount(totalCount - POSITION_PREVIEW_LIMIT)} 笔`;
  toggle.setAttribute("aria-expanded", String(ui.positionsExpanded));
  if (!panelVisible(ui.activeTab, "positions")) return;
  const openIds = new Set([...$("#positions").querySelectorAll("details[data-token][open]")].map(x => x.dataset.token));
  const strategyOpenIds = new Set([...$("#positions").querySelectorAll("details[data-token]")].filter(row => row.querySelector(".strategy-detail")?.open).map(row => row.dataset.token));
  const positionMarkup = visible.length
    ? visible
        .map((position, index) => {
          const residual = position.belowSellMinimumAfterExit;
          const groupTitle = residual && !visible[index - 1]?.belowSellMinimumAfterExit ? '<h3 class="position-title">已卖出后的尾仓</h3>' : "";
          const progress = Number(position.progressPercent);
          const progressText = Number.isFinite(progress) ? `${progress.toFixed(1)}%` : "待更新";
          const targets = Array.isArray(position.targetSellPrices)
            ? position.targetSellPrices
            : position.targetSellPrice === null
              ? []
              : [position.targetSellPrice];
          const targetLabel = targets.length > 1
            ? `${formatCents(targets[0])} 起 · ${targets.length}档`
            : formatCents(position.targetSellPrice);
          const currentSellPrice = formatCurrentSellPrice(position);
          const unpriced = positionUnpriced(position);
          const availability = position.marketAvailability;
          const unavailableNote = testExecutionSuspended()
            ? `<p class="field-note">${testSuspendedNotice()}</p>`
            : position.currentSellPriceStatus === "UNAVAILABLE"
            ? `<p class="field-note market-unavailable">${availability?.reason === "archived" ? "市场已归档" : "市场已停用"}，处置安排待核查。按成本暂计，浮盈亏记 0。${availability?.since ? ` 确认于 ${escapeHtml(formatDate(availability.since))}。` : ""}</p>`
            : unpriced ? '<p class="field-note">暂无报价，按剩余成本暂计，浮盈亏记 0。</p>' : "";
          const estimatedPnl = unpriced ? "0" : "estimatedUnrealizedPnl" in position ? position.estimatedUnrealizedPnl : position.unrealizedPnl;
          const positionPnl = `${formatMoney(estimatedPnl, true)}${unpriced ? "（暂计）" : ""}`;
          const positionPnlTone = unpriced ? "neutral" : Number(estimatedPnl) > 0 ? "positive" : Number(estimatedPnl) < 0 ? "negative" : "neutral";
          const cycleStatus = position.currentSellPriceStatus === "UNAVAILABLE" ? "交易不可用 · 处置待核查" : ({
            ACCUMULATING: "仍可累计",
            EXITING: "退出阶段",
            STOP_ARMED: "止损确认中",
            STOP_EXITING: "止损退出中",
            LEGACY_CONFLICT: "旧仓冲突·只减仓",
          }[position.cycleStatus] || "周期状态待确认");
          const stopLossSummary = position.stopLossThreshold === null
            ? ""
            : `<span>止损线 <strong>${formatCents(position.stopLossThreshold)} (${escapeHtml(position.stopLossMultiplier)}×)</strong></span>`;
          const marketLink = position.marketUrl ? `<a class="detail-market-link" href="${escapeHtml(position.marketUrl)}" target="_blank" rel="noreferrer">查看市场 ↗</a>` : "";
          const activeExit = ["STOP_ARMED", "STOP_EXITING", "LEGACY_CONFLICT"].includes(position.cycleStatus)
            ? `<span class="position-action-state">${escapeHtml(cycleStatus)}</span>` : "";
          return `${groupTitle}<details class="position-row${unpriced ? " is-unpriced" : ""}" data-token="${escapeHtml(position.tokenId)}" ${openIds.has(position.tokenId) ? "open" : ""}>
            <summary class="position-summary"><div class="market-copy"><span class="position-title">${escapeHtml(position.marketQuestion || position.eventTitle)}</span><span class="position-sub"><span class="direction-label" data-side="${escapeHtml(position.direction)}">${escapeHtml(position.direction)}</span><span class="position-average" title="均价 ${formatCents(position.averageBuyPrice)}"><span>均价 </span>${formatCents(position.averageBuyPrice)}</span>${activeExit}</span></div><div class="position-price" data-residual="${Boolean(residual)}"><span class="price-caption">${residual ? "剩余份额" : "最高买价"}</span><strong>${residual ? escapeHtml(position.quantity) : currentSellPrice}</strong></div></summary>
            <div class="position-detail">
              ${unavailableNote}
              <div class="position-metrics cycle-summary"><span>持仓数量 <strong>${residual ? escapeHtml(position.quantity) : formatQuantity(position.quantity)}</strong></span><span>剩余成本 <strong>${residual ? `${escapeHtml(position.remainingCost)}U` : formatMoney(position.remainingCost)}</strong></span><span>浮盈亏 <strong data-tone="${positionPnlTone}">${positionPnl}</strong></span><span>目标卖价 <strong>${targetLabel}</strong></span></div>
              <div class="detail-actions">${marketLink}<details class="strategy-detail" ${strategyOpenIds.has(position.tokenId) ? "open" : ""}><summary>策略详情</summary>
                <div class="cycle-summary"><span>买盘覆盖份额及估值 <strong>${residual ? "低于最小卖单份额" : unpriced ? "暂无报价" : `${formatQuantity(position.executableSellQuantity)} · ${formatMoney(position.executableSellValue)}`}</strong></span><span>各档目标 <strong>${targets.map(formatCents).join("、") || "—"}</strong></span><span>本轮状态 <strong>${escapeHtml(cycleStatus)}</strong></span><span>冻结预算 <strong>${position.cycleBudget == null ? "—" : formatMoney(position.cycleBudget)}</strong></span><span>本轮已用 <strong>${formatMoney(position.cycleSpent)}</strong></span>${stopLossSummary}</div>
                <div class="progress-heading"><span>市场进度</span><strong>${progressText}</strong></div>${progressMarkup(position.progressPercent, "市场进度")}
              </details></div>
            </div>
          </details>`;
        })
        .join("")
    : '<p class="empty-state">暂无持仓</p>';
  // Keep focused/open details stable on unchanged 500ms refreshes.
  if ($("#positions").dataset.markup !== positionMarkup) {
    const active = document.activeElement;
    const focused = active?.closest("details[data-token]")?.dataset.token;
    const focusTarget = active?.closest(".strategy-detail") ? ".strategy-detail > summary" : active?.closest("a") ? ".detail-market-link" : "summary";
    setMarkupIfChanged($("#positions"), positionMarkup);
    if (focused) [...$("#positions").querySelectorAll("details[data-token]")].find(row => row.dataset.token === focused)?.querySelector(focusTarget)?.focus({preventScroll:true});
  }
}

function renderTradeRecords() {
  if (ui.recordView && !sameAccount(ui.recordView)) clearTradeRecordView();
  const content = $("#trade-records-content");
  const count = $("#trade-records-count");
  $("#more-records").hidden = ui.tradeRecords.length >= ui.tradeRecordTotalCount;
  $("#more-records").disabled = ui.tradeRecordsLoading;
  content.hidden = !ui.tradeRecordsExpanded;
  const locked = ui.displayMode === "LIVE" && (ui.tradeRecordsLocked || ui.dashboard?.positionsAvailable === false);
  count.textContent = locked
    ? "已锁定"
    : ui.tradeRecordsLoading && !ui.tradeRecordsLoaded
    ? "读取中"
    : ui.tradeRecordsLoaded
      ? `${formatCount(ui.tradeRecordTotalCount)} 条${ui.recordChangesCursor ? " · 同步中" : ""}`
      : ui.tradeRecordsError ? "更新失败" : "读取中";
  if (!ui.tradeRecordsExpanded || !panelVisible(ui.activeTab, "records")) return;

  if (locked) {
    ui.tradeRecordsRendered = null;
    setMarkupIfChanged($("#trade-records"), '<p class="empty-state">LIVE 已锁定，交易历史暂不可读</p>');
    return;
  }
  if (!ui.dashboard && !ui.tradeRecordsLoaded) {
    ui.tradeRecordsRendered = null;
    setMarkupIfChanged($("#trade-records"), '<p class="empty-state">正在读取交易记录…</p>');
    return;
  }

  if (ui.tradeRecordsLoading && !ui.tradeRecordsLoaded) {
    ui.tradeRecordsRendered = null;
    setMarkupIfChanged($("#trade-records"), '<p class="empty-state">正在读取交易记录…</p>');
    return;
  }
  if (ui.tradeRecordsError !== null && !ui.tradeRecordsLoaded) {
    ui.tradeRecordsRendered = null;
    setMarkupIfChanged($("#trade-records"), `<p class="empty-state trade-record-error">交易记录加载失败：${escapeHtml(ui.tradeRecordsError)}</p>`);
    return;
  }
  if (ui.tradeRecordsRendered === ui.tradeRecords) return;
  const openIds = new Set([...$("#trade-records").querySelectorAll("details[data-record-detail][open]")].map(row => row.dataset.recordDetail));
  const active = document.activeElement;
  const focused = active?.closest(".trade-record-row")?.dataset.record;
  const focusTarget = active?.closest("a") ? ".trade-record-copy .market-link" : ".record-details > summary";
  setMarkupIfChanged($("#trade-records"), ui.tradeRecords.length
    ? ui.tradeRecords.map(record => tradeRecordMarkup(record,openIds.has(String(record.id)))).join("")
    : '<p class="empty-state">暂无交易记录</p>');
  if (focused) [...$("#trade-records").querySelectorAll(".trade-record-row")].find(row=>row.dataset.record===focused)?.querySelector(focusTarget)?.focus({preventScroll:true});
  ui.tradeRecordsRendered = ui.tradeRecords;
}

function tradeRecordMarkup(record, open = false) {
  const typeLabel = {
    OPEN: "开仓",
    ADD: "加仓",
    PARTIAL_CLOSE: "部分平仓",
    CLOSE: "已平仓",
    SETTLEMENT: "已结算",
  }[record.type] || "交易";
  const eventTitle = record.eventTitle && record.eventTitle !== record.marketQuestion
    ? `<span class="event-title">${escapeHtml(record.eventTitle)}</span>`
    : "";
  const direction = record.direction
    ? `<span class="trade-record-direction" data-side="${escapeHtml(record.direction)}">${escapeHtml(record.direction)}</span>`
    : "";
  const price = record.price === null
    ? ""
    : `<span>价格 <strong>${formatCents(record.price)}</strong></span>`;
  const quantity = record.quantity === null
    ? ""
    : `<span>数量 <strong>${formatQuantity(record.quantity)}</strong></span>`;
  const amountLabel = record.type === "SETTLEMENT"
    ? "结算"
    : record.type === "OPEN" || record.type === "ADD"
      ? "投入"
      : "回款";
  const amount = `<span>${amountLabel} <strong>${formatMoney(record.amount)}</strong></span>`;
  const realizedPnl = record.realizedPnl === null
    ? ""
    : `<span>已实现 <strong data-tone="${Number(record.realizedPnl) > 0 ? "positive" : Number(record.realizedPnl) < 0 ? "negative" : "neutral"}">${formatMoney(record.realizedPnl, true)}</strong></span>`;
  const settlementResult = record.type === "SETTLEMENT" && record.winningOutcome
    ? `<span>结果 <strong>${escapeHtml(record.winningOutcome)}</strong></span>`
    : "";
  return `<article class="trade-record-row" data-record="${escapeHtml(record.id)}">
    <div class="trade-record-main">
      <span class="trade-record-kind trade-record-kind-${escapeHtml(record.type.toLowerCase())}">${escapeHtml(typeLabel)}</span>
      <div class="trade-record-copy">${marketTitleMarkup(record)}</div>
      <time datetime="${escapeHtml(record.occurredAt)}">${formatDate(record.occurredAt)}</time>
    </div>
    <div class="trade-record-meta">${direction}${amount}${realizedPnl}</div>
    <details class="record-details" data-record-detail="${escapeHtml(record.id)}" ${open ? "open" : ""}><summary>成交明细</summary><div class="trade-record-meta">${price}${quantity}${settlementResult}</div>${eventTitle}</details>
  </article>`;
}

async function loadTradeRecords({ silent = false, more = false } = {}) {
  if (ui.tradeRecordsLoading || ui.viewResponseError) return;
  const target = viewContext();
  const request = ++ui.recordRequest;
  ui.tradeRecordsLoading = true;
  ui.tradeRecordsError = null;
  renderTradeRecords();
  try {
    const cursor = more ? ui.recordCursor : null;
    const since = !more ? ui.recordHead : null;
    const changesCursor = !more ? ui.recordChangesCursor : null;
    const query = `limit=20&paged=true&changes_paged=true${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}${since ? `&since=${encodeURIComponent(since)}` : ""}${changesCursor ? `&changes_cursor=${encodeURIComponent(changesCursor)}` : ""}`;
    const response = await api(`/api/test/trade-records?${query}`, {}, target);
    if (!sameView(target) || request !== ui.recordRequest || !acceptViewResponse(response, target)) return;
    if (response.generation && ui.dashboard?.generation && response.generation !== ui.dashboard.generation) return;
    const rows = Array.isArray(response.records) ? response.records : [];
    if (ui.recordGeneration !== response.generation) {
      ui.tradeRecords = []; ui.recordCursor = null; ui.recordHead = null;
      ui.recordChangesCursor = null; ui.recordChangesFirstSeq = null;
    }
    const existing = new Map(ui.tradeRecords.map(row => [row.id, row]));
    // Keep the original insertion boundary for the entire catch-up round. The
    // latest normal page must not hide intermediate new orders in later batches.
    const firstSeq = ui.recordChangesFirstSeq ?? ui.tradeRecords[0]?.firstSeq ?? Number.POSITIVE_INFINITY;
    for (const row of response.changes ?? []) {
      if (existing.has(row.id) || row.firstSeq > firstSeq) existing.set(row.id, row);
    }
    for (const row of rows) existing.set(row.id, row);
    ui.tradeRecords = [...existing.values()].sort((a, b) => b.firstSeq - a.firstSeq);
    ui.recordGeneration = response.generation;
    ui.recordView = target;
    if (more || !ui.recordCursor) ui.recordCursor = response.nextCursor ?? null;
    if (!more) {
      ui.recordChangesCursor = response.nextChangesCursor ?? null;
      ui.recordChangesFirstSeq = ui.recordChangesCursor ? firstSeq : null;
      if (!ui.recordChangesCursor) ui.recordHead = response.changesHead ?? response.head ?? null;
    }
    ui.tradeRecordTotalCount = Number(response.totalCount) || 0;
    ui.tradeRecordsLocked = response.locked === true;
    ui.tradeRecordsLoaded = true;
    ui.tradeRecordsLoadedAt = Date.now();
  } catch (error) {
    if (!sameView(target) || request !== ui.recordRequest) return;
    ui.tradeRecordsError = error.message;
    if (error.message.includes("游标已失效")) { clearTradeRecordView(); renderTradeRecords(); renderStatus(); }
    if (!silent) showMessage(`交易记录加载失败：${error.message}`, true);
  } finally {
    if (request === ui.recordRequest) ui.tradeRecordsLoading = false;
    if (request === ui.recordRequest && sameView(target)) { renderTradeRecords(); renderStatus(); }
  }
}

function formatCurrentSellPrice(position) {
  if (position.currentSellPriceStatus === "READY") {
    return formatCents(position.currentSellPrice);
  }
  return escapeHtml({
    NO_BID: "暂无买盘",
    UNAVAILABLE: position.marketAvailability?.reason === "archived" ? "已归档 · 报价不可用" : "已停用 · 报价不可用",
    NOT_READY: "行情未就绪",
    RECONNECTING: "行情重连中",
    DISCONNECTED: "行情已断开",
  }[position.currentSellPriceStatus] || "行情未就绪");
}

function renderCandidates() {
  if (!responseForView(ui.dashboard) || ui.dashboard.executionMode !== ui.displayMode || ["summary", "positions"].includes(ui.dashboard.details)) {
    $("#candidate-count").textContent = "读取中";
    $("#display-count").textContent = "";
    $("#load-more").disabled = true;
    setMarkupIfChanged($("#candidates"), '<p class="empty-state">正在读取市场状态…</p>');
    return;
  }
  const visible = ui.events;
  $("#candidate-count").textContent = ui.staleCandidateCount > 0
    ? `已选 ${formatCount(ui.candidateCount)} · 待评估 ${formatCount(ui.staleCandidateCount)}`
    : `已选 ${formatCount(ui.candidateCount)} · 监控 ${formatCount(ui.displayCandidateCount)}`;
  $("#display-count").textContent = `已显示 ${formatCount(visible.length)} / ${formatCount(ui.displayCandidateCount)}`;
  const loadMore = $("#load-more");
  const allVisible = visible.length >= ui.displayCandidateCount;
  loadMore.disabled = allVisible;
  loadMore.textContent = allVisible ? "已全部显示" : "再显示 20 个";
  if (!panelVisible(ui.activeTab, "market")) return;

  const openIds = new Set([...$("#candidates").querySelectorAll("details[data-event][open]")].map(row => row.dataset.event));
  const candidateMarkup = visible.length
    ? visible
        .map((event) => {
          const candidate = event.winner || event.representative || {};
          const progress = Number(event.progressPercent);
          const progressText = Number.isFinite(progress) ? `${progress.toFixed(1)}%` : "待更新";
          const labels = Array.isArray(candidate.categoryLabels)
            ? candidate.categoryLabels.slice(0, 2)
            : candidate.category
              ? [candidate.category]
              : [];
          const category = labels
            .map((label) => `<span class="meta-pill">${escapeHtml(label)}</span>`)
            .join("");
          const statusText = {
            READY: event.locked ? "本轮已锁定" : "已选中",
            INCOMPLETE: event.pendingReason === "AWAITING_FULL_BOOKS" ? "盘口未齐" : "等待评估",
            NO_WINNER: event.locked ? "本轮已锁定·等待退出" : "暂无合格结果",
            LEGACY_CONFLICT: "旧仓冲突·仅退出",
          }[event.status] || "等待评估";
          const outcomeChips = (event.outcomes || [])
            .slice(0, 4)
            .map((outcome) => `<span class="outcome-chip${outcome.isWinner ? " is-winner" : ""}">${escapeHtml(`${outcome.marketQuestion || "结果"} · ${outcome.direction || "—"}`)}</span>`)
            .join("");
          const remainingOutcomeCount = Math.max(0, Number(event.tokenCount || 0) - 4);
          const eventTitle = escapeHtml(event.eventTitle || candidate.eventTitle || "未命名事件");
          const eventLink = event.marketUrl
            ? `<a class="market-link" href="${escapeHtml(event.marketUrl)}" target="_blank" rel="noreferrer">${eventTitle}<span>↗</span></a>`
            : `<span class="market-link">${eventTitle}</span>`;
          const isReady = event.status === "READY" && event.winner;
          const selectedTitle = candidate.marketQuestion && candidate.marketQuestion !== (event.eventTitle || candidate.eventTitle)
            ? `<span class="selected-outcome">${escapeHtml(candidate.marketQuestion)}</span>` : "";
          const rowId = String(event.cycleId || event.eventId || event.eventTitle || "");
          return `<details class="market-row event-row${isReady ? "" : " is-stale"}" data-event="${escapeHtml(rowId)}" ${openIds.has(rowId) ? "open" : ""}>
            <summary class="market-summary"><div class="market-copy"><span class="position-title">${eventTitle}</span>${selectedTitle}<span class="position-sub"><span class="direction-label" data-side="${escapeHtml(candidate.direction || "待定")}">${escapeHtml(candidate.direction || "待定")}</span><span class="event-status event-status-${escapeHtml(String(event.status).toLowerCase())}">${escapeHtml(statusText)}</span></span></div>
              <div class="market-summary-prices"><span>最低卖价<strong>${formatCents(candidate.executableBuyPrice)}</strong></span><span>最高买价<strong>${formatCents(candidate.bestBid)}</strong></span></div>
            </summary>
            <div class="market-detail">${eventLink}
              <div class="market-meta">${category}<span>${escapeHtml(event.resultCount)} 元市场</span><span>${escapeHtml(event.tokenCount)} 个合约方向</span><span>${escapeHtml(event.marketCount)} 个市场</span></div>
              <div class="market-dates"><span>开始 ${formatDate(event.openedAt)}</span><span>结束 ${formatDate(event.endsAt)}</span></div>
              <div class="event-outcomes">${outcomeChips}${remainingOutcomeCount > 0 ? `<span class="outcome-chip">+${remainingOutcomeCount}</span>` : ""}</div>
              <div class="progress-heading"><span>市场进度</span><strong>${progressText}</strong></div>${progressMarkup(event.progressPercent, "市场进度")}
            </div>
          </details>`;
        })
        .join("")
    : '<p class="empty-state">暂无符合条件的市场</p>';
  const active = document.activeElement;
  const focused = active?.closest("details[data-event]")?.dataset.event;
  const focusTarget = active?.closest("a") ? ".market-detail .market-link" : "summary";
  if (setMarkupIfChanged($("#candidates"), candidateMarkup) && focused) {
    [...$("#candidates").querySelectorAll("details[data-event]")].find(row => row.dataset.event === focused)?.querySelector(focusTarget)?.focus({preventScroll:true});
  }
}

function renderMarketDiagnostics(dashboard) {
  const panel = $("#market-diagnostics");
  if (!panel) return;
  const scan = dashboard?.marketScan;
  const d = scan?.diagnostics;
  panel.hidden = dashboard?.executionMode !== "TEST" || !d?.byProtocol ||
    Boolean(dashboard.testExecutionSuspended || dashboard.testAccountCold);
  if (panel.hidden) return;
  const summary = $("#protocol-summary");
  const counts = scan.discoveryCounts;
  const directory = counts
    ? `上次全量收录 V1 ${formatCount(counts.ACCEPTED_V1)} · V2 ${formatCount(counts.ACCEPTED_V2)}`
    : "等待完整目录";
  const http = d.gammaHttp;
  const alerts = [
    d.settlementError && "结算待核查",
    http?.cooldownSeconds > 0 && "接口限流等待中",
  ].filter(Boolean);
  summary.textContent = [directory, ...alerts].join(" · ");
  summary.classList.toggle("has-warning", alerts.length > 0);
  const source = {discovery:"市场扫描", settlement:"结算查询", categories:"分类查询"};
  $("#protocol-http").textContent = http ? [
    `请求 ${formatCount(http.requests)} 次 · HTTP 错误 ${formatCount(http.httpErrors)} 次 · 限流 ${formatCount(http.rateLimited)} 次`,
    `当前每秒上限 ${http.requestsPerSecond} 次 · 累计等待 ${(http.waitMs / 1000).toFixed(1)} 秒`,
    http.cooldownSeconds > 0 && `限流，剩余约 ${Math.ceil(http.cooldownSeconds)} 秒`,
    http.lastErrorAt && `上次错误 ${formatDate(http.lastErrorAt)} · ${source[http.lastErrorSource] || "公开接口"} · HTTP ${http.lastHttpStatus}`,
  ].filter(Boolean).join("\n") : "暂无请求统计";
  const reasons = (items) => Object.entries(items ?? {})
    .filter(([key, count]) => !key.startsWith("ACCEPTED_") && count > 0)
    .sort((a, b) => b[1] - a[1])
    .map(([key, count]) => `${REJECTION_LABELS_ZH[key] || key} ${formatCount(count)}`)
    .join("、") || "暂无";
  $("#protocol-exclusions").textContent = reasons(counts) + "（按市场条目）";
  $("#protocol-quotes").textContent = reasons(d.quoteCounts) + "（本次运行按重算次数统计，含重复）";
  $("#protocol-filters").textContent = reasons(d.rejectionCounts) + "（按合约方向，暂停时仅检查在管仓位与订单）";
  const versions = ["v1", "v2"];
  $("#protocol-holdings").textContent = versions.map(v => {
    const g = d.byProtocol[v] || {};
    return `${v.toUpperCase()}  初筛通过 ${formatCount(g.eligibleTokens)} 个方向 · 持仓 ${formatCount(g.positions)} 笔 · 成本 ${formatMoney(g.cost)} · 已估值浮盈亏 ${formatMoney(g.knownUnrealizedPnl, true)} · 待估价 ${formatCount(g.unpriced)} 笔`;
  }).join("\n");
  const f = d.streams?.feed || {};
  const timing = d.streams?.timing;
  const gaps = d.heldBookGaps;
  const p99 = upper => upper == null ? "暂无样本" : "≤ " + upper + " 毫秒";
  const perHour = (total, seconds) => ((total || 0) * 3600 / seconds).toFixed(2);
  const lastTimeout = (d.streams?.groups || []).reduce((last, group) => {
    const current = group.lastKeepaliveTimeout;
    return current?.at && (!last || current.at > last.at) ? current : last;
  }, null);
  const classified = ["keepaliveReadPause", "keepaliveLoopLag", "keepaliveReadPauseAndLoopLag", "keepaliveNoLocalSignal"]
    .reduce((total, key) => total + (f[key] || 0), 0);
  $("#protocol-feed").textContent = [
    `本次运行 · 序列缺口 ${formatCount(f.sequenceGaps)} · 换代 ${formatCount(f.epochChanges)} · 请求重订 ${formatCount(f.resyncRequests)} · 已恢复 ${formatCount(f.recoveredBooks)}`,
    `重订批次 ${formatCount(f.resyncBatches)} · 重试方向次数 ${formatCount(f.resyncRetries)} · 拒收快照 ${formatCount(f.staleBooks)} · 连接重试 ${formatCount(f.reconnects)} · 订阅变更发送失败 ${formatCount(f.subscriptionSendFailures)}`,
    `连接中断 · 协议心跳超时 ${formatCount(f.keepaliveTimeouts)} · 文本心跳超时 ${formatCount(f.textHeartbeatTimeouts)} · 对端关闭 1001 码 ${formatCount(f.peerGoingAway)} · 无关闭帧 ${formatCount(f.transportLosses)}`,
    `其他中断 · 对端其他关闭 ${formatCount(f.peerOtherCloses)} · 本地其他关闭 ${formatCount(f.otherLocalCloses)} · 建连或初次订阅失败 ${formatCount(f.connectionSetupFailures)} · 连接内操作超时 ${formatCount(f.streamOperationTimeouts)}`,
    f.keepaliveTimeouts > 0 && `协议超时观测 · 读取暂停 ${formatCount(f.keepaliveReadPause)} · 调度延迟 ${formatCount(f.keepaliveLoopLag)} · 两者同时出现 ${formatCount(f.keepaliveReadPauseAndLoopLag)} · 未见明显本机信号 ${formatCount(f.keepaliveNoLocalSignal)} · 观测不足 ${formatCount(Math.max(0, f.keepaliveTimeouts - classified))}`,
    lastTimeout && `当前分组最近一次协议超时采样 ${formatDate(lastTimeout.at)} · 估计暂停读取 ${formatCount(lastTimeout.sampledReadPausedMs)} 毫秒 · 最大调度延迟 ${formatCount(lastTimeout.maxLoopLagMs)} 毫秒 · 行情线程占单核 ${lastTimeout.loopCpuPercent ?? "—"}% · 进程主缺页 ${formatCount(lastTimeout.majorFaults)} 次 · ${lastTimeout.scanObserved ? "采样时有扫描" : "采样未见扫描"}`,
    f.scanYieldPages > 0 && `扫描等待行情处理 ${formatCount(f.scanYieldPages)} 页 · 累计 ${formatCount(f.scanYieldMs)} 毫秒`,
    f.scanHeartbeatWaits > 0 && `扫描等待心跳回复 ${formatCount(f.scanHeartbeatWaits)} 次 · 累计 ${formatCount(f.scanHeartbeatMs)} 毫秒`,
    timing && `行情处理最长 ${formatCount(timing.maxFrameMs)} 毫秒 · 耗时至少 100 毫秒 ${formatCount(timing.framesAtLeast100ms)} / ${formatCount(timing.frames)} 帧 · 心跳发送最大延迟 ${formatCount(timing.maxPingDelayMs)} 毫秒`,
    timing?.groupSeconds > 0 && `每组每小时 · 连接重试 ${perHour(f.reconnects, timing.groupSeconds)} 次 · 协议心跳超时 ${perHour(f.keepaliveTimeouts, timing.groupSeconds)} 次 · 累计 ${(timing.groupSeconds / 3600).toFixed(2)} 组小时`,
    timing?.scanFrames != null && `行情处理 P99 · 扫描期间 ${p99(timing.scanP99UpperMs)}（${formatCount(timing.scanFrames)} 帧） · 其余时间 ${p99(timing.regularP99UpperMs)}（${formatCount(timing.frames - timing.scanFrames)} 帧）`,
    gaps?.heldSeconds > 0 && `每仓每小时中断 ${perHour(gaps.missingSeconds, gaps.heldSeconds)} 秒 · 累计中断 ${gaps.missingSeconds.toFixed(2)} 仓秒 · 恢复 P99 ${p99(gaps.p99RestoredUpperMs)}`,
    gaps && `持仓盘口中断后恢复 ${formatCount(gaps.restored)} 次 · 最长 ${formatCount(gaps.maxRestoredMs)} 毫秒 · 等待恢复 ${formatCount(gaps.waiting)} 个${gaps.waiting ? "（最长已等 " + formatCount(gaps.oldestWaitingMs) + " 毫秒）" : ""}`,
    `新市场通知 ${formatCount(f.newMarketHints)} · 结算通知 ${formatCount(f.resolvedHints)} · 收到通知后扫描 ${formatCount(f.hintScans)} 次`,
    d.settlementError && "结算待复查",
  ].filter(Boolean).join("\n");
  const obs = d.depthObservation;
  $("#protocol-depth").textContent = obs ? [
    ...versions.map(v => {
      const row = obs.byProtocol[v] || {};
      return `${v.toUpperCase()}  成交买单 ${formatCount(row.buy)} · 成交卖单 ${formatCount(row.sell)} · 未成交 ${formatCount(row.noFill)} · 深度充足 ${formatCount(row.covered)} · 不足 ${formatCount(row.insufficient)} · 未知 ${formatCount(row.unknown)} · 待查 ${formatCount(row.pending)}`;
    }),
    `按单统计，模拟成交 ${obs.delayMs} 毫秒后复查同价或更优的公开深度，不代表实盘成交。`,
  ].join("\n") : "暂无样本";
}

function renderScanStatus(status) {
  const element = $("#scan-refresh-state");
  if (testExecutionSuspended()) {
    element.classList.remove("is-refreshing");
    element.classList.remove("is-error");
    element.textContent = "TEST后台已停用";
    element.title = testSuspendedNotice();
    return;
  }
  if (testAccountReadOnly() && ui.dashboard?.testAccountCold) {
    element.classList.remove("is-refreshing", "is-error");
    element.textContent = "只读历史账户";
    element.title = "";
    return;
  }
  const diagnostics = status?.diagnostics;
  element.classList.toggle("is-refreshing", status?.scanning === true);
  element.classList.toggle("is-error", Boolean(status?.lastError));
  const rejectionSummary = Object.entries(diagnostics?.rejectionCounts ?? {})
    .filter(([, count]) => Number(count) > 0)
    .sort((left, right) => Number(right[1]) - Number(left[1]))
    .slice(0, 4)
    .map(([reason, count]) => `${REJECTION_LABELS_ZH[reason] || reason} ${formatCount(count)}`)
    .join("、");
  element.title = rejectionSummary ? `主要排除原因：${rejectionSummary}` : "";

  if (status?.scanning) {
    if (diagnostics?.phase === "ORDER_BOOKS") {
      element.textContent = `盘口 ${formatCount(diagnostics.orderBookCount)} / ${formatCount(diagnostics.orderBookTargetTokenCount)} · 保留 ${formatCount(status.displayCandidateCount)}`;
    } else {
      element.textContent = `扫描事件 ${formatCount(diagnostics?.eventCount)} · 监控周期 ${formatCount(status.displayEventCount ?? status.displayCandidateCount)}`;
    }
    return;
  }

  if (status?.lastError) {
    element.textContent = `扫描失败，已保留上次结果 · ${formatClock(diagnostics?.completedAt)}`;
    element.title = status.lastError;
    return;
  }

  if (status?.lastScanAt) {
    element.textContent = `更新于 ${formatClock(status.lastScanAt)}`;
    return;
  }
  element.textContent = "等待首次扫描";
}

function availableCategories(preferences) {
  const scanned = ui.dashboard?.marketScan?.diagnostics?.availableCategories ?? [];
  const categories = new Map();
  for (const item of scanned) {
    const category = typeof item === "string" ? { id: item, label: item } : item;
    if (category?.id) categories.set(category.id, { id: category.id, label: category.label || category.id });
  }
  return Array.from(categories.values());
}

function categoryDisplayLabel(category) {
  return CATEGORY_LABELS_ZH[category.label] || category.label;
}

function renderCategories(preferences) {
  const categories = availableCategories(preferences);
  const selectedIds = preferences.selectedCategoryIds ?? preferences.selectedCategories ?? [];
  const all = preferences.allCategories;
  $("#all-categories").checked = all;
  setMarkupIfChanged($("#category-options"), categories
    .map((category) => `<label class="category-chip">
      <input type="checkbox" data-category-id="${escapeHtml(category.id)}" ${all || selectedIds.includes(category.id) ? "checked" : ""} />
      <span>${escapeHtml(categoryDisplayLabel(category))}</span>
    </label>`)
    .join(""));
  $("#category-note").textContent = categories.length
    ? all
      ? `全选 ${categories.length} 项 · 自动纳入新栏目`
      : `已选 ${selectedIds.length} / ${categories.length} 项`
    : "同步栏目中…";
}

function isTenthCent(value) {
  return Number.isFinite(value) && Number.isInteger(value * 10);
}

function displayConfigNumber(value, fallback) {
  return Number.isFinite(value) ? String(value) : fallback;
}

function numberFromInput(selector) {
  const rawValue = $(selector).value.trim();
  return rawValue === "" ? Number.NaN : Number(rawValue);
}

function renderTargetSellFormula() {
  const increase = numberFromInput("#target-sell-increase");
  const multiplier = numberFromInput("#target-sell-multiplier");
  $("#target-sell-formula").textContent =
    `卖价=min(99¢,tick↑max(买价+${displayConfigNumber(increase, "—")}¢,买价×${displayConfigNumber(multiplier, "—")}))`;
}

function renderStopLossControl() {
  const enabled = $("#stop-loss-enabled").checked;
  $("#stop-loss-multiplier").disabled = !enabled;
  $(".stop-loss-multiplier-field").setAttribute(
    "aria-disabled",
    String(!enabled),
  );
}

function budgetScopeLabel(cyclePerMarket) {
  return cyclePerMarket === true ? "每市场" : "每事件";
}

function renderBudgetScope() {
  $("#order-amount-label").textContent = `${budgetScopeLabel($("#cycle-per-market").checked)}本轮预算`;
}

function renderPreferences(preferences, strategy, force = false) {
  if (ui.configDirty && !force) return;
  $("#binary-market").checked = preferences.marketTypes.includes("BINARY");
  $("#ternary-market").checked = preferences.marketTypes.includes("TERNARY");
  $("#multi-market").checked = preferences.marketTypes.includes("MULTI");
  $("#include-independent-multi-markets").checked = preferences.includeIndependentMultiMarkets === true;
  $("#include-augmented-neg-risk").checked = preferences.includeAugmentedNegRisk === true;
  $("#cycle-per-market").checked = preferences.cyclePerMarket === true;
  $("#buy-best-level-only").checked = preferences.buyBestLevelOnly === true;
  renderBudgetScope();
  $("#min-buy-price").value = String(preferences.minBuyPriceCents);
  $("#max-buy-price").value = String(preferences.maxBuyPriceCents);
  $("#target-sell-increase").value = String(preferences.targetSellPriceIncreaseCents);
  $("#target-sell-multiplier").value = String(preferences.targetSellPriceMultiplier);
  $("#stop-loss-enabled").checked = preferences.stopLossEnabled === true;
  $("#stop-loss-multiplier").value = String(preferences.stopLossMultiplier);
  renderStopLossControl();
  renderTargetSellFormula();
  $("#bid-ask-ratio").value = String(preferences.minBidAskRatioPercent);
  $("#bid-ask-ratio-value").textContent = String(preferences.minBidAskRatioPercent);
  $("#bid-ask-ratio").setAttribute("aria-valuetext", `至少${preferences.minBidAskRatioPercent}%`);
  $("#market-progress-filter").value = String(preferences.maxMarketProgressPercent);
  $("#market-progress-value").textContent = String(preferences.maxMarketProgressPercent);
  $("#market-progress-filter").setAttribute("aria-valuetext", `不超过${preferences.maxMarketProgressPercent}%`);
  $("#min-market-duration").value = String(preferences.minMarketDurationDays);
  $("#max-market-duration").value = String(preferences.maxMarketDurationDays);
  $("#min-duration-value").textContent = String(preferences.minMarketDurationDays);
  $("#max-duration-value").textContent = String(preferences.maxMarketDurationDays);
  if (ui.displayMode === "TEST") $("#initial-capital").value = strategy.initialCapital == null ? "" : Number(strategy.initialCapital).toFixed(2);
  $("#order-amount").value = Number(preferences.orderAmount).toFixed(2);
  renderCategories(preferences);
  updateSortToggle(preferences.candidateSortDirection);
  renderRunControls();
}

function updateSortToggle(direction) {
  const button = $("#sort-toggle");
  const ascending = direction === "ASC";
  button.dataset.nextSort = ascending ? "DESC" : "ASC";
  button.querySelector("strong").textContent = ascending ? "↑" : "↓";
  button.setAttribute(
    "aria-label",
    ascending
      ? "当前按市场进度正序，点击切换为倒序"
      : "当前按市场进度倒序，点击切换为正序",
  );
}

function clearTradeRecordView() {
  ui.recordRequest += 1;
  ui.recordView = null;
  ui.recordHead = null; ui.recordCursor = null; ui.recordGeneration = null;
  ui.recordChangesCursor = null; ui.recordChangesFirstSeq = null;
  ui.tradeRecords = []; ui.tradeRecordTotalCount = 0; ui.tradeRecordsRendered = null;
  ui.tradeRecordsLoaded = false; ui.tradeRecordsLoading = false; ui.tradeRecordsLoadedAt = 0;
}

function applyDashboard(dashboard) {
  if ((ui.dashboard?.generation && ui.dashboard.generation !== dashboard.generation) ||
      (ui.recordGeneration && ui.recordGeneration !== dashboard.generation)) clearTradeRecordView();
  if (ui.dashboard?.generation && ui.dashboard.generation !== dashboard.generation) resetCurveView();
  ui.dashboard = dashboard;
  ui.dashboardAt = Date.now();
  ui.dashboardError = null;
  if (typeof dashboard.liveStrategyStatus === "string") {
    ui.liveStrategyStatus = dashboard.liveStrategyStatus;
    ui.liveStatusAt = ui.dashboardAt;
  }
  if (ui.displayMode === "LIVE") {
    const ruleKey = JSON.stringify(dashboard.preferences);
    if (ruleKey !== ui.walletRuleKey) {
      ui.walletRuleKey = ruleKey;
      $("#wallet-confirm-rules").checked = false;
    }
  }
  ui.preferences = dashboard.preferences;
  renderModeControl();
  renderCashNote();
  ui.strategyStatus = dashboard.strategy.status;
  ui.events = dashboard.marketScan.events ?? [];
  ui.candidateCount = dashboard.marketScan.eventCount ?? dashboard.marketScan.candidateCount ?? ui.events.length;
  ui.displayCandidateCount = dashboard.marketScan.displayEventCount ?? dashboard.marketScan.displayCandidateCount ?? ui.events.length;
  ui.staleCandidateCount = dashboard.marketScan.pendingEventCount ?? dashboard.marketScan.staleCandidateCount ?? 0;
  renderRunControls();
  renderTradeRecords();
  renderPortfolio(dashboard.portfolio, dashboard.positions);
  renderPositions(dashboard.positions);
  renderCandidates();
  renderScanStatus(dashboard.marketScan);
  renderMarketDiagnostics(dashboard);
  renderPreferences(dashboard.preferences, dashboard.strategy);
  renderStatus();
  if (ui.performance?.generation !== dashboard.generation) { ui.performance = null; ui.performanceAt = 0; drawCurve(); }
  if (Date.now() - ui.performanceAt > 30000) void loadPerformance();
  if (ui.displayMode === "LIVE" && Date.now() - ui.walletAt > WALLET_REFRESH_MS) void loadLiveWallet();
  if (
    ui.tradeRecordsExpanded &&
    Date.now() - ui.tradeRecordsLoadedAt >= TRADE_RECORD_REFRESH_MS
  ) {
    void loadTradeRecords({ silent: true });
  }
}

async function loadDashboard({ silent = false } = {}) {
  if (ui.viewResponseError) return;
  if (ui.loading) {
    ui.reloadRequested = true;
    return;
  }
  ui.loading = true;
  const target = viewContext();
  const request = ++ui.dashboardRequest;
  const requestedTab = ui.activeTab;
  try {
    const details = ui.activeTab === "records" ? "summary" : ui.activeTab;
    const positions = ui.positionsExpanded ? "" : `&position_limit=${POSITION_PREVIEW_LIMIT}`;
    const dashboard = await api(`/api/dashboard?limit=${ui.visibleCandidateCount}&details=${details}${positions}&compact_diagnostics=true`, {}, target);
    if (sameView(target) && requestedTab === ui.activeTab && request === ui.dashboardRequest && acceptViewResponse(dashboard, target)) applyDashboard(dashboard);
  } catch (error) {
    if (!sameView(target) || request !== ui.dashboardRequest) return;
    ui.dashboardError = error.message; renderStatus(); renderRunControls();
    if (!silent) showMessage(`数据刷新失败：${error.message}`, true);
  } finally {
    if (request !== ui.dashboardRequest) return;
    ui.loading = false;
    if (ui.reloadRequested) {
      ui.reloadRequested = false;
      void loadDashboard({ silent: true });
    }
  }
}

function setConfigOpen(open) {
  $("#config-panel").hidden = !open;
  $("#config-toggle").setAttribute("aria-expanded", String(open));
}

function selectedCategoriesFromForm() {
  return Array.from(document.querySelectorAll("[data-category-id]:checked")).map(
    (input) => input.dataset.categoryId,
  );
}

function collectConfigPayload() {
  const marketTypes = [];
  if ($("#binary-market").checked) marketTypes.push("BINARY");
  if ($("#ternary-market").checked) marketTypes.push("TERNARY");
  if ($("#multi-market").checked) marketTypes.push("MULTI");
  if (marketTypes.length === 0) throw new Error("请至少选择一种市场类型");

  const allCategories = $("#all-categories").checked;
  const selectedCategoryIds = selectedCategoriesFromForm();
  if (!allCategories && selectedCategoryIds.length === 0) {
    throw new Error("请至少选择一个市场类别");
  }

  const minBuyPriceCents = numberFromInput("#min-buy-price");
  const maxBuyPriceCents = numberFromInput("#max-buy-price");
  const targetSellPriceIncreaseCents = numberFromInput("#target-sell-increase");
  const targetSellPriceMultiplier = numberFromInput("#target-sell-multiplier");
  const stopLossEnabled = $("#stop-loss-enabled").checked;
  const stopLossMultiplier = numberFromInput("#stop-loss-multiplier");
  const minMarketDurationDays = Number($("#min-market-duration").value);
  const maxMarketDurationDays = Number($("#max-market-duration").value);
  const initialCapital = Number($("#initial-capital").value);
  const orderAmount = Number($("#order-amount").value);
  const cyclePerMarket = $("#cycle-per-market").checked;
  const budgetScope = budgetScopeLabel(cyclePerMarket);
  const minBidAskRatioPercent = Number($("#bid-ask-ratio").value);
  const maxMarketProgressPercent = Number($("#market-progress-filter").value);
  if (!isTenthCent(minBuyPriceCents) || minBuyPriceCents < 0.1 || minBuyPriceCents > 99) {
    throw new Error("最低买入价为 0.1–99¢，步长 0.1¢");
  }
  if (!isTenthCent(maxBuyPriceCents) || maxBuyPriceCents < 0.1 || maxBuyPriceCents > 99) {
    throw new Error("最高买入价为 0.1–99¢，步长 0.1¢");
  }
  if (minBuyPriceCents > maxBuyPriceCents) {
    throw new Error("最低买入价不能超过最高买入价");
  }
  if (!Number.isFinite(targetSellPriceIncreaseCents) || targetSellPriceIncreaseCents < 0 || targetSellPriceIncreaseCents > 99) {
    throw new Error("加价范围为 0–99¢");
  }
  if (!Number.isFinite(targetSellPriceMultiplier) || targetSellPriceMultiplier < 0) {
    throw new Error("卖价倍数须大于或等于 0");
  }
  if (!Number.isFinite(stopLossMultiplier) || stopLossMultiplier <= 0 || stopLossMultiplier >= 1) {
    throw new Error("止损倍数须大于 0 且小于 1");
  }
  if (!Number.isInteger(minMarketDurationDays) || minMarketDurationDays < 1 || minMarketDurationDays > 365) {
    throw new Error("最短时长须为 1–365 天的整数");
  }
  if (!Number.isInteger(maxMarketDurationDays) || maxMarketDurationDays < 1 || maxMarketDurationDays > 365) {
    throw new Error("最长时长须为 1–365 天的整数");
  }
  if (minMarketDurationDays > maxMarketDurationDays) {
    throw new Error("最短时长不能超过最长时长");
  }
  if (ui.displayMode === "TEST" && (!Number.isFinite(initialCapital) || initialCapital <= 0)) throw new Error("总模拟资金必须大于0");
  if (!Number.isFinite(orderAmount) || orderAmount <= 0) throw new Error(`${budgetScope}每轮金额必须大于0`);
  if (ui.displayMode === "TEST" && orderAmount > initialCapital) throw new Error(`${budgetScope}每轮金额不能超过总模拟资金`);
  if (!Number.isInteger(minBidAskRatioPercent) || minBidAskRatioPercent < 1 || minBidAskRatioPercent > 100) {
    throw new Error("最低买卖盘比例须为 1–100 的整数");
  }
  if (!Number.isInteger(maxMarketProgressPercent) || maxMarketProgressPercent < 1 || maxMarketProgressPercent > 100) {
    throw new Error("生命周期进度须为 1–100 的整数");
  }

  return {
    marketTypes,
    allCategories,
    selectedCategoryIds,
    minBuyPriceCents,
    maxBuyPriceCents,
    targetSellPriceIncreaseCents,
    targetSellPriceMultiplier,
    stopLossEnabled,
    stopLossMultiplier,
    minMarketDurationDays,
    maxMarketDurationDays,
    candidateSortDirection: ui.preferences.candidateSortDirection,
    minBidAskRatioPercent,
    maxMarketProgressPercent,
    ...(ui.displayMode === "TEST" ? { initialCapital } : {}),
    orderAmount,
    includeIndependentMultiMarkets: $("#include-independent-multi-markets").checked,
    includeAugmentedNegRisk: $("#include-augmented-neg-risk").checked,
    cyclePerMarket,
    buyBestLevelOnly: $("#buy-best-level-only").checked,
  };
}

function savedPreferencePayload(overrides = {}) {
  return {
    marketTypes: ui.preferences.marketTypes,
    allCategories: ui.preferences.allCategories,
    selectedCategoryIds: ui.preferences.selectedCategoryIds ?? ui.preferences.selectedCategories,
    minBuyPriceCents: ui.preferences.minBuyPriceCents,
    maxBuyPriceCents: ui.preferences.maxBuyPriceCents,
    targetSellPriceIncreaseCents: ui.preferences.targetSellPriceIncreaseCents,
    targetSellPriceMultiplier: ui.preferences.targetSellPriceMultiplier,
    stopLossEnabled: ui.preferences.stopLossEnabled,
    stopLossMultiplier: ui.preferences.stopLossMultiplier,
    minMarketDurationDays: ui.preferences.minMarketDurationDays,
    maxMarketDurationDays: ui.preferences.maxMarketDurationDays,
    candidateSortDirection: ui.preferences.candidateSortDirection,
    minBidAskRatioPercent: ui.preferences.minBidAskRatioPercent,
    maxMarketProgressPercent: ui.preferences.maxMarketProgressPercent,
    orderAmount: Number(ui.preferences.orderAmount),
    includeIndependentMultiMarkets: ui.preferences.includeIndependentMultiMarkets === true,
    includeAugmentedNegRisk: ui.preferences.includeAugmentedNegRisk === true,
    cyclePerMarket: ui.preferences.cyclePerMarket === true,
    buyBestLevelOnly: ui.preferences.buyBestLevelOnly === true,
    ...overrides,
  };
}

$("#config-toggle").addEventListener("click", () => {
  const open = $("#config-panel").hidden;
  if (open && ui.dashboard) {
    renderPreferences(ui.preferences, ui.dashboard.strategy);
  }
  setConfigOpen(open);
  if (open) $("#config-panel").scrollIntoView({behavior: "smooth", block: "start"});
});

$("#config-close").addEventListener("click", () => {
  setConfigOpen(false);
});

$("#config-form").addEventListener("input", () => {
  ui.configDirty = true;
  ui.configRevision += 1;
  renderTargetSellFormula();
  if (ui.displayMode === "LIVE") renderLiveWallet();
});

$("#stop-loss-enabled").addEventListener("change", renderStopLossControl);
$("#cycle-per-market").addEventListener("change", renderBudgetScope);

$("#target-sell-formula").addEventListener("keydown", (event) => {
  const formula = event.currentTarget;
  if (event.key === "ArrowLeft") formula.scrollLeft -= 40;
  else if (event.key === "ArrowRight") formula.scrollLeft += 40;
  else if (event.key === "Home") formula.scrollLeft = 0;
  else if (event.key === "End") formula.scrollLeft = formula.scrollWidth;
  else return;
  event.preventDefault();
});

$("#all-categories").addEventListener("change", () => {
  document.querySelectorAll("[data-category-id]").forEach((input) => {
    input.checked = $("#all-categories").checked;
  });
});

$("#category-options").addEventListener("change", () => {
  const options = Array.from(document.querySelectorAll("[data-category-id]"));
  $("#all-categories").checked =
    options.length > 0 && options.every((input) => input.checked);
});

$("#min-market-duration").addEventListener("input", (event) => {
  $("#min-duration-value").textContent = event.target.value || "—";
});

$("#max-market-duration").addEventListener("input", (event) => {
  $("#max-duration-value").textContent = event.target.value || "—";
});

$("#bid-ask-ratio").addEventListener("input", (event) => {
  $("#bid-ask-ratio-value").textContent = event.target.value;
  event.target.setAttribute("aria-valuetext", `至少${event.target.value}%`);
});

$("#market-progress-filter").addEventListener("input", (event) => {
  $("#market-progress-value").textContent = event.target.value;
  event.target.setAttribute("aria-valuetext", `不超过${event.target.value}%`);
});

$("#config-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (testAccountReadOnly()) return;
  if (testExecutionSuspended()) { showMessage("TEST后台已停用，设置仅供查看。", true); return; }
  if (ui.controlPending || !ui.preferences || !ui.dashboard) return;
  const target = viewContext(), request = ++ui.controlRequest;
  const submittedRevision = ui.configRevision;
  const submit = event.submitter || $("#save-config");
  ui.controlPending = true;
  setButtonPending(submit, true, "保存中");
  renderRunControls();
  try {
    const response = await api("/api/test/preferences", {
      method: "PUT",
      body: JSON.stringify(collectConfigPayload()),
    }, target);
    if (!acceptViewResponse(response, target)) return;
    recordMutation();
    ui.preferences = response.preferences;
    ui.strategyStatus = response.strategy.status;
    ui.visibleCandidateCount = 20;
    const newerDraft = ui.configRevision !== submittedRevision;
    ui.configDirty = newerDraft;
    if (ui.dashboard) {
      ui.dashboard.preferences = response.preferences;
      ui.dashboard.strategy = response.strategy;
      ui.dashboard.capitalEditable = response.capitalEditable;
      if (!newerDraft) renderPreferences(response.preferences, response.strategy, true);
    }
    if (!newerDraft) setConfigOpen(false);
    showMessage(
      newerDraft ? "配置已保存，后续编辑尚未保存。" : response.cancelledBuyCount > 0
        ? `配置已保存，已撤销 ${response.cancelledBuyCount} 张不再适用的旧买单`
        : "配置已保存，正在重新扫描",
    );
    await loadDashboard();
  } catch (error) {
    if (!sameView(target)) return;
    showMessage(error.message, true);
  } finally {
    if (request !== ui.controlRequest) return;
    ui.controlPending = false;
    setButtonPending(submit, false);
    renderRunControls();
  }
});

$("#run-toggle").addEventListener("click", async () => {
  if (ui.controlPending || $("#run-toggle").disabled) return;
  const target = viewContext(), request = ++ui.controlRequest;
  const wasRunning = ui.strategyStatus === "RUNNING";
  const restoring = testBackgroundRestorable();
  if (ui.displayMode === "LIVE" && !wasRunning && (!liveStartAvailable() || ui.walletPending)) {
    showMessage("请先连接、检查并启用实盘钱包", true);
    return;
  }
  const button = $("#run-toggle");
  ui.controlPending = true;
  setButtonPending(button, true, restoring ? "恢复中" : wasRunning ? "暂停中" : "启动中");
  renderRunControls();
  try {
    const response = await api(restoring ? "/api/test/restore-background" : wasRunning ? "/api/test/pause" : "/api/test/start", {
      method: "POST",
      ...(restoring ? {body: JSON.stringify({confirmation: "RESTORE TEST"})} : {}),
    }, target);
    if (!acceptViewResponse(response, target)) return;
    recordMutation();
    applyDashboard(response);
    const expectedStatus = restoring || wasRunning ? "PAUSED" : "RUNNING";
    if (ui.strategyStatus !== expectedStatus || (restoring && testExecutionSuspended())) {
      showMessage(`${accountLabel(target)}未达到请求的运行状态，请核对最新状态。`, true);
    } else {
      showMessage(restoring ? "TEST 后台已恢复，模拟账户仍暂停新买入。" : wasRunning ? `${accountLabel(target)}已暂停新买入。已有持仓仍可能卖出、止损或结算` : `${accountLabel(target)}已开始`);
    }
    await loadDashboard();
  } catch (error) {
    if (!sameView(target)) return;
    showMessage(error.message, true);
  } finally {
    if (request !== ui.controlRequest) return;
    ui.controlPending = false;
    setButtonPending(button, false);
    renderRunControls();
  }
});

$("#reset-test").addEventListener("click", async () => {
  if (ui.controlPending || ui.displayMode !== "TEST" || $("#reset-test").disabled) return;
  const target = viewContext(), request = ++ui.controlRequest;
  if (ui.strategyStatus !== "PAUSED") {
    showMessage("请先暂停TEST，再执行重置", true);
    return;
  }
  if (!window.confirm(`重置会彻底清空${accountLabel(target)}的资金、订单、成交、持仓、盈亏、结算和配置。此操作无法恢复，继续吗？`)) return;
  if (!window.confirm(`最后确认：确定将${accountLabel(target)}恢复为100U总资金、每 Event 每轮1U和默认筛选条件吗？`)) return;
  const button = $("#reset-test");
  ui.controlPending = true;
  setButtonPending(button, true, "重置中");
  renderRunControls();
  try {
    const response = await api("/api/test/reset", {
      method: "POST",
      body: JSON.stringify({
        confirmation: "RESET TEST",
        finalConfirmation: "RESET TEST AGAIN",
      }),
    }, target);
    if (!acceptViewResponse(response, target)) return;
    recordMutation();
    ui.visibleCandidateCount = 20;
    ui.configDirty = false;
    resetCurveView();
    ui.performance = null; ui.performanceAt = 0; ui.performanceError = null;
    ui.recordLimit = 20;
    clearTradeRecordView();
    ui.tradeRecordsError = null;
    applyDashboard(response);
    showMessage(`${accountLabel(target)}已彻底重置，并保持暂停状态`);
    await loadDashboard();
  } catch (error) {
    if (!sameView(target)) return;
    showMessage(error.message, true);
  } finally {
    if (request !== ui.controlRequest) return;
    ui.controlPending = false;
    setButtonPending(button, false);
    renderRunControls();
  }
});

function clearCurrentView({ responseError = null } = {}) {
  ui.viewResponseError = responseError;
  recordMutation();
  ui.dashboardRequest += 1; ui.loading = false; ui.reloadRequested = false;
  ui.performanceRequest += 1; ui.performanceLoading = false;
  clearTradeRecordView();
  ui.tradeRecordsLocked = false; ui.tradeRecordsError = null;
  ui.visibleCandidateCount = 20;
  ui.positionsExpanded = false;
  resetCurveView();
  ui.positionSnapshot = null;
  renderMarketDiagnostics(null);
  ui.dashboard = null; ui.dashboardAt = 0; ui.dashboardError = responseError; ui.strategyStatus = "STOPPED"; ui.preferences = null;
  ui.events = []; ui.candidateCount = 0; ui.displayCandidateCount = 0; ui.staleCandidateCount = 0;
  ui.performance = null; ui.performanceAt = 0; ui.performanceError = null; ui.recordLimit = 20; ui.recordCursor = null; ui.recordHead = null; ui.recordGeneration = null;
  setConfigOpen(false);
  $("#initial-capital").value = "";
  $("#order-amount").value = "";
  $("#category-options").replaceChildren();
  delete $("#category-options").dataset.markup;
  renderCashNote(); renderPortfolio(null); renderPositions([]); renderTradeRecords(); drawCurve(); renderStatus();
  renderCandidates(); $("#redemption-status").textContent = "";
  renderModeControl();
  renderRunControls();
}

$("#mode-toggle").addEventListener("click", () => {
  if (ui.walletPending) { showMessage("钱包操作正在处理，请稍后切换", true); return; }
  const decision = modeSwitchDecision(ui);
  if (decision.error) { showMessage(decision.error, true); return; }
  clearWalletSecrets();
  ui.walletEpoch += 1;
  ui.wallet = null; ui.walletAt = 0; ui.walletError = null; ui.walletActionError = null; ui.walletRuleKey = null;
  ui.displayMode = decision.nextMode;
  clearCurrentView();
  showMessage(
    ui.displayMode === "LIVE"
      ? "已切换到 LIVE 视图，交易不会自动启动"
      : `已切换到${accountLabel()}`,
  );
  void loadDashboard();
  if (ui.displayMode === "LIVE") void loadLiveWallet();
});

$("#sort-toggle").addEventListener("click", async () => {
  const button = $("#sort-toggle");
  if (ui.controlPending || !ui.preferences || button.disabled) return;
  const target = viewContext(), request = ++ui.controlRequest;
  const direction = button.dataset.nextSort;
  ui.controlPending = true;
  renderRunControls();
  updateSortToggle(direction);
  try {
    const response = await api("/api/test/preferences", {
      method: "PUT",
      body: JSON.stringify(savedPreferencePayload({ candidateSortDirection: direction })),
    }, target);
    if (!acceptViewResponse(response, target)) return;
    recordMutation();
    ui.preferences = response.preferences;
    ui.visibleCandidateCount = 20;
    showMessage(direction === "ASC" ? "已按市场进度正序排列" : "已按市场进度倒序排列");
    await loadDashboard();
  } catch (error) {
    if (!sameView(target)) return;
    updateSortToggle(ui.preferences.candidateSortDirection);
    showMessage(error.message, true);
  } finally {
    if (request !== ui.controlRequest) return;
    ui.controlPending = false;
    renderRunControls();
  }
});

$("#toggle-positions").addEventListener("click", () => {
  ui.positionsExpanded = !ui.positionsExpanded;
  renderPositions(ui.dashboard?.positions ?? []);
  void loadDashboard({silent: true});
});


$("#load-more").addEventListener("click", async () => {
  ui.visibleCandidateCount = Math.min(ui.displayCandidateCount, ui.visibleCandidateCount + 20);
  await loadDashboard();
});

function renderStatus() {
  const live = liveRunSummary(ui.liveStrategyStatus, {
    lastSuccess: ui.liveStatusAt, error: ui.dashboardError,
  });
  $("#live-run-indicator").textContent = live.text;
  $("#live-run-indicator").dataset.tone = live.tone;
  const currentDashboard = responseForView(ui.dashboard) && ui.dashboard?.executionMode === ui.displayMode ? ui.dashboard : null;
  const suspended = testExecutionSuspended();
  const readOnly = testAccountReadOnly();
  const state = suspended && ui.dashboardAt && !ui.dashboardError && Date.now() - ui.dashboardAt <= 10000
    ? {run:"off",feed:"off",scan:"off",positions:"off",warning:testSuspendedNotice(),serviceWarning:""}
    : displayStatus(currentDashboard, { lastSuccess: ui.dashboardAt, error: ui.dashboardError });
  const curveVisible = ui.displayMode !== "LIVE" || liveAccountVisible();
  // A resize can redraw the chart before the timer notices wallet expiry.
  // Invalidate the other figures independently, even during a network outage.
  if (ui.displayMode === "LIVE" && ui.dashboard && ui.portfolioAccountVisible !== curveVisible) {
    refreshWalletDependentViews();
  } else if (ui.curveAccountVisible !== curveVisible) drawCurve();
  const syncingRecords = Boolean(ui.recordChangesCursor);
  const records = ui.tradeRecordsLocked || ui.displayMode === "LIVE" && ui.dashboard?.positionsAvailable === false ? "locked"
    : ui.tradeRecordsError ? "error" : syncingRecords ? "waiting"
    : ui.tradeRecordsLoadedAt ? "ready" : ui.tradeRecordsLoading ? "waiting" : "unknown";
  const recordsLabel = {ready:"已同步",error:"更新失败",waiting:syncingRecords ? "同步中" : "读取中",locked:"已锁定",unknown:"未读取"}[records];
  for (const [id, value] of [["run-dot", state.run], ["positions-dot", state.positions || state.feed], ["market-dot", state.scan], ["records-dot", records]]) {
    const dot = $(`#${id}`); dot.dataset.state = value;
    dot.setAttribute("role", "img"); dot.setAttribute("aria-label", {ready:"正常", waiting:"更新中", warning:id === "market-dot" ? "扫描需关注" : "有持仓报价不可用", unavailable:"报价不可用", error:"异常", off:"未运行", locked:"已锁定", unknown:"未确认"}[value]);
  }
  $("#connection-warning").textContent = state.warning;
  $("#connection-warning").hidden = !state.warning;
  $("#service-warning").textContent = state.serviceWarning || "";
  $("#service-warning").hidden = !state.serviceWarning;
  const storage = ui.dashboard?.storage;
  const storageWarning = storage?.canOpen === false
    ? "存储保护中，暂缓新买入和全量扫描。已有交易与持仓优先，请检查服务器存储。"
    : storage?.status === "WARNING" ? "服务器剩余空间偏低，正在清理。交易账本和钱包保留。" : "";
  $("#storage-warning").textContent = storageWarning;
  $("#storage-warning").hidden = !storageWarning;
  $(".equity-panel").classList.toggle("is-stale", Boolean(ui.dashboardAt && (ui.dashboardError || Date.now() - ui.dashboardAt > 10000)));
  const s = ui.dashboard?.marketScan || {}, groups = s.diagnostics?.streams?.groups || [];
  const readOnlyStatus = ui.dashboard?.testAccountCold ? "只读历史账户" : "只读账户，已有仓位继续退出和结算。";
  const runText = state.run === "error" ? state.warning : suspended ? testSuspendedNotice() : readOnly ? readOnlyStatus : !ui.dashboardAt ? "运行状态未确认" : ui.displayMode === "LIVE" && !ui.wallet?.configured ? "实盘钱包未连接" : ui.displayMode === "LIVE" && !ui.wallet?.unlocked ? "实盘钱包已锁定" : ui.displayMode === "LIVE" && !ui.wallet?.enabled ? "实盘尚未启用" : ui.strategyStatus === "RUNNING" ? "运行中" : "已暂停新买入。已有持仓仍可能卖出、止损或结算。";
  $("#runtime-status").textContent = runText;
  $("#status-toggle").setAttribute("aria-label", `查看运行状态：${runText}`);
  $("#run-state-label").textContent = state.run === "error" ? "需关注" : suspended ? "后台已停用" : readOnly ? "只读" : !ui.dashboardAt ? "未确认" : ui.strategyStatus === "RUNNING" ? "运行中" : "已暂停";
  const liveFeedSummary = groups.length ? `${groups.filter(g=>g.state === "READY").length}/${groups.length} 组就绪 · ${groups.reduce((n,g)=>n+g.readyBookCount,0)}/${groups.reduce((n,g)=>n+g.tokenCount,0)} 盘口完整` : state.feed === "unavailable" ? "暂无可用订阅。停用持仓仍低频核查。" : "暂无就绪的行情订阅。";
  const unavailableSummary = state.unavailableCount ? `另有 ${formatCount(state.unavailableCount)} 笔持仓已停用或归档，报价不可用，处置待核查。` : "";
  const info = ui.activeTab === "positions" ? ["行情", liveFeedSummary, ...(unavailableSummary ? [unavailableSummary] : []), ...groups.map((g,i)=>`组${i+1}：${g.state}，心跳 ${formatClock(g.lastPongAt)}${g.error ? `，${g.error}` : ""}`)] : ui.activeTab === "market" ? ["扫描", `最近完成 ${formatDate(s.lastScanAt)} · ${s.scanning ? "扫描中" : "等待下一轮"}`, s.lastError || s.categoryError || `监控 ${formatCount(ui.displayCandidateCount)} 个交易周期，已选 ${formatCount(ui.candidateCount)} 个`] : ["记录", `最近成功 ${formatClock(ui.tradeRecordsLoadedAt || null)}`, ui.tradeRecordsError || (syncingRecords ? "同步交易记录中" : ui.tradeRecordsLoaded ? "记录已同步" : "打开记录后读取")];
  const freshness = currentDashboard?.serviceFreshness;
  if (freshness && ui.dashboardAt && !ui.dashboardError && Date.now() - ui.dashboardAt <= 10000) {
    const key = ui.activeTab === "positions" ? "settlement" : ui.activeTab === "market" ? "discovery" : null;
    const query = freshness[key];
    if (key && query?.enabled) {
      const label = key === "settlement" ? "结算查询" : "市场扫描";
      const status = {ok:"正常",attention:"需关注",retrying:"重试中",starting:"首次核查中",deferred:"等待存储恢复"}[query.status] || "待核查";
      info.push(`${label} ${status} · 最近成功 ${formatDate(query.lastSuccessAt)} · 连续失败 ${formatCount(query.consecutiveFailures)} 次${query.error ? `（${query.error}）` : ""}${query.affectedMarketCount ? ` · 影响 ${formatCount(query.affectedMarketCount)} 个市场` : ""}`);
    }
  }
  $("#module-status-label").textContent = suspended ? "TEST后台已停用" : `${info[0]}${ui.activeTab === "records" ? recordsLabel : ({ready:"正常",error:"需关注",warning:"需关注",waiting:"更新中",unavailable:"报价不可用",off:"未连接",unknown:"未确认"}[ui.activeTab === "market" ? state.scan : state.feed])}${ui.activeTab === "positions" && state.unavailableCount ? ` · ${formatCount(state.unavailableCount)} 笔暂无报价` : ""}`;
  $("#module-status-detail").textContent = suspended ? testSuspendedNotice() : info.slice(1).join("\n");
}

async function loadPerformance() {
  if (ui.performanceLoading || ui.viewResponseError) return;
  ui.performanceLoading = true;
  const target = viewContext(), request = ++ui.performanceRequest;
  try {
    const result=await api(`/api/${target.mode}/performance`, {}, target);
    if (!sameView(target) || request !== ui.performanceRequest || !acceptViewResponse(result, target)) return;
    if (result.generation && ui.dashboard?.generation && result.generation !== ui.dashboard.generation) return;
    if (ui.performance?.generation && ui.performance.generation !== result.generation) resetCurveView();
    ui.performance = result; ui.performanceError = result.error; ui.performanceAt=Date.now(); ui.chartIndex=null; drawCurve();
  } catch(error) {
    if (sameView(target) && request === ui.performanceRequest) { ui.performanceError=error.message; ui.performanceAt=Date.now(); drawCurve(); }
  } finally { if (request === ui.performanceRequest) ui.performanceLoading=false; }
}

function curvePoints() {
  if (!liveAccountVisible() || !responseForView(ui.performance)) return [];
  return ui.performance?.series?.[ui.curveGranularity] || ui.performance?.points || [];
}

function curveBounds() {
  if (!liveAccountVisible() || !responseForView(ui.performance)) return null;
  const series = ui.performance?.series;
  return curveTimeBounds(series ? [...(series.H || []), ...(series.D || [])] : ui.performance?.points || []);
}

function currentCurveWindow() {
  return resolveCurveWindow(curveBounds(), ui.curveEnd);
}

function resetCurveView() {
  ui.curveEnd = null;
  ui.curveDrag = null;
  ui.chartIndex = null;
  $("#equity-chart").classList.remove("is-dragging");
}

function moveCurve(days) {
  const view = currentCurveWindow();
  if (!view) return;
  const next = resolveCurveWindow(curveBounds(), view.to + days * 86400000);
  ui.curveEnd = next.atLatest ? null : next.to;
  ui.chartIndex = null;
  drawCurve();
}

// A TEST estimate is its own marker. Never pass it into curveSegments,
// overwrite the observed point, or carry it into a different account.
function curvePlot(view) {
  if (!view) return {segments: [], observed: [], estimates: [], selectable: [], gaps: []};
  const points = curvePoints();
  const visible = at => Number.isFinite(at) && at >= view.from && at <= view.to;
  const segments = curveSegments(curveWindowPoints(points, view));
  const observed = segments.flat().filter(point => visible(point.at));
  const gaps = ui.displayMode === "TEST"
    ? points.filter(point => point.missingCount > 0 && visible(point.gap?.through ?? point.sampledThrough))
    : [];
  const estimates = gaps.filter(({gap, sampledThrough}) =>
    gap && gap.through === sampledThrough && gap.unpricedCount > 0 &&
    !gap.reasons.some(reason => reason === "FAULT" || reason === "FAILED_CLAIM") &&
    gap.estimatedPnl != null && gap.estimatedPnl !== "" && Number.isFinite(Number(gap.estimatedPnl))
  ).map(({gap}) => ({at: gap.through, pnl: gap.estimatedPnl, estimate: true}));
  const selectable = estimates.length
    ? [...observed, ...estimates].sort((a, b) => a.at - b.at)
    : observed;
  return {segments, observed, estimates, selectable, gaps};
}

function renderCurveGaps(points) {
  const labels = {
    UNAVAILABLE: "市场停用", CROSSED: "盘口倒挂", RECOVERING: "行情恢复中",
    NOT_READY: "盘口未就绪", FAULT: "账户异常", FAILED_CLAIM: "兑付待核查",
  };
  const panel = $("#curve-gaps"), list = $("#curve-gap-list");
  panel.hidden = !points.length;
  if (panel.hidden) {
    panel.open = false;
    list.textContent = "";
    return;
  }
  const rows = points.slice().reverse().map(({gap, missingCount, sampleCount, sampledFrom, sampledThrough}) => {
    if (!gap) {
      return `采样区间 ${formatDate(sampledFrom)} 至 ${formatDate(sampledThrough)}\n${sampleCount} 次采样中缺 ${missingCount} 次，未记录具体原因。`;
    }
    const span = gap.from === gap.through ? formatDate(gap.from)
      : `${formatDate(gap.from)} 至 ${formatDate(gap.through)}`;
    const causes = gap.reasons.map(reason => labels[reason] || "原因待核查").join("、");
    return [
      `${span} · ${causes}`,
      `本时段 ${sampleCount} 次采样中缺 ${missingCount} 次，最近连续缺 ${gap.count} 次`,
      gap.unpricedCount > 0 && `末次缺价 ${gap.unpricedCount} 笔 · 成本 ${formatMoney(gap.unpricedCost)}`,
      gap.marketIds.length && `市场编号（最多 3 个） ${gap.marketIds.join("、")}`,
      gap.estimatedTotal != null && `按成本暂估净值 ${formatMoney(gap.estimatedTotal)}`,
    ].filter(Boolean).join("\n");
  }).join("\n\n");
  if (list.textContent !== rows) list.textContent = rows;
}

function drawCurve() {
  ui.curveAccountVisible = ui.displayMode !== "LIVE" || liveAccountVisible();
  const svg = $("#equity-svg"), button = $("#equity-chart"), view = currentCurveWindow();
  const {segments, observed, estimates, selectable, gaps} = curvePlot(view);
  renderCurveGaps(gaps);
  // The current estimate may include unpriced positions at cost. Only observed
  // samples in the displayed window determine the historical chart's color.
  const lastPnl = Number(observed.at(-1)?.pnl);
  svg.dataset.tone = lastPnl > 0 ? "positive" : lastPnl < 0 ? "negative" : "neutral";
  const w = Math.max(180, button.getBoundingClientRect().width), h = 200, left = 12, right = 12, top = 16, bottom = 28;
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.replaceChildren();
  const add = (tag, attrs, text, parent = svg) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
    if (text !== undefined) node.textContent = text;
    parent.appendChild(node);
    return node;
  };
  $("#curve-older").disabled = !view?.canOlder;
  $("#curve-newer").disabled = !view?.canNewer;
  $("#curve-latest").hidden = !view || view.atLatest;
  $("#curve-period").textContent = !view || view.atLatest ? "近 7 天" : "历史";
  $("#curve-status").textContent = view?.canOlder || view?.canNewer ? "左右拖动查看历史" : "";
  const incomplete = curvePoints().some(point => point.incomplete &&
    point.sampledThrough >= view?.from && point.sampledFrom <= view?.to);
  const notices = [];
  if (ui.performanceError) notices.push("更新失败，显示上次记录。");
  if (incomplete) notices.push("部分时段缺少完整估值。");
  if (estimates.length) notices.push("菱形表示缺价时按成本暂估。");
  $("#curve-note").hidden = !notices.length;
  $("#curve-note").textContent = notices.join(" ");
  $("#curve-note").title = ui.performanceError || "";
  if (!view || !selectable.length) {
    add("text", {x:w/2,y:90,"text-anchor":"middle"}, ui.displayMode === "LIVE" && !liveAccountVisible()
      ? "钱包未就绪，历史暂不可读" : !ui.dashboard ? "读取中…" : view ? "这段时间暂无记录" : "暂无收益记录");
    return;
  }
  const values = selectable.map(point => Number(point.pnl));
  const min = Math.min(...values), max = Math.max(...values), pad = Math.max((max-min)*0.18, 0.02);
  const x = at => left + (view.to === view.from ? 0.5 : (at-view.from)/(view.to-view.from)) * (w-left-right);
  const y = value => top + (max+pad-value)/(max-min+2*pad) * (h-top-bottom);
  const clip = add("clipPath", {id:"curve-clip"});
  add("rect", {x:left,y:top,width:w-left-right,height:h-top-bottom}, undefined, clip);
  const plot = {"clip-path":"url(#curve-clip)"};
  if (min-pad <= 0 && max+pad >= 0) add("line", {x1:left,x2:w-right,y1:y(0),y2:y(0),class:"curve-zero"});
  const shade = add("linearGradient", {id:"curve-shade", gradientUnits:"userSpaceOnUse", x1:0, x2:0, y1:top, y2:h-bottom});
  add("stop", {offset:0, "stop-opacity":0.24}, undefined, shade);
  add("stop", {offset:1, "stop-opacity":0}, undefined, shade);
  for (const segment of segments) {
    if (segment.length > 1) {
      const points = segment.map(point=>`${x(point.at)},${y(Number(point.pnl))}`).join(" ");
      // Shade each observed segment separately so missing quotes remain visible.
      const area = `${x(segment[0].at)},${h-bottom} ${points} ${x(segment.at(-1).at)},${h-bottom}`;
      add("polygon", {...plot, points:area, fill:"url(#curve-shade)", "aria-hidden":"true"});
      add("polyline", {...plot,points,class:"curve-line"});
    } else add("circle", {...plot,cx:x(segment[0].at),cy:y(Number(segment[0].pnl)),r:2,class:"curve-point"});
  }
  const selected = ui.chartIndex === null ? selectable.at(-1) : selectable[Math.min(selectable.length-1,ui.chartIndex)];
  for (const point of estimates) {
    const cx = x(point.at), cy = y(Number(point.pnl)), r = point === selected ? 4.5 : 2.5;
    add("polygon", {points:`${cx},${cy-r} ${cx+r},${cy} ${cx},${cy+r} ${cx-r},${cy}`, class:"curve-estimate"});
  }
  if (!selected.estimate) add("circle", {cx:x(selected.at),cy:y(Number(selected.pnl)),r:4,class:"curve-point"});
  if (ui.chartIndex !== null) {
    add("line", {x1:x(selected.at),x2:x(selected.at),y1:top,y2:h-bottom,class:"curve-guide"});
  }
  $("#curve-status").textContent = `${selected.estimate ? "成本暂估" : "有效观测"} ${formatDate(selected.at)} · ${formatMoney(selected.pnl,true)}`;
  const dateFormat = new Intl.DateTimeFormat("zh-CN", {month:"2-digit",day:"2-digit",...(ui.curveGranularity === "D" ? {timeZone:"UTC"} : {})});
  add("text", {x:left,y:h-4,"text-anchor":"start"}, dateFormat.format(view.from));
  if (view.to !== view.from) add("text", {x:w-right,y:h-4,"text-anchor":"end"}, dateFormat.format(view.to));
  button.setAttribute("aria-label", `${dateFormat.format(view.from)}至${dateFormat.format(view.to)}盈亏估算曲线，可左右拖动查看历史`);
}

function selectCurvePoint(clientX) {
  const view = currentCurveWindow();
  if (!view) return;
  const points = curvePlot(view).selectable;
  if (!points.length) return;
  const box = $("#equity-chart").getBoundingClientRect();
  const target = view.from + Math.max(0,Math.min(1,(clientX-box.left-12)/Math.max(1,box.width-24))) * (view.to-view.from);
  ui.chartIndex = points.reduce((best,point,index)=>Math.abs(point.at-target)<Math.abs(points[best].at-target)?index:best,0);
  drawCurve();
}

for (const scale of document.querySelectorAll("[data-curve-scale]")) scale.addEventListener("click", () => {
  ui.curveGranularity = scale.dataset.curveScale;
  ui.chartIndex = null;
  for (const other of document.querySelectorAll("[data-curve-scale]")) other.setAttribute("aria-pressed",String(other===scale));
  drawCurve();
});
$("#curve-older").addEventListener("click",()=>moveCurve(-7));
$("#curve-newer").addEventListener("click",()=>moveCurve(7));
$("#curve-latest").addEventListener("click",()=>{resetCurveView();drawCurve();});
$("#equity-chart").addEventListener("pointerdown",event=>{
  if (event.button !== 0 || event.isPrimary === false) return;
  const view = currentCurveWindow();
  if (!view) return;
  ui.curveDrag = {id:event.pointerId,x:event.clientX,y:event.clientY,view,moved:false};
  event.currentTarget.setPointerCapture(event.pointerId);
});
$("#equity-chart").addEventListener("pointermove",event=>{
  const drag = ui.curveDrag;
  if (drag && drag.id === event.pointerId) {
    const dx = event.clientX-drag.x, dy = event.clientY-drag.y;
    if (!drag.moved && (Math.abs(dx)<6 || Math.abs(dx)<Math.abs(dy))) return;
    drag.moved = true;
    const end = panCurveWindow(drag.view,dx,Math.max(1,event.currentTarget.getBoundingClientRect().width-24));
    ui.curveEnd = end === drag.view.historyTo ? null : end;
    ui.chartIndex = null;
    event.currentTarget.classList.add("is-dragging");
    drawCurve();
  } else if (event.pointerType === "mouse") selectCurvePoint(event.clientX);
});
function finishCurveDrag(event) {
  const drag = ui.curveDrag;
  if (!drag || drag.id !== event.pointerId) return;
  ui.curveDrag = null;
  event.currentTarget.classList.remove("is-dragging");
  if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
  if (event.type === "pointerup" && !drag.moved) selectCurvePoint(event.clientX);
}
$("#equity-chart").addEventListener("pointerup",finishCurveDrag);
$("#equity-chart").addEventListener("pointercancel",finishCurveDrag);
$("#equity-chart").addEventListener("lostpointercapture",finishCurveDrag);
$("#equity-chart").addEventListener("pointerleave",()=>{if(!ui.curveDrag){ui.chartIndex=null;drawCurve();}});
$("#equity-chart").addEventListener("keydown",event=>{
  if (event.shiftKey && ["ArrowLeft", "ArrowRight"].includes(event.key)) {
    event.preventDefault();
    const view = currentCurveWindow();
    if (!view) return;
    const count = curvePlot(view).selectable.length;
    if (!count) return;
    ui.chartIndex = Math.max(0,Math.min(count-1,(ui.chartIndex ?? count-1)+(event.key === "ArrowLeft" ? -1 : 1)));
    drawCurve();
    return;
  }
  const days = {ArrowLeft:-1,ArrowRight:1,PageUp:-7,PageDown:7}[event.key];
  if (days) {event.preventDefault();moveCurve(days);}
  else if (event.key === "Home" || event.key === "End") {
    event.preventDefault();ui.curveEnd = event.key === "End" ? null : curveBounds()?.from;ui.chartIndex=null;drawCurve();
  }
});
new ResizeObserver(drawCurve).observe($("#equity-chart"));
$("#status-toggle").addEventListener("click",()=>{const el=$("#runtime-status");el.hidden=!el.hidden;$("#status-toggle").setAttribute("aria-expanded",String(!el.hidden));});
for (const tab of document.querySelectorAll('.view-tabs [role="tab"]')) tab.addEventListener("click",()=>{
  ui.activeTab=tab.id.replace("tab-","");
  for (const other of document.querySelectorAll('.view-tabs [role="tab"]')) {other.setAttribute("aria-selected",String(other===tab));$(`#${other.getAttribute("aria-controls")}`).hidden=other!==tab;}
  ui.tradeRecordsExpanded=ui.activeTab==="records";renderTradeRecords();renderStatus();
  if (panelVisible(ui.activeTab, "positions")) renderPositions(ui.dashboard?.positions ?? []);
  if (panelVisible(ui.activeTab, "market")) renderCandidates();
  if(ui.tradeRecordsExpanded)void loadTradeRecords();
  void loadDashboard({silent: true});
});
$("#more-records").addEventListener("click",()=>{if(ui.recordCursor)void loadTradeRecords({more:true});});
window.setInterval(renderStatus,1000);

renderModeControl();
renderRunControls();
renderTradeRecords();
void loadDashboard();
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) void loadDashboard({silent: true});
});
window.setInterval(() => {
  if (!document.hidden) void loadDashboard({ silent: true });
}, 500);
