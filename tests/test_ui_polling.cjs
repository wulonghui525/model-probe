'use strict';

// Run actual compact-card renderers offline, including lazy saved-artifact thumbnails.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
class Element {
  constructor(tagName = '') { this.tagName = tagName; this.children = []; this.dataset = {}; this.attributes = {}; this.listeners = {}; this.value = ''; this.checked = false; this.hidden = false; this.open = false; this.scrollTop = 0; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  setAttribute(name, value) { this.attributes[name] = value; }
  querySelectorAll(selector) { return descendants(this).filter((item) => matches(item, selector)); }
  get firstElementChild() { return this.children.find((item) => typeof item !== 'string') || null; }
  showModal() { this.open = true; this.showCount = (this.showCount || 0) + 1; }
  close() { this.open = false; this.listeners.close?.({target: this}); }
  reset() {}
}
const descendants = (item) => typeof item === 'string' ? [] : [item, ...item.children.flatMap(descendants)];
const visibleText = (item) => typeof item === 'string' ? item : item.hidden ? '' : [item.textContent || '', ...item.children.map(visibleText)].join(' ');
const matches = (item, selector) => {
  if (selector === 'input:checked') return item.tagName === 'input' && item.checked;
  if (selector.startsWith('.')) return String(item.className || '').split(/\s+/).includes(selector.slice(1));
  if (/^[a-z]+$/.test(selector)) return item.tagName === selector;
  const attribute = /^\[([^\]]+)\]$/.exec(selector)?.[1];
  if (!attribute) return false;
  if (Object.hasOwn(item.attributes || {}, attribute)) return true;
  const dataKey = attribute.startsWith('data-') ? attribute.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase()) : null;
  return dataKey !== null && Object.hasOwn(item.dataset || {}, dataKey);
};
const elements = new Map();
const document = {
  createElement: (tagName) => new Element(tagName),
  getElementById(id) {
    const mounted = [...elements.values()].flatMap(descendants).find((item) => item.id === id);
    if (mounted) return mounted;
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  },
  querySelectorAll: (selector) => [...new Set([...elements.values()].flatMap(descendants))].filter((item) => matches(item, selector)),
};
const observed = new Set();
let observeCallback;
class Observer {
  constructor(callback) { observeCallback = callback; }
  observe(element) { observed.add(element); }
  unobserve(element) { observed.delete(element); }
}
const imageRequests = [];
const imageData = (id) => 'data:image/png;base64,' + Buffer.from(id).toString('base64');
const context = vm.createContext({document, window: {monitor: {call: () => new Promise(() => {}), thumbnail: async (id) => { imageRequests.push(id); return {status:'ready',data_url:imageData(id)}; }}}, IntersectionObserver: Observer, setTimeout() {}, setInterval() {}, console});
const run = (source) => vm.runInContext(source, context);
const settle = () => new Promise((resolve) => setImmediate(resolve));
const reveal = async () => { observeCallback([...observed].map((target) => ({target,isIntersecting:true}))); await settle(); };
document.getElementById('check-fingerprint').checked = true;
document.getElementById('check-pelican').checked = true;
run(fs.readFileSync(path.join(__dirname, '../ui/app.js'), 'utf8'));

