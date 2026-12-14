import {test} from 'node:test';
import assert from 'node:assert/strict';
import {pageHarness} from './ui-app-harness.mjs';

test('market diagnostics distinguish discovery, quotes, holdings, delayed depth and warnings', () => {
  const {context, element} = pageHarness();
  const dashboard = {
    executionMode: 'TEST', capture: {status: 'recording', archiveWarning: true},
    marketScan: {
      discoveryCounts: {ACCEPTED_V1: 50, ACCEPTED_V2: 6, INVALID_IDENTITY: 3},
      diagnostics: {
        byProtocol: {v2: {positions: 2, cost: '3', knownUnrealizedPnl: '-1'}},
        quoteCounts: {ASK_ABOVE_MAX: 22}, rejectionCounts: {GAME_START: 8},
        depthObservation: {delayMs: 250, byProtocol: {v2: {covered: 13}}},
        streams: {feed: {sequenceGaps: 9}}, settlementError: 'UnverifiedResolution',
      },
    },
  };
  context.renderMarketDiagnostics(dashboard);
  assert.equal(element('#market-diagnostics').hidden, false);
  assert.match(element('#protocol-summary').textContent, /V1 50 · V2 6.*录制.*结算待核查/);
  assert.match(element('#protocol-holdings').textContent, /V2.*持仓 2 笔.*-1.00U/);
  assert.match(element('#protocol-exclusions').textContent, /标识不完整 3/);
  assert.match(element('#protocol-filters').textContent, /比赛已开始 8/);
  assert.match(element('#protocol-quotes').textContent, /买价过高 22/);
  assert.match(element('#protocol-feed').textContent, /序列缺口 9/);
  assert.match(element('#protocol-depth').textContent, /V2.*深度充足 13/);
  context.renderMarketDiagnostics({...dashboard, executionMode: 'LIVE'});
  assert.equal(element('#market-diagnostics').hidden, true);
});
