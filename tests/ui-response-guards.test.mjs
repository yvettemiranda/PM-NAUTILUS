import {test} from 'node:test';
import assert from 'node:assert/strict';
import {pageHarness, profile, seedTestDashboard} from './ui-app-harness.mjs';

const reply = (body, ok = true) => ({ok, headers: {get() { return null; }}, async text() { return JSON.stringify(body); }});
const tick = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
function snapshot(accountId) {
  return {executionMode: 'TEST', accountId, generation: 'g', details: 'positions',
    preferences: {...profile}, strategy: {status: 'PAUSED', initialCapital: '100', availableCash: '100'},
    capitalEditable: true, portfolio: {}, positions: [], positionCount: 0,
    marketScan: {events: [], diagnostics: {availableCategories: []}}};
}
function pageAt(accountId = 1) {
  const page = pageHarness({savedAccount: accountId});
  seedTestDashboard(page);
  page.ui.dashboard = snapshot(accountId);
  page.ui.loading = false;
  page.ui.performanceAt = Date.now();
  page.context.renderRunControls();
  return page;
}
function assertBlocked(page) {
  assert.equal(page.ui.dashboard, null);
  assert.equal(page.ui.preferences, null);
  assert.match(page.ui.viewResponseError, /不兼容.*刷新/);
  assert.equal(page.element('#connection-warning').hidden, false);
  assert.match(page.element('#connection-warning').textContent, /刷新页面/);
  for (const control of ['run-toggle', 'reset-test', 'save-config', 'sort-toggle', 'config-toggle']) {
    assert.equal(page.element(`#${control}`).disabled, true, control);
  }
}

for (const mismatch of ['wrong-account', 'wrong-mode']) {
  test(`a ${mismatch} dashboard clears previously loaded account controls and fails closed`, async () => {
    const page = pageAt();
    const {ui, context, element} = page;
    ui.positionSnapshot = {mode: 'TEST', accountId: 1, generation: 'g', positions: [{tokenId: 'old'}]};
    ui.tradeRecords = [{id: 'old-record'}]; ui.recordCursor = 'g:10';
    ui.performance = {accountId: 1, generation: 'g', points: [{at: 1000, pnl: '1'}]};
    const body = snapshot(1);
    if (mismatch === 'wrong-account') body.accountId = 2;
    else body.executionMode = 'LIVE';
    const requests = [];
    context.fetch = async (path, options) => { requests.push({path, options}); return reply(body); };
    await context.loadDashboard();
    assertBlocked(page);
    assert.equal(ui.positionSnapshot, null); assert.equal(ui.performance, null);
    assert.equal(ui.recordCursor, null); assert.equal(ui.tradeRecords.length, 0);
    await element('#run-toggle').handlers.click();
    await element('#reset-test').handlers.click();
    await element('#sort-toggle').handlers.click();
    await element('#config-form').handlers.submit({preventDefault() {}});
    await context.loadDashboard(); await context.loadPerformance(); await context.loadTradeRecordsForTest();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].options.method, undefined);
  });
}

for (const [name, load] of [
  ['history', context => context.loadTradeRecordsForTest()],
  ['performance', context => context.loadPerformance()],
]) test(`an incompatible ${name} response disables old account operations too`, async () => {
  const page = pageAt();
  page.context.fetch = async () => reply({accountId: 2, generation: 'g', records: [], points: []});
  await load(page.context);
  assertBlocked(page);
});

for (const [control, type] of [
  ['config-form', 'submit'], ['sort-toggle', 'click'], ['run-toggle', 'click'], ['reset-test', 'click'],
]) test(`an incompatible ${control} response cannot leave controls available for another write`, async () => {
  const page = pageAt();
  let requests = 0;
  page.context.fetch = async () => { requests++; return reply(snapshot(2)); };
  await page.element(`#${control}`).handlers[type]({preventDefault() {}});
  assertBlocked(page);
  assert.equal(page.ui.controlPending, false);
  await page.element('#run-toggle').handlers.click();
  await page.element('#config-form').handlers.submit({preventDefault() {}});
  assert.equal(requests, 1);
});

