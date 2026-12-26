import {test} from 'node:test';
import assert from 'node:assert/strict';
import {pageHarness} from './ui-app-harness.mjs';

test('market diagnostics distinguish discovery, quotes, holdings, delayed depth and warnings', () => {
  const {context, element} = pageHarness();
  const dashboard = {
    executionMode: 'TEST',
    marketScan: {
      discoveryCounts: {ACCEPTED_V1: 50, ACCEPTED_V2: 6, INVALID_IDENTITY: 3},
      diagnostics: {
        byProtocol: {v2: {positions: 2, cost: '3', knownUnrealizedPnl: '-1'}},
        quoteCounts: {ASK_ABOVE_MAX: 22}, rejectionCounts: {GAME_START: 8},
        depthObservation: {delayMs: 250, byProtocol: {v2: {covered: 13}}},
        streams: {feed: {sequenceGaps: 9, keepaliveTimeouts: 8, textHeartbeatTimeouts: 7, peerGoingAway: 6, transportLosses: 5, peerOtherCloses: 4, otherLocalCloses: 3, connectionSetupFailures: 2, streamOperationTimeouts: 1}}, settlementError: 'UnverifiedResolution',
      },
    },
  };
  context.renderMarketDiagnostics(dashboard);
  assert.equal(element('#market-diagnostics').hidden, false);
  assert.equal(element('#protocol-summary').textContent, '上次全量收录 V1 50 · V2 6 · 结算待核查');
  assert.match(element('#protocol-holdings').textContent, /V2.*持仓 2 笔.*-1.00U/);
  assert.match(element('#protocol-exclusions').textContent, /标识不完整 3/);
  assert.match(element('#protocol-filters').textContent, /比赛已开始 8/);
  assert.match(element('#protocol-quotes').textContent, /买价过高 22/);
  assert.match(element('#protocol-feed').textContent, /序列缺口 9/);
  assert.match(element('#protocol-feed').textContent, /协议心跳超时 8.*文本心跳超时 7.*1001 码 6.*无关闭帧 5/);
  assert.match(element('#protocol-feed').textContent, /对端其他关闭 4.*本地其他关闭 3.*建连或初次订阅失败 2.*连接内操作超时 1/);
  assert.match(element('#protocol-depth').textContent, /V2.*深度充足 13/);
  context.renderMarketDiagnostics({...dashboard, executionMode: 'LIVE'});
  assert.equal(element('#market-diagnostics').hidden, true);
});

test('market diagnostics keep socket timing separate from per-account book loss', () => {
  const {context, element} = pageHarness();
  const diagnostics = {
    byProtocol: {}, streams: {timing: {
      frames: 120, framesAtLeast100ms: 2, maxFrameMs: 153, maxPingDelayMs: 18,
    }},
    heldBookGaps: {waiting: 2, oldestWaitingMs: 740, restored: 3, maxRestoredMs: 230}
  };
  context.renderMarketDiagnostics({executionMode: 'TEST', marketScan: {diagnostics}});
  const text = element('#protocol-feed').textContent;
  assert.match(text, /至少 100 毫秒 2 \/ 120 帧/);
  assert.match(text, /心跳发送最大延迟 18 毫秒/);
  assert.match(text, /中断后恢复 3 次.*230 毫秒.*等待恢复 2 个.*740 毫秒/);
});

test('heartbeat diagnostics select the latest active group and account for missing observations', () => {
  const {context, element} = pageHarness();
  const streams = {
    feed:{keepaliveTimeouts:12, keepaliveReadPause:4, keepaliveLoopLag:3,
      keepaliveReadPauseAndLoopLag:2,keepaliveNoLocalSignal:2,scanYieldPages:3,scanYieldMs:900,
      scanHeartbeatWaits:2,scanHeartbeatMs:1250},
    groups: [
      {lastKeepaliveTimeout:{at:'2026-12-19T02:01:45+00:00',sampledReadPausedMs:850,
        maxLoopLagMs:392,loopCpuPercent:95.1,majorFaults:7,scanObserved:true}},
      {}, {lastKeepaliveTimeout:{at:'2026-12-19T01:59:41+00:00',sampledReadPausedMs:123}}
    ],
  };
  context.renderMarketDiagnostics({executionMode:'TEST',marketScan:{diagnostics:{byProtocol:{},streams}}});
  const text=element('#protocol-feed').textContent;
  assert.match(text, /读取暂停 4.*调度延迟 3.*两者同时出现 2.*未见明显本机信号 2.*观测不足 1/);
  assert.match(text, /暂停读取 850 毫秒.*调度延迟 392 毫秒.*95.1%.*主缺页 7 次.*采样时有扫描/);
  assert.match(text, /等待行情处理 3 页.*累计 900 毫秒/);
  assert.match(text, /等待心跳回复 2 次.*累计 1,?250 毫秒/);
  assert.doesNotMatch(text,/暂停读取 123/);
});

test('connection hours, scan latency and outstanding quote loss use distinct denominators', () => {
  const {context, element} = pageHarness();
  const diagnostics = {
    byProtocol: {},
    streams: {
      feed: {reconnects: 6, keepaliveTimeouts: 2},
      timing: {frames: 200, scanFrames: 0, groupSeconds: 7200, regularP99UpperMs: 0.4}
    },
    heldBookGaps: {heldSeconds: 1800, missingSeconds: 3, waiting: 1, oldestWaitingMs: 3000}
  };
  context.renderMarketDiagnostics({executionMode:'TEST',marketScan:{diagnostics}});
  const text=element('#protocol-feed').textContent;
  assert.match(text,/每组每小时.*重试 3.00 次.*超时 1.00 次/);
  assert.match(text,/扫描期间 暂无样本.*其余时间 ≤ 0.4 毫秒/);
  assert.match(text,/每仓每小时中断 6.00 秒.*恢复 P99 暂无样本/);
  assert.doesNotMatch(text,/NaN|undefined|Infinity/);
});