async function main() {
  run(`
  const verdict = {code:'mismatch',label:'疑似不符',tone:'danger',score:99.9,prediction_name:'gpt-5.6-luna',probability:.999,reason:'Only shown in detail'};
  const fingerprint = {id:'f1',job_id:'f1',provider_id:'p1',batch_id:'batch1',provider_name:'Provider',model:'gpt-6.1-sol',created_at:'2026-11-18T11:00:00+08:00',base_url:'https://example.test/v1',kind:'fingerprint',status:'completed',request_count:3,assessment:verdict};
  const pelican = {id:'v1',job_id:'v1',provider_id:'p1',batch_id:'batch1',provider_name:'Provider',model:'gpt-6.1-sol',kind:'pelican',status:'completed',has_html:true};
  state.snapshot.providers = [{id:'p1',name:'Provider',base_url:'https://example.test/v1',model:'gpt-6.1-sol',api:'responses',ready:true,enabled:true,assessment:verdict,latest_round:{provider_name:'Provider',created_at:'2026-11-18T11:00:00+08:00',model:'gpt-6.1-sol',base_url:'https://example.test/v1',assessment:verdict,fingerprint,pelican}}];
  state.snapshot.plans = [{id:'plan1',name:'Daily',enabled:false,mode:'daily',at:'09:00',provider_ids:[],kinds:['fingerprint']}];
  state.history = [fingerprint,pelican];
  renderProviders(); renderHistory(); renderPlans();
  `);
  const targets = ['provider-cards', 'history-cards', 'plan-list'];
  const initial = targets.map((id) => document.getElementById(id).children[0]);
  assert.equal(imageRequests.length, 0, 'offscreen thumbnails must not request rendering');
  assert.ok([...observed].every((item) => item.tagName === 'button' && !item.hidden), 'lazy observer must watch a visible artwork container, not a hidden image');
  await reveal();
  assert.deepEqual(imageRequests, ['v1'], 'same saved artifact is requested once across views');
  const images = descendants(document.getElementById('provider-cards')).filter((item) => item.tagName === 'img');
  assert.equal(images[0].src, imageData('v1'));
  assert.equal(images[0].hidden, false);
  run('renderProviders(); renderHistory(); renderPlans();');
  targets.forEach((id, index) => assert.equal(document.getElementById(id).children[0], initial[index], `${id}: unchanged poll replaced controls`));
  assert.equal(document.getElementById('history-cards').children.length, 1, 'same provider and batch form one card');
  const content = visibleText(document.getElementById('provider-cards'));
  for (const expected of ['Provider','API','https://example.test/v1','疑似不符','gpt-6.1-sol','gpt-5.6-luna','库内匹配度','监测模型','提交时间','2026/11/18']) assert.ok(content.includes(expected), `missing compact card field: ${expected}`);
  assert.ok(!content.includes('Only shown in detail') && !content.includes('最近 5 轮'), 'card must omit long evidence and recent history');
  run(`
  state.selected.add('p1'); renderProviders();
  state.history[0] = {...fingerprint,status:'running',assessment:{code:'running',label:'检测中',tone:'info',score:null}}; renderHistory();
  state.snapshot.plans[0].enabled = true; renderPlans();
  `);
  targets.forEach((id, index) => assert.notEqual(document.getElementById(id).children[0], initial[index], `${id}: visible updates must render`));
  await reveal();
  assert.deepEqual(imageRequests, ['v1'], 'rerender must reuse the thumbnail cache');
  assert.match(document.getElementById('monitor-all').textContent, /4 次/);
  // A later pelican-only round uses its own artwork and never borrows an earlier fingerprint.
  run(`
  state.snapshot.providers[0].latest_round = {provider_name:'Provider',model:'gpt-6.1-sol',pelican:{...pelican,id:'v2',job_id:'v2',batch_id:'batch2'},assessment:{code:'untested',label:'本轮未测指纹',tone:'muted',score:null}};
  renderProviders();
  `);
  await reveal();
  assert.deepEqual(imageRequests, ['v1','v2']);
  const currentImage = descendants(document.getElementById('provider-cards')).find((item) => item.tagName === 'img');
  assert.equal(currentImage.src, imageData('v2'));
  const pelicanOnly = visibleText(document.getElementById('provider-cards'));
  assert.match(pelicanOnly, /本轮未测指纹/);
  assert.ok(!pelicanOnly.includes('99.9') && !pelicanOnly.includes('gpt-5.6-luna'), 'later round must not reuse an earlier fingerprint');
  // No HTML means no fabricated picture and no thumbnail request.
  run('state.snapshot.providers[0].latest_round.pelican = null; renderProviders();');
  await reveal();
  assert.equal(descendants(document.getElementById('provider-cards')).filter((item) => item.tagName === 'img').length, 0);
  assert.match(visibleText(document.getElementById('provider-cards')), /未生成鹈鹕/);
  assert.deepEqual(imageRequests, ['v1','v2']);
  document.getElementById('verdict-filter').value = 'mismatch';
  run('renderProviders();');
  assert.equal(document.getElementById('provider-cards').children.length, 0);
  assert.match(visibleText(document.getElementById('overview-stats')), /未监测 1/);
  // Different providers or batches remain separate rounds; filtered types aren't described as failures.
  run(`state.history = [fingerprint,pelican,{...fingerprint,id:'f2',provider_id:'p2',provider_name:'Other'}, {...fingerprint,id:'f3',batch_id:'batch2'}]; renderHistory();`);
  assert.equal(document.getElementById('history-cards').children.length, 3);
  run('state.history = [pelican]; renderHistory();');
  const filtered = visibleText(document.getElementById('history-cards'));
  assert.match(filtered, /当前筛选未包含指纹/);
  assert.ok(!filtered.includes('本轮未测指纹'), 'filtered-out tests must not imply they were never run');
  // Present the configured member of a matching reference group without rewriting the original evidence.
  run(`
  const grouped = {code:'grouped',label:'无法区分',tone:'warning',score:null,prediction_name:'gpt-6-astra/6.1-sol',probability:.999};
  state.history = [{...fingerprint,assessment:grouped}]; renderHistory();
  `);
  const groupedCard = visibleText(document.getElementById('history-cards'));
  assert.match(groupedCard, /同组匹配/);
  assert.match(groupedCard, /gpt-6\.1-sol/);
  assert.match(groupedCard, /参考组匹配度/);
  assert.ok(!groupedCard.includes('无法区分') && !groupedCard.includes('gpt-6-astra/6.1-sol'));
  assert.equal(run('grouped.prediction_name'), 'gpt-6-astra/6.1-sol');

  // A provider stays where CCSwitch placed it as new work starts and its verdict changes.
  document.getElementById('verdict-filter').value = '';
  run(`
  const stableBase = {...state.snapshot.providers[0], latest_round:null};
  state.snapshot.providers = [
    {...stableBase,id:'stable-a',name:'Zulu',assessment:{code:'match',label:'支持预期',tone:'success',score:0}},
    {...stableBase,id:'stable-b',name:'Alpha',assessment:verdict},
    {...stableBase,id:'stable-c',name:'Beta',assessment:{code:'untested',label:'尚未监测',tone:'muted',score:null}}
  ];
  renderProviders();
  `);
  const cardNames = () => document.getElementById('provider-cards').children.map((card) => descendants(card).find((item) => item.tagName === 'h3').textContent);
  assert.deepEqual(cardNames(), ['Zulu','Alpha','Beta'], 'risk and names must not reorder the inventory');
  run(`state.snapshot.providers[0].assessment={code:'running',label:'检测中',tone:'info',score:null}; state.snapshot.providers[1].assessment={code:'match',label:'支持预期',tone:'success',score:0}; renderProviders();`);
  assert.deepEqual(cardNames(), ['Zulu','Alpha','Beta'], 'starting a test must not move its card');

  // Enabled providers lead, while each group keeps its source order across result updates.
  run(`
  state.snapshot.providers = [
    {...stableBase,id:'mixed-a',name:'A',enabled:false,assessment:verdict},
    {...stableBase,id:'mixed-b',name:'B',enabled:true,assessment:{code:'untested',label:'尚未监测',tone:'muted',score:null}},
    {...stableBase,id:'mixed-c',name:'C',enabled:true,assessment:verdict},
    {...stableBase,id:'mixed-d',name:'D',enabled:false,assessment:{code:'untested',label:'尚未监测',tone:'muted',score:null}}
  ];
  renderProviders();
  `);
  assert.deepEqual(cardNames(), ['B','C','A','D'], 'enabled providers must appear before disabled providers');
  run(`state.snapshot.providers[1].assessment={code:'running',label:'检测中',tone:'info',score:null}; state.snapshot.providers[2].assessment={...verdict,score:100}; renderProviders();`);
  assert.deepEqual(cardNames(), ['B','C','A','D'], 'running status and mismatch scores must not move cards within either enabled group');
  run('state.snapshot.providers[0].enabled=true; state.snapshot.providers[1].enabled=false; renderProviders();');
  assert.deepEqual(cardNames(), ['A','C','B','D'], 'only enablement changes move a card between groups, keeping source order within both groups');

  // CCSwitch's current choice leads even when its monitoring switch is off.
  run(`
  state.snapshot.providers[0].enabled = false;
  state.snapshot.providers[1].enabled = true;
  state.snapshot.providers[3].current = true;
  renderProviders();
  `);
  assert.deepEqual(cardNames(), ['D','B','C','A'], 'current CCSwitch provider must lead, followed by stable enabled and disabled groups');
  run('state.snapshot.providers[1].assessment=verdict; state.snapshot.providers[2].assessment={code:"running",label:"检测中",tone:"info",score:null}; renderProviders();');
  assert.deepEqual(cardNames(), ['D','B','C','A'], 'result updates must not displace the current provider or reorder its peers');
  run('state.snapshot.providers[3].current=false; state.snapshot.providers[2].current=true; renderProviders();');
  assert.deepEqual(cardNames(), ['C','B','A','D'], 'switching CCSwitch current provider must update the leader and preserve other source ordering');

  // One card action cancels both active tasks from this round, leaving other work alone.
  run(`
  const activeAssessment = {code:'running',label:'检测中',tone:'info',score:null};
  const activeFingerprint = {...fingerprint,id:'cancel-f',job_id:'cancel-f',batch_id:'cancel-round',status:'running',started_at:'2026-11-18T12:00:00+08:00',assessment:activeAssessment};
  const activePelican = {...pelican,id:'cancel-v',job_id:'cancel-v',batch_id:'cancel-round',status:'queued',has_html:false};
  const activeRound = {provider_id:'p1',provider_name:'Provider',batch_id:'cancel-round',created_at:'2026-11-18T11:59:50+08:00',started_at:'2026-11-18T12:00:00+08:00',model:'gpt-6.1-sol',fingerprint:activeFingerprint,pelican:activePelican,assessment:activeAssessment};
  state.snapshot.providers = [{...stableBase,id:'p1',name:'Provider',latest_round:activeRound}];
  state.snapshot.jobs = [activeFingerprint,activePelican,{...activeFingerprint,id:'other-provider',job_id:'other-provider',provider_id:'p2'},{...activeFingerprint,id:'other-round',job_id:'other-round',batch_id:'older-round'}];
  renderProviders();
  `);
  const activeCard = document.getElementById('provider-cards').children[0];
  const activeButtons = descendants(activeCard).filter((item) => item.tagName === 'button');
  const cancelButtons = activeButtons.filter((item) => String(item.textContent).startsWith('取消'));
  assert.equal(cancelButtons.length, 1, 'a round with two active tests must have one cancellation control');
  assert.equal(cancelButtons[0].textContent, '取消本轮');
  assert.equal(activeButtons.find((item) => /^监测(?:中)?$/.test(item.textContent)).disabled, true, 'an active round cannot be started again from its card');
  assert.match(visibleText(activeCard), /开始时间/);
  const activeTimer = descendants(activeCard).find((item) => String(item.className).split(/\s+/).includes('timing-elapsed'));
  assert.ok(activeTimer, 'running time needs its own visible timer');
  const started = Date.parse('2026-11-18T12:00:00+08:00');
  context.timerNow = started + 65000;
  run('updateRoundTimers(timerNow)');
  assert.match(activeTimer.textContent, /已用时/);
  const firstTick = activeTimer.textContent;
  context.timerNow += 2000;
  run('updateRoundTimers(timerNow)');
  assert.notEqual(activeTimer.textContent, firstTick, 'elapsed time must advance while polling data stays unchanged');
  assert.equal(document.getElementById('provider-cards').children[0], activeCard, 'clock updates must not replace the card or its controls');

  const calls = [];
  context.window.monitor.call = async (method, params) => {
    calls.push({method,params});
    if (method === 'snapshot') return run('state.snapshot');
    if (method === 'cancel') return {cancelled:1};
    throw new Error(`Unexpected test call: ${method}`);
  };
  run('state.refreshing=false;');
  await cancelButtons[0].listeners.click({currentTarget:cancelButtons[0]});
  await settle();
  const cancellationIds = calls.filter((item) => item.method === 'cancel').map((item) => item.params.job_id).sort();
  assert.deepEqual(cancellationIds, ['cancel-f','cancel-v'], 'cancel must target only this round, never all tasks or another round');
  calls.length = 0;
  run('state.history=[activeFingerprint]; renderHistory();');
  const filteredRound = document.getElementById('history-cards').children[0];
  const filteredCancel = descendants(filteredRound).find((item) => item.tagName === 'button' && item.textContent === '取消本轮');
  assert.ok(filteredCancel, 'a filtered history round still needs one round cancellation action');
  await filteredCancel.listeners.click({currentTarget:filteredCancel});
  await settle();
  assert.deepEqual(calls.filter((item) => item.method === 'cancel').map((item) => item.params.job_id).sort(), ['cancel-f','cancel-v'], 'hiding the pelican with a history filter must not leave its queued request running');

  // Queue time is distinct from execution time, and a finished round's clock stays fixed.
  run(`
  state.snapshot.providers[0].latest_round = {...activeRound,started_at:null,fingerprint:{...activeFingerprint,status:'queued',started_at:null},pelican:activePelican}; renderProviders();
  `);
  const queuedCard = document.getElementById('provider-cards').children[0];
  assert.match(visibleText(queuedCard), /提交时间/);
  assert.match(visibleText(queuedCard), /排队中/);
  assert.ok(!visibleText(queuedCard).includes('已用时'), 'queued work has no execution duration yet');
  run(`
  state.snapshot.providers[0].latest_round = {...activeRound,finished_at:'2026-11-18T12:01:05+08:00',fingerprint:{...activeFingerprint,status:'completed',finished_at:'2026-11-18T12:00:30+08:00',elapsed_seconds:30},pelican:{...activePelican,status:'completed',started_at:'2026-11-18T12:00:30+08:00',finished_at:'2026-11-18T12:01:05+08:00',elapsed_seconds:35}}; renderProviders();
  `);
  const completedCard = document.getElementById('provider-cards').children[0];
  const completedTimer = descendants(completedCard).find((item) => String(item.className).split(/\s+/).includes('timing-elapsed'));
  assert.match(completedTimer.textContent, /总耗时/);
  const finishedText = completedTimer.textContent;
  context.timerNow += 3600000;
  run('updateRoundTimers(timerNow)');
  assert.equal(completedTimer.textContent, finishedText, 'a completed duration must not keep increasing');

  // Token summaries combine only the two visible checks in this round, including filtered history.
  const tokenSummary = (card) => descendants(card).find((item) => String(item.className).split(/\s+/).includes('card-token-usage'));
  const currentTokenSummary = () => tokenSummary(document.getElementById('provider-cards').children[0]);
  run(`
  const tokenFingerprint = {...fingerprint,id:'token-f',job_id:'token-f',batch_id:'token-round',usage:{input_tokens:1200,output_tokens:300,total_tokens:1500,request_count:3,reported_requests:3,complete:true}};
  const tokenPelican = {...pelican,id:'token-v',job_id:'token-v',batch_id:'token-round',has_html:false,request_count:1,usage:{input_tokens:100,output_tokens:400,total_tokens:500,request_count:1,reported_requests:1,complete:true}};
  const tokenRound = {provider_id:'p1',provider_name:'Provider',batch_id:'token-round',model:'gpt-6.1-sol',fingerprint:tokenFingerprint,pelican:tokenPelican,assessment:verdict};
  state.snapshot.providers = [{...stableBase,id:'p1',name:'Provider',latest_round:tokenRound}];
  state.snapshot.jobs = [];
  state.history = [tokenFingerprint,tokenPelican,{...tokenFingerprint,id:'token-old',batch_id:'older-token-round',usage:{total_tokens:9000,request_count:3,reported_requests:3,complete:true}}];
  renderProviders(); renderHistory();
  `);
  assert.match(visibleText(currentTokenSummary()).trim(), /本轮 Token 2,000/);
  assert.match(currentTokenSummary().title, /4\/4 次请求返回用量/);
  assert.deepEqual(document.getElementById('history-cards').children.map((card) => visibleText(tokenSummary(card)).trim()), ['本轮 Token 2,000','本轮 Token 9,000'], 'each historical round must keep its own token subtotal');
  run('state.history=[tokenPelican]; renderHistory();');
  assert.equal(visibleText(tokenSummary(document.getElementById('history-cards').children[0])).trim(), '本轮 Token 500', 'a kind filter must count only the included check');
  run(`state.snapshot.providers[0].latest_round={...tokenRound,fingerprint:null}; renderProviders();`);
  assert.equal(visibleText(currentTokenSummary()).trim(), '本轮 Token 500', 'a pelican-only round must not borrow a fingerprint token total');

  // Reported partial data, missing data and a reported zero have different meanings.
  run(`
  tokenRound.fingerprint={...tokenFingerprint,usage:{...tokenFingerprint.usage,reported_requests:2,complete:false}};
  state.snapshot.providers[0].latest_round=tokenRound; renderProviders();
  `);
  assert.match(visibleText(currentTokenSummary()).trim(), /2,000（部分）/);
  assert.match(currentTokenSummary().title, /3\/4 次请求返回用量/);
  run('tokenRound.fingerprint={...tokenFingerprint,usage:null}; tokenRound.pelican={...tokenPelican,usage:null}; renderProviders();');
  assert.equal(visibleText(currentTokenSummary()).trim(), '本轮 Token 未返回', 'sent requests without usage must not look like zero usage');
  run(`
  tokenRound.fingerprint={...tokenFingerprint,usage:{total_tokens:0,request_count:3,reported_requests:3,complete:true}};
  tokenRound.pelican={...tokenPelican,usage:{total_tokens:0,request_count:1,reported_requests:1,complete:true}};
  renderProviders();
  `);
  assert.equal(visibleText(currentTokenSummary()).trim(), '本轮 Token 0', 'an explicitly reported zero remains a valid total');
  run('tokenRound.fingerprint={...tokenFingerprint,status:"running"}; tokenRound.pelican=tokenPelican; renderProviders();');
  assert.match(visibleText(currentTokenSummary()).trim(), /2,000（累计）/, 'a running round must describe its reported total as cumulative');

  // Existing detail rendering exposes input/output separately, without a model connection.
  document.getElementById('detail-dialog').open = true;
  context.window.monitor.call = async (method) => {
    assert.equal(method, 'detail');
    return run('({job:tokenFingerprint,usage:tokenFingerprint.usage,replies:[]})');
  };
  await run('showDetail("token-f")');
  const tokenDetails = visibleText(document.getElementById('detail-content'));
  assert.ok(tokenDetails.includes('输入 Token（已报告） 1,200') && tokenDetails.includes('输出 Token（已报告） 300'), 'details must distinguish input and output token counts');

  // An open active detail follows saved request evidence without losing the user's reading position.
  const detailDialog = document.getElementById('detail-dialog');
  const detailContent = document.getElementById('detail-content');
  detailDialog.close();
  const liveJob = run('({...fingerprint,id:"live-detail",status:"queued",request_count:0,assessment:null})');
  let detailResponse = {job: liveJob, attempts: [], replies: []};
  let detailReads = 0;
  context.window.monitor.call = async (method) => {
    if (method === 'snapshot') return run('state.snapshot');
    assert.equal(method, 'detail');
    detailReads++;
    return detailResponse;
  };
  run('state.page="providers"; state.refreshing=false;');
  await run('showDetail("live-detail")');
  assert.equal(detailDialog.open, true);
  assert.match(visibleText(detailContent), /实际请求\s+0 次/);
  const waitingRecords = document.getElementById('detail-request-records');
  assert.equal(waitingRecords.tagName, 'details', 'queued detail must show a request section before the first attempt');
  assert.match(visibleText(waitingRecords), /等待发送请求/);
  waitingRecords.open = true;
  detailDialog.scrollTop = 135;
  detailResponse = {job: {...liveJob, status: 'running', request_count: 1}, attempts: [{sample: 1, attempt: 1, http_status: 200, response_status: 'streaming'}], replies: [{label: '样本 1', text: 'partial response received'}]};
  await run('refresh()');
  assert.equal(detailReads, 2, 'snapshot polling must refresh an open active detail');
  assert.match(visibleText(detailContent), /实际请求\s+1 次/);
  const runningRecords = document.getElementById('detail-request-records');
  assert.match(visibleText(runningRecords), /"http_status": 200/);
  assert.match(visibleText(detailContent), /partial response received/);
  assert.equal(runningRecords.open, true, 'request records must remain expanded after live evidence changes');
  assert.equal(detailDialog.scrollTop, 135, 'live refresh must preserve the dialog scroll position');
  const runningContent = detailContent.children[0];
  await run('refresh()');
  assert.equal(detailContent.children[0], runningContent, 'an identical active detail response must not replace its content');

  detailResponse = {...detailResponse, job: {...detailResponse.job, status: 'completed'}, replies: [{label: '样本 1', text: 'complete response'}]};
  await run('refresh()');
  assert.match(visibleText(detailContent), /complete response/);
  const completedDetail = detailContent.children[0];
  const completedReads = detailReads;
  await run('refresh()');
  assert.equal(detailReads, completedReads, 'completed detail must stop polling its evidence');
  assert.equal(detailContent.children[0], completedDetail);

  // Closing the dialog while a poll is pending must not reopen it on a late response.
  detailResponse = {...detailResponse, job: {...liveJob, status: 'running', request_count: 1}};
  await run('showDetail("live-detail")');
  let finishDetailRead;
  context.window.monitor.call = async (method) => {
    if (method === 'snapshot') return run('state.snapshot');
    assert.equal(method, 'detail');
    return new Promise((resolve) => { finishDetailRead = resolve; });
  };
  const pendingDetailPoll = run('refresh()');
  await settle();
  assert.equal(typeof finishDetailRead, 'function');
  detailDialog.close();
  const closedContent = detailContent.children[0];
  const showCount = detailDialog.showCount;
  finishDetailRead({...detailResponse, replies: [{text: 'late response after closing'}]});
  await pendingDetailPoll;
  assert.equal(detailDialog.open, false, 'a late poll must respect the closed dialog');
  assert.equal(detailDialog.showCount, showCount, 'a late poll must not call showModal again');
  assert.equal(detailContent.children[0], closedContent, 'closed detail content must not be replaced by a late poll');

  const pendingOpenings = [];
  context.window.monitor.call = (method, params) => {
    assert.equal(method, 'detail');
    return new Promise((resolve) => pendingOpenings.push({id: params.id, resolve}));
  };
  const olderOpening = run('showDetail("older-detail")');
  const newerOpening = run('showDetail("newer-detail")');
  pendingOpenings[1].resolve({job: {...liveJob, id: 'newer-detail', provider_name: 'Newer provider'}, attempts: [], replies: []});
  await newerOpening;
  const newestContent = detailContent.children[0];
  pendingOpenings[0].resolve({job: {...liveJob, id: 'older-detail', provider_name: 'Older provider'}, attempts: [], replies: []});
  await olderOpening;
  assert.equal(run('state.detail.job.id'), 'newer-detail', 'an older detail request must not overwrite the newly selected job');
  assert.equal(detailContent.children[0], newestContent);

  // A supplier dialog restores only that supplier's last choice and catalog.
  const nativeEffort = document.getElementById('monitor-effort');
  let nativeEffortValue = '';
  Object.defineProperty(nativeEffort, 'value', {
    get() { return nativeEffortValue; },
    set(value) { nativeEffortValue = this.children.some((item) => item.value === value) ? value : ''; }
  });
  const settingsCalls = [];
  let copied = '';
  context.window.monitor.copyText = async (value) => { copied = value; };
  context.window.monitor.call = async (method, params) => {
    settingsCalls.push({method, params: JSON.parse(JSON.stringify(params))});
    if (method === 'snapshot') return run('state.snapshot');
    if (method === 'provider_models') return {provider_id:params.provider_id,source:'api',message:'Supplier model list',reference_ready:params.provider_id==='p1',reference_models:{'chosen-model':'grouped','custom-p1':'listed'},models:params.provider_id === 'p1' ? [{id:'chosen-model',label:'Chosen',efforts:['high','xhigh'],reference:'grouped'}] : [{id:'other-model',label:'Other',efforts:['low'],reference:'unknown'}]};
    if (method === 'start') {
      context.lastSubmission = params;
      run(`for (const provider of state.snapshot.providers) if (lastSubmission.provider_options?.[provider.id]) provider.monitor_settings=lastSubmission.provider_options[provider.id];`);
      return {job_ids: ['settings-check']};
    }
    if (method === 'save_plan') return params;
    if (method === 'run_plan') return {job_ids: ['plan-check']};
    if (method === 'detail') return {job: {...run('fingerprint'), model:'chosen-model', reasoning_effort:'xhigh', configured_model:'gpt-6.1-sol', configured_reasoning_effort:'high', model_source:'override', reasoning_source:'override'}, replies: [], attempts: []};
    throw new Error(`Unexpected settings call: ${method}`);
  };
  run(`
  state.refreshing = false; state.page = 'providers';
  state.snapshot.providers = [
    {...stableBase,id:'p1',name:'Provider',enabled:true,ready:true,reasoning_effort:'high',latest_round:null,monitor_settings:{model_override:'chosen-model',reasoning_effort:'xhigh'}},
    {...stableBase,id:'p2',name:'Other',enabled:true,ready:true,latest_round:null,monitor_settings:{model_override:'other-model',reasoning_effort:'low'}}
  ];
  state.snapshot.jobs = []; state.selected.clear(); state.selected.add('p1');state.selected.add('p2');
  renderOverview(); renderProviders();
  `);
  const monitorOne = descendants(document.getElementById('provider-cards')).find((item) => item.tagName === 'button' && item.textContent === '监测');
  await monitorOne.listeners.click();
  assert.equal(document.getElementById('monitor-dialog').open, true);
  assert.equal(settingsCalls.filter((item) => item.method === 'start').length, 0, 'opening settings must not start generation');
  assert.equal(document.getElementById('monitor-model').value, 'chosen-model');
  assert.equal(document.getElementById('monitor-effort').value, 'xhigh');
  assert.deepEqual(document.getElementById('monitor-model').children.map((item) => item.value), ['chosen-model','__custom__']);
  assert.match(visibleText(document.getElementById('monitor-model')), /合并类别/);
  assert.match(document.getElementById('monitor-reference-help').textContent, /不能区分组内模型/);
  assert.ok(!document.getElementById('monitor-effort').children.some((item) => item.value === 'low'), 'declared efforts must be specific to the selected model');
  document.getElementById('monitor-model').value = '__custom__';
  document.getElementById('monitor-model').listeners.change();
  document.getElementById('monitor-custom-model').value = ' custom-p1 ';
  document.getElementById('monitor-custom-model').listeners.input();
  assert.match(document.getElementById('monitor-reference-help').textContent, /已收录此模型/);
  document.getElementById('monitor-custom-model').value = 'unknown-model';
  document.getElementById('monitor-custom-model').listeners.input();
  assert.match(document.getElementById('monitor-reference-help').textContent, /未收录此模型/);
  document.getElementById('monitor-custom-model').value = ' custom-p1 ';
  document.getElementById('monitor-custom-model').listeners.input();
  assert.equal(document.getElementById('monitor-custom-field').hidden, false);
  document.getElementById('monitor-effort').value = 'high';
  await run('refresh()');
  assert.equal(document.getElementById('monitor-custom-model').value, ' custom-p1 ', 'polling must preserve edits in the supplier dialog');
  await document.getElementById('monitor-form').listeners.submit({preventDefault() {}});
  assert.deepEqual(settingsCalls.findLast((item) => item.method === 'start').params, {provider_ids:['p1'],kinds:['fingerprint','pelican'],provider_options:{p1:{model_override:'custom-p1',reasoning_effort:'high'}}});
  assert.equal(document.getElementById('monitor-dialog').open, false);
  await run('openMonitor("p2")');
  assert.equal(document.getElementById('monitor-model').value, 'other-model');
  assert.equal(document.getElementById('monitor-effort').value, 'low');
  assert.match(document.getElementById('monitor-reference-help').textContent, /尚未加载/);
  assert.deepEqual(document.getElementById('monitor-model').children.map((item) => item.value), ['other-model','__custom__']);
  document.getElementById('monitor-model').value = 'cancelled-change';
  document.getElementById('monitor-dialog').close();
  await run('openMonitor("p2")');
  assert.equal(document.getElementById('monitor-model').value, 'other-model', 'cancelling must not remember unsent changes');
  document.getElementById('monitor-dialog').close();
  await run('openMonitor("p1")');
  assert.equal(document.getElementById('monitor-model').value, 'custom-p1');
  assert.equal(document.getElementById('monitor-effort').value, 'high', 'reopening must use the saved supplier choice');
  document.getElementById('monitor-dialog').close();
  await document.getElementById('monitor-selected').listeners.click();
  await document.getElementById('monitor-all').listeners.click();
  const batchSubmissions = settingsCalls.filter((item) => item.method === 'start').slice(-2);
  for (const submission of batchSubmissions) assert.deepEqual(submission.params, {provider_ids:['p1','p2'],kinds:['fingerprint','pelican']}, 'batch actions must delegate each supplier default to the backend');

  // A delayed list from a previous supplier must not replace the new supplier's choices.
  const savedCall = context.window.monitor.call;
  const pendingModels = [];
  context.window.monitor.call = (method, params) => method === 'provider_models' ? new Promise((resolve) => pendingModels.push({id:params.provider_id,resolve})) : savedCall(method,params);
  const firstModels = run('openMonitor("p1")');
  const secondModels = run('openMonitor("p2")');
  pendingModels[1].resolve({models:[{id:'other-model',label:'Other',efforts:['low']}],message:'Other models'});
  await secondModels;
  pendingModels[0].resolve({models:[{id:'stale-model',label:'Old',efforts:[]}],message:'Old models'});
  await firstModels;
  assert.deepEqual(document.getElementById('monitor-model').children.map((item) => item.value), ['other-model','__custom__']);
  document.getElementById('monitor-dialog').close();
  context.window.monitor.call = savedCall;

  run("state.history=[{...fingerprint,reasoning_effort:'xhigh'}]; renderHistory();");
  assert.match(visibleText(document.getElementById('history-cards')), /推理 · xhigh/);
  run('state.history=[fingerprint]; renderHistory();');
  assert.match(visibleText(document.getElementById('history-cards')), /推理 · 未记录/);
  await run('showDetail("f1")');
  assert.match(visibleText(detailContent), /推理强度\s+xhigh/);
  assert.match(visibleText(detailContent), /供应商默认模型\s+gpt-6\.1-sol/);
  assert.match(visibleText(detailContent), /模型来源\s+本次指定/);
  await document.getElementById('copy-detail').listeners.click();
  assert.match(copied, /请求模型：chosen-model\n推理强度：xhigh/);

  const beforePlanEdit = settingsCalls.length;
  run(`openPlan({id:'plan-settings',name:'Custom',mode:'daily',at:'09:00',enabled:false,provider_ids:['p1'],kinds:['fingerprint'],model_override:'plan-model',reasoning_effort:'low'});`);
  assert.equal(settingsCalls.length, beforePlanEdit, 'editing a plan must not start model traffic');
  assert.equal(document.getElementById('plan-model').value, 'plan-model');
  assert.equal(document.getElementById('plan-effort').value, 'low');
  await document.getElementById('plan-form').listeners.submit({preventDefault() {}});
  const saved = settingsCalls.findLast((item) => item.method === 'save_plan').params;
  assert.equal(saved.model_override, 'plan-model');
  assert.equal(saved.reasoning_effort, 'low');
  assert.deepEqual(saved.provider_ids, ['p1']);
  assert.equal(run('state.snapshot.providers[0].monitor_settings.reasoning_effort'), 'high', 'plan edits must not change the supplier choice');
  context.savedPlan = saved;
  run('state.snapshot.plans=[savedPlan]; renderPlans();');
  assert.match(visibleText(document.getElementById('plan-list')), /模型：plan-model · 思考：low/);
  const planToggle = descendants(document.getElementById('plan-list')).find((item) => item.tagName === 'button' && item.attributes.role === 'switch');
  await planToggle.listeners.click();
  assert.equal(settingsCalls.findLast((item) => item.method === 'save_plan').params.reasoning_effort, 'low', 'toggling must preserve plan parameters');
  run('openPlan();');
  assert.equal(document.getElementById('plan-model').value, '');
  assert.equal(document.getElementById('plan-effort').value, 'inherit');
  assert.equal(document.getElementById('plan-settings-mode').value, 'provider', 'new plans follow each supplier choice');
  assert.equal(document.getElementById('plan-fixed-settings').hidden, true);
  // Local creation never reads a Key back, and failed/closed forms clear entered credentials.
  run(`state.snapshot.providers.push({...stableBase,id:'local:demo',name:'Local',provider_source:'local',enabled:false,monitor_settings:{model_override:'chosen-model',reasoning_effort:'high'}}); renderProviders(); openProvider('local:demo');`);
  assert.equal(document.getElementById('provider-key').value, '');
  assert.equal(document.getElementById('provider-key').required, false);
  assert.equal(document.getElementById('provider-enabled').checked, false);
  assert.match(visibleText(document.getElementById('provider-cards')), /手工/);
  document.getElementById('provider-key').value = 'offline-ui-key';
  document.getElementById('provider-dialog').close();
  assert.equal(document.getElementById('provider-key').value, '');
  run('openProvider();');
  assert.equal(document.getElementById('provider-key').required, true);
  assert.equal(document.getElementById('provider-enabled').checked, false);
  document.getElementById('provider-key').value = 'offline-ui-key';
  context.window.monitor.saveProvider = async (params) => { assert.equal(params.api_key, 'offline-ui-key'); throw new Error('offline save failure'); };
  await document.getElementById('provider-form').listeners.submit({preventDefault() {}});
  assert.equal(document.getElementById('provider-key').value, '');
  assert.match(document.getElementById('provider-form-error').textContent, /offline save failure/);
  assert.equal(document.getElementById('provider-dialog').open, true);
  run(`state.snapshot.history_providers=[{id:'removed',name:'Removed provider',provider_source:'local'}];renderOverview();openPlan({id:'keep-missing',name:'Fixed',mode:'daily',at:'09:00',provider_ids:['removed'],kinds:['pelican']});`);
  assert.ok(document.getElementById('history-provider').children.some((item) => item.value === 'removed'));
  assert.ok(descendants(document.getElementById('plan-provider-list')).some((item) => item.value === 'removed' && item.checked), 'editing a fixed plan must retain removed supplier references');
  // History pagination keeps global totals and stays on the selected page during snapshot polling.
  const historyCalls = [];
  const historyResponse = (page, id = 'paged') => ({items: [
    {...run('fingerprint'), id: `${id}-f`, batch_id: id}, {...run('pelican'), id: `${id}-v`, batch_id: id}
  ], stats: {total:86,completed:86,request_count:172,usage:{total_tokens:1720,request_count:172,reported_requests:172,complete:true}},
  pagination:{page,page_size:20,total_rounds:43,total_pages:3}});
  context.window.monitor.call = async (method, params) => {
    if (method === 'snapshot') return run('state.snapshot');
    assert.equal(method, 'history');
    historyCalls.push(JSON.parse(JSON.stringify(params)));
    return historyResponse(params.page);
  };
  run(`state.page='history';state.refreshing=false;state.historyPage=1;state.detail=null;`);
  await run('refreshHistory(2)');
  assert.equal(historyCalls.at(-1).page, 2);
  assert.equal(document.getElementById('history-cards').children.length, 1, 'same-round tests must render as one card');
  assert.equal(document.getElementById('history-round-count').textContent, '43', 'heading total must not show just the current page');
  assert.match(document.getElementById('history-page-info').textContent, /21–40 轮，共 43 轮/);
  assert.match(document.getElementById('history-stats').textContent, /86 项检测.*1,720/);
  await run('refresh()');
  assert.equal(historyCalls.at(-1).page, 2, 'background polling must not return to the first page');
  await document.getElementById('history-next').listeners.click();
  assert.equal(historyCalls.at(-1).page, 3);
  assert.equal(document.getElementById('history-next').disabled, true);
  assert.match(document.getElementById('history-page-info').textContent, /41–43/);
  document.getElementById('history-kind').value = 'pelican';
  await document.getElementById('history-kind').listeners.change();
  assert.equal(historyCalls.at(-1).page, 1, 'changing filters must reset pagination');
  assert.equal(historyCalls.at(-1).kind, 'pelican');
  assert.equal(document.getElementById('history-prev').disabled, true);
  await document.getElementById('history-next').listeners.click();
  await document.getElementById('history-prev').listeners.click();
  assert.equal(historyCalls.at(-1).page, 1);
  const pendingHistory = [];
  context.window.monitor.call = (method, params) => {
    assert.equal(method, 'history');
    return new Promise(resolve => pendingHistory.push({params, resolve}));
  };
  const olderHistory = run('refreshHistory(2)');
  const newerHistory = run('refreshHistory(1)');
  pendingHistory[1].resolve(historyResponse(1, 'new-filter'));
  await newerHistory;
  pendingHistory[0].resolve(historyResponse(2, 'stale-filter'));
  await olderHistory;
  assert.equal(run('state.historyPage'), 1, 'late response must not overwrite newer filters/page');
  assert.equal(run('state.history[0].batch_id'), 'new-filter');
  context.window.monitor.call = async () => { throw new Error('offline page failure'); };
  await run('refreshHistory(2)');
  assert.equal(run('state.historyPage'), 1, 'a failed page request must keep navigation tied to displayed records');
  // New bank metadata changes open-dialog labels without discarding the chosen model or effort.
  run(`
    state.page='providers';state.refreshing=false;
    providerModels=[{id:'gpt-6.2-sol',label:'gpt-6.2-sol',efforts:['high','xhigh']}];
    referenceModels={};state.snapshot.engine={reference:{ready:true,models:{},built_at:'old',model_count:70}};
    $('monitor-custom-model').value='gpt-6.2-sol';
    $('monitor-dialog').showModal();renderMonitorModels('gpt-6.2-sol');$('monitor-effort').value='xhigh';renderOverview();
  `);
  assert.match(visibleText(document.getElementById('monitor-model')), /本地未收录/);
  run(`state.snapshot.engine={reference:{ready:true,models:{'gpt-6.2-sol':'listed'},built_at:'2026-12-05T11:16:10Z',model_count:82},reference_message:'指纹库已更新'};renderOverview();`);
  assert.match(visibleText(document.getElementById('monitor-model')), /已收录/);
  assert.match(document.getElementById('monitor-reference-help').textContent, /已收录此模型/);
  assert.equal(document.getElementById('monitor-model').value, 'gpt-6.2-sol');
  assert.equal(document.getElementById('monitor-effort').value, 'xhigh');
  assert.match(document.getElementById('reference-status').textContent, /82 个参考类别/);
  const referenceCalls = [];
  context.window.monitor.call = async (method) => {
    referenceCalls.push(method);
    if (method === 'snapshot') return run('state.snapshot');
    assert.equal(method, 'refresh_reference');
    run('state.snapshot.engine.reference_updating=true;');
    return {updating:true};
  };
  await document.getElementById('refresh-reference').listeners.click();
  assert.deepEqual(referenceCalls, ['refresh_reference','snapshot']);
  assert.equal(document.getElementById('refresh-reference').disabled, true);
  assert.equal(document.getElementById('refresh-reference').textContent, '更新中…');
  console.log('UI regression passed: stable provider cards, same-round usage, live request detail polling, preserved expansion and safe dialog closure.');
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