test('an incompatible late TEST reply cannot disable a newly loaded LIVE view', async () => {
  const page = pageAt();
  const {ui, context, element} = page;
  const requests = [];
  context.fetch = (path, options) => new Promise(resolve => requests.push({path, options, resolve}));
  const old = context.loadDashboard();
  element('#mode-toggle').handlers.click();
  ui.performanceAt = Date.now();
  requests.find(request => request.path.includes('/api/dashboard') && request.path.includes('mode=LIVE'))
    .resolve(reply({...snapshot(2), executionMode: 'LIVE', liveExecutionEnabled: false}));
  await tick();
  requests[0].resolve(reply(snapshot(2))); await old;
  assert.equal(ui.displayMode, 'LIVE'); assert.equal(ui.dashboard.executionMode, 'LIVE');
  assert.equal(ui.viewResponseError, null); assert.equal(ui.dashboardError, null);
  assert.equal(element('#mode-toggle').textContent, 'LIVE');
});

for (const mode of ['TEST', 'LIVE']) {
  test(`${mode} saves opt-in strategy switches and sorting preserves the saved values`, async () => {
    const page = pageAt();
    const {ui, context, element} = page;
    const controls = {
      'include-independent-multi-markets': 'includeIndependentMultiMarkets',
      'include-augmented-neg-risk': 'includeAugmentedNegRisk',
      'cycle-per-market': 'cyclePerMarket',
      'buy-best-level-only': 'buyBestLevelOnly',
    };
    const writeBodies = [];
    let saved = {...profile};
    const dashboard = () => ({...snapshot(1), executionMode: mode, preferences: saved});
    ui.displayMode = mode;
    context.applyDashboardForTest(dashboard());
    for (const id of Object.keys(controls)) {
      assert.equal(element(`#${id}`).getAttribute('type'), 'checkbox');
      assert.equal(element(`#${id}`).checked, false);
      element(`#${id}`).checked = true;
    }
    assert.equal(element('#order-amount-label').textContent, '每事件本轮预算');
    element('#cycle-per-market').handlers.change();
    element('#config-form').handlers.input();
    assert.equal(element('#order-amount-label').textContent, '每市场本轮预算');
    context.fetch = async (path, options) => {
      if (options.method === 'PUT') {
        assert.equal(path.includes('account_id=1'), mode === 'TEST');
        const payload = JSON.parse(options.body);
        writeBodies.push(payload);
        saved = {...saved, ...payload};
      }
      return reply(dashboard());
    };
    await element('#config-form').handlers.submit({preventDefault() {}});
    assert.equal(ui.configDirty, false);
    assert.equal(element('#order-amount-label').textContent, '每市场本轮预算');
    for (const [id, field] of Object.entries(controls)) {
      assert.equal(writeBodies[0][field], true);
      assert.equal(ui.preferences[field], true);
      assert.equal(element(`#${id}`).checked, true);
      element(`#${id}`).checked = false;
    }
    element('#config-form').handlers.input();
    await element('#sort-toggle').handlers.click();
    for (const field of Object.values(controls)) assert.equal(writeBodies[1][field], true);
    assert.equal(ui.configDirty, true);
  });

  test(`${mode} save preserves a later draft while recording exactly the submitted settings`, async () => {
    const page = pageAt();
    const {ui, context, element} = page;
    ui.displayMode = mode;
    ui.dashboard.executionMode = mode;
    ui.dashboard.liveExecutionEnabled = mode === 'LIVE';
    ui.wallet = {configured: true, unlocked: true, enabled: true, status: 'PAUSED', readiness: {ready: true}};
    ui.walletAt = Date.now();
    const requests = [];
    context.fetch = (path, options) => new Promise(resolve => requests.push({path, options, resolve}));
    element('#config-panel').hidden = false;
    element('#order-amount').value = '2'; element('#config-form').handlers.input();
    const pending = element('#config-form').handlers.submit({preventDefault() {}});
    assert.equal(JSON.parse(requests[0].options.body).orderAmount, 2);
    assert.equal(requests[0].path.includes('account_id=1'), mode === 'TEST');
    element('#order-amount').value = '3'; element('#config-form').handlers.input();
    const response = {...snapshot(1), executionMode: mode, preferences: {...profile, orderAmount: '2'}};
    requests[0].resolve(reply(response));
    await tick();
    const refresh = requests.find(request => request.path.includes('/api/dashboard'));
    assert.ok(refresh); refresh.resolve(reply(response));
    await pending;
    assert.equal(element('#order-amount').value, '3');
    assert.equal(ui.preferences.orderAmount, '2'); assert.equal(ui.dashboard.preferences.orderAmount, '2');
    assert.equal(ui.configDirty, true); assert.equal(ui.controlPending, false);
    assert.equal(element('#config-panel').hidden, false);
    assert.match(element('#message').textContent, /后续编辑尚未保存/);
    assert.equal(element('#save-config').disabled, false);
  });
}

