import test from 'node:test';
import assert from 'node:assert/strict';
import {pageHarness, seedTestDashboard} from './ui-app-harness.mjs';

const base = Date.UTC(2026,11,31);
const hour = 3600000;
const costGap = {
  from:base+hour, through:base+hour+60000, count:2, unpricedCount:1,
  unpricedCost:'0.048', estimatedTotal:'1003.12', estimatedPnl:'3.12',
  marketIds:['123'], reasons:['UNAVAILABLE'],
};
function chart(gap = costGap) {
  const p = pageHarness();
  seedTestDashboard(p);
  p.ui.performance = {executionMode:'TEST',accountId:1,points:[
    {at:base,pnl:'-1',session:'s',bucket:0},
    {at:base+hour,pnl:null,session:'s',bucket:1,incomplete:true,sampleCount:2,
      missingCount:2,sampledFrom:base+hour,sampledThrough:base+hour+60000,gap},
  ]};
  p.context.drawCurve();
  return p;
}
const marks = p => p.element('#equity-svg').querySelectorAll('.curve-estimate');

test('TEST cost markers are separate from strict history, tone and keyboard selection', () => {
  const p = chart();
  const el = p.element;
  assert.equal(marks(p).length,1);
  assert.equal(el('#equity-svg').dataset.tone,'negative');
  assert.equal(el('#equity-svg').querySelectorAll('.curve-line').length,0);
  assert.equal(p.ui.performance.points[1].pnl,null);
  assert.match(el('#curve-status').textContent,/成本暂估.*\+3\.12U/);
  assert.match(el('#curve-gap-list').textContent,/市场停用.*\n.*最近连续缺 2 次/);
  assert.match(el('#curve-gap-list').textContent,/123/);
  el('#equity-chart').handlers.keydown({key:'ArrowLeft',shiftKey:true,preventDefault(){}});
  assert.match(el('#curve-status').textContent,/有效观测.*-1\.00U/);
  p.context.selectCurvePoint(228);
  assert.match(el('#curve-status').textContent,/成本暂估/);
  p.ui.performance.points.push({at:base+2*hour,pnl:'1',session:'s',bucket:2});
  p.ui.chartIndex=null;
  p.context.drawCurve();
  assert.equal(el('#equity-svg').querySelectorAll('.curve-line').length,0);
  assert.match(el('#curve-status').textContent,/有效观测.*1\.00U/);
});

test('a window with only estimates still shows its points, never as observed performance', () => {
  const p=chart({...costGap,estimatedPnl:'0',estimatedTotal:'1000'});
  p.ui.performance.points.shift();
  p.context.drawCurve();
  assert.equal(marks(p).length,1);
  assert.equal(p.element('#equity-svg').dataset.tone,'neutral');
  assert.match(p.element('#curve-status').textContent,/成本暂估.*0\.00U/);
  assert.match(p.element('#curve-note').textContent,/菱形/);
  p.ui.performance.points[0].sampledThrough += 60000;
  p.context.drawCurve();
  assert.equal(marks(p).length,0);
});

test('faults, legacy unknowns, account switches and LIVE cannot reveal a TEST estimate', () => {
  for (const reason of ['FAULT','FAILED_CLAIM']) {
    const p = chart({...costGap,reasons:[reason]});
    assert.equal(marks(p).length,0);
    assert.match(p.element('#curve-gap-list').textContent,/异常|待核查/);
  }
  const p = chart(null);
  assert.equal(marks(p).length,0);
  assert.equal(p.element('#curve-gaps').hidden,false);
  assert.match(p.element('#curve-gap-list').textContent,/2 次采样中缺 2 次，未记录具体原因/);
  assert.doesNotMatch(p.element('#curve-gap-list').textContent,/成本|123/);
  const live = chart();
  live.element('#curve-gaps').open=true;
  live.ui.displayMode='LIVE';
  live.context.drawCurve();
  assert.equal(marks(live).length,0);
  assert.equal(live.element('#curve-gaps').hidden,true);
  assert.equal(live.element('#curve-gap-list').textContent,'');
  assert.equal(live.element('#curve-gaps').open,false);
});

test('public API diagnostics distinguish a pending cooldown from earlier rate limits', () => {
  const {context, element} = pageHarness();
  const gammaHttp={requests:300,httpErrors:4,rateLimited:3,lastHttpStatus:429,
    lastErrorSource:'discovery',lastErrorAt:'2026-12-31T10:00:00Z',
    cooldownSeconds:3,waitMs:1900,requestsPerSecond:9};
  const dashboard={executionMode:'TEST',marketScan:{diagnostics:{byProtocol:{},gammaHttp}}};
  context.renderMarketDiagnostics(dashboard);
  assert.match(element('#protocol-summary').textContent,/接口限流等待中/);
  assert.match(element('#protocol-http').textContent,/限流 3 次/);
  assert.match(element('#protocol-http').textContent,/市场扫描 · HTTP 429/);
  gammaHttp.cooldownSeconds=0;
  context.renderMarketDiagnostics(dashboard);
  assert.doesNotMatch(element('#protocol-summary').textContent,/限流/);
  assert.match(element('#protocol-http').textContent,/HTTP 429/);
});