test('a failed save keeps the later draft and does not claim it was stored', async () => {
  const page = pageAt();
  const {ui, context, element} = page;
  let resolveSave;
  context.fetch = () => new Promise(resolve => {resolveSave = resolve;});
  element('#order-amount').value = '2'; element('#config-form').handlers.input();
  const pending = element('#config-form').handlers.submit({preventDefault() {}});
  element('#order-amount').value = '3'; element('#config-form').handlers.input();
  resolveSave(reply({error: 'controlled save failure'}, false)); await pending;
  assert.equal(element('#order-amount').value, '3'); assert.equal(ui.configDirty, true);
  assert.equal(ui.preferences.orderAmount, profile.orderAmount);
  assert.match(element('#message').textContent, /controlled save failure/);
});

for (const [name, body] of [
  ['empty', ''], ['proxy page', '<html>offline</html>'], ['invalid object', '{}'],
]) {
  test(`a 200 ${name} response cannot replace account data or confirm a reset`, async () => {
    const {ui, context, element} = pageAt();
    const previous = ui.dashboard;
    ui.recordHead = 'g:20';
    context.fetch = async () => ({ok: true, headers: {get() {}}, async text() { return body; }});
    await element('#reset-test').handlers.click();
    assert.equal(ui.dashboard, previous);
    assert.equal(ui.recordHead, 'g:20');
    assert.equal(element('#message').className, 'error');
    assert.match(element('#message').textContent, /未确认/);
    await context.loadDashboard();
    assert.equal(ui.dashboard, previous);
    assert.ok(ui.dashboardError);
    assert.equal(element('#run-toggle').disabled, true);
  });
}

test('a successful reset clears old positions, chart, balance and catch-up cursors before polling again', async () => {
  const {ui, context, element} = pageAt();
  ui.performance = {accountId: 1, generation: 'g', points: [{at: 1000, pnl: '5'}]};
  ui.recordGeneration = 'g';
  ui.recordChangesCursor = 'g:10:20:12';
  ui.recordChangesFirstSeq = 10;
  context.applyDashboardForTest({...snapshot(1), positionCount: 1,
    positions: [{tokenId: 'abc', marketQuestion: 'OLD_POSITION', quantity: '1', targetSellPrices: []}],
    portfolio: {totalFunds: '105', availableCash: '99'},
  });
  context.drawCurve();
  assert.match(element('#positions').innerHTML, /OLD_POSITION/);
  assert.match(element('#curve-status').textContent, /有效观测/);
  const reset = {...snapshot(1), generation: 'new', portfolio: {totalFunds: '100', availableCash: '100'}};
  context.fetch = async path => {
    if (path.startsWith('/api/test/reset')) return reply(reset);
    throw new Error('offline');
  };
  await element('#reset-test').handlers.click();
  assert.equal(ui.dashboard.generation, 'new');
  assert.equal(ui.recordChangesCursor, null);
  assert.equal(ui.recordChangesFirstSeq, null);
  assert.doesNotMatch(element('#positions').innerHTML, /OLD_POSITION/);
  assert.doesNotMatch(element('#curve-status').textContent, /有效观测/);
  assert.match(element('#total-funds').textContent, /100/);
  assert.match(element('#connection-warning').textContent, /中断/);
});

test('a confirmed start updates the whole account snapshot even when the following poll fails', async () => {
  const {ui, context, element} = pageAt();
  const started = {...snapshot(1), capitalEditable: false, strategy: {status: 'RUNNING', initialCapital: '100'}};
  context.fetch = async path => {
    if (path.startsWith('/api/test/start')) return reply(started);
    throw new Error('offline');
  };
  await element('#run-toggle').handlers.click();
  assert.equal(ui.dashboard.strategy.status, 'RUNNING');
  assert.equal(element('#initial-capital').disabled, true);
  assert.match(element('#connection-warning').textContent, /中断/);
});

test('the run button cannot claim a start when the server still reports paused', async () => {
  const {ui, context, element} = pageAt();
  context.fetch = async () => reply(snapshot(1));
  await element('#run-toggle').handlers.click();
  assert.equal(ui.strategyStatus, 'PAUSED');
  assert.equal(element('#message').className, 'error');
  assert.doesNotMatch(element('#message').textContent, /已开始/);
});
