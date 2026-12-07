'use strict';

// The renderer only consumes safe metadata. Every upstream value is rendered as text.
const $ = (id) => document.getElementById(id);
const pageInfo = {
  providers: ['供应商结果', '监测总览', '查看每家供应商最新一轮的鹈鹕作品与数字指纹。'],
  history: ['执行与结果', '任务历史', '从一次请求到完整结论，每条记录都有迹可循。'],
  plans: ['自动巡检', '定时计划', '按你的节奏监测，让结果持续积累。'],
  settings: ['本地工作空间', '设置', '检测在本机管理，配置和结果各自保存。'],
};
const statusNames = {queued: '排队中', running: '执行中', completed: '已完成', failed: '失败', cancelled: '已取消', interrupted: '已中断', skipped: '已跳过'};
const kindNames = {fingerprint: '数字指纹', pelican: '鹈鹕动画'};
const state = {page: 'providers', snapshot: {providers: [], jobs: [], plans: [], stats: {}, engine: {}}, selected: new Set(), refreshing: false, connected: false, history: [], historyStats: {}, historyPage: 1, historyPagination: null, historyLoading: false, detail: null};
const rendered = {};
let historyRequest = 0;
let detailRequest = 0;
let modelRequest = 0;
let providerModels = [];
let referenceModels = null;

/** Keep controls and keyboard focus intact when a poll contains no visible changes. */
function unchanged(view, data) {
  const signature = JSON.stringify(data);
  if (rendered[view] === signature) return true;
  rendered[view] = signature;
  return false;
}

/** Build DOM nodes without interpreting model responses or provider names as markup. */
function node(tag, props = {}, ...children) {
  const result = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === 'class') result.className = value;
    else if (key === 'text') result.textContent = value;
    else if (key.startsWith('on')) result.addEventListener(key.slice(2), value);
    else if (value !== undefined && value !== null) result[key] = value;
  }
  result.append(...children.flat().filter((item) => item !== null && item !== undefined));
  return result;
}

function text(value, fallback = '—') { return value === undefined || value === null || value === '' ? fallback : String(value); }
function date(value) {
  if (!value) return '—';
  const parsed = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString('zh-CN', {year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false});
}
function duration(value) { return Number.isFinite(Number(value)) && value !== null ? `${Number(value).toFixed(1)} 秒` : '—'; }
function tokens(value) { return typeof value === 'number' ? value.toLocaleString('zh-CN') : '未返回'; }
function probability(value) { return typeof value === 'number' ? `${(value * 100).toFixed(1)}%` : '置信度不可用'; }
function effortText(record) { return !Object.hasOwn(record, 'reasoning_effort') ? '未记录' : record.reasoning_effort || '服务端默认'; }
/** A blank model follows each provider; reasoning defaults are an explicit separate choice. */
function monitorSettings(prefix = 'monitor') {
  const model = prefix === 'monitor' && $('monitor-model').value === '__custom__' ? $('monitor-custom-model').value : $(`${prefix}-model`).value;
  return {model_override: model.trim() || null, reasoning_effort: $(`${prefix}-effort`).value || 'inherit'};
}
function jobTitle(job) { return job.analysis?.prediction_name || job.analysis?.prediction || statusNames[job.status] || '尚无结果'; }
function isActive(job) { return job.status === 'queued' || job.status === 'running'; }
function badge(label, color = 'muted') { return node('span', {class: `badge ${color}`, text: label}); }
function button(label, className, handler, disabled = false) { return node('button', {class: `button ${className}`, text: label, onclick: handler, disabled}); }
function empty(target, title, explanation, icon = '◌') {
  target.replaceChildren(node('div', {class: 'empty-icon', text: icon}), node('strong', {text: title}), node('p', {text: explanation}));
  target.hidden = false;
}
function toast(message, error = false) {
  const item = node('div', {class: `toast${error ? ' error' : ''}`, text: String(message).slice(0, 600)});
  $('toasts').append(item);
  setTimeout(() => item.remove(), error ? 6500 : 3500);
}
async function call(method, params = {}) {
  if (!window.monitor?.call) throw new Error('桌面连接尚未就绪，请重新打开应用。');
  return window.monitor.call(method, params);
}
async function action(work, success) {
  try { const result = await work(); if (success) toast(typeof success === 'function' ? success(result) : success); await refresh(true); return result; }
  catch (error) { toast(error.message || String(error), true); }
}

/** Update options only when inventory changes so polling never resets an active filter. */
function options(select, rows, placeholder) {
  const signature = JSON.stringify(rows);
  if (select.dataset.options === signature) return;
  const previous = select.value;
  select.replaceChildren(node('option', {value: '', text: placeholder}), ...rows.map(([value, label]) => node('option', {value, text: label})));
  if (rows.some(([value]) => value === previous)) select.value = previous;
  select.dataset.options = signature;
}

function renderOverview() {
  const {providers, jobs, engine} = state.snapshot;
  const active = jobs.filter(isActive).length;
  $('running-count').textContent = String(active);
  $('running-count').hidden = !active;
  const providerOptions = (state.snapshot.history_providers || providers).map((p) => [p.id, `${p.name} · ${p.provider_source === 'local' ? '手工' : 'CCSwitch'}`]);
  options($('model-filter'), [...new Set(providers.map((p) => p.model).filter(Boolean))].sort().map((model) => [model, model]), '全部配置模型');
  options($('history-provider'), providerOptions, '全部供应商');
  $('engine-status').textContent = engine.message || (engine.ready ? '已就绪，可进行数字指纹分析。' : '尚未就绪，请检查本地检测环境。');
  $('engine-version').textContent = engine.version ? `lmfpd ${engine.version}` : 'lmfpd';
  const reference = engine.reference;
  $('reference-status').textContent = [reference?.built_at ? `本地版本 ${date(reference.built_at)} · ${reference.model_count} 个参考类别` : '本地参考库尚未加载', engine.reference_message || '启动后自动检查，运行期间每小时检查。'].join('；');
  $('refresh-reference').disabled = Boolean(engine.reference_updating);
  $('refresh-reference').textContent = engine.reference_updating ? '更新中…' : '更新指纹库';
  if ($('monitor-dialog').open && reference?.ready && JSON.stringify(referenceModels) !== JSON.stringify(reference.models)) {
    referenceModels = reference.models;
    renderMonitorModels();
  }
  $('data-path').textContent = state.snapshot.data_dir || '—';
  const source = state.snapshot.ccswitch || {};
  $('ccswitch-enabled').checked = source.enabled !== false;
  $('source-db-path').textContent = source.path || '默认 CCSwitch 数据库';
  $('source-path-help').textContent = source.path_locked ? '位置由 LM_MONITOR_SOURCE_DB 指定。' : '只读加载，支持更换本机数据库位置。';
  $('choose-source').disabled = Boolean(source.path_locked);
  $('sync-ccswitch').disabled = source.enabled === false;
  $('source-sync-status').textContent = state.snapshot.inventory_error || (source.enabled === false ? '接入已关闭，手工供应商仍可使用。' : source.last_synced_at ? `上次读取成功：${date(source.last_synced_at)}` : '尚未同步');
}

/** Restrict result counts by inventory filters, before the optional verdict filter. */
function baseProviders() {
  const search = $('provider-search').value.trim().toLowerCase();
  const model = $('model-filter').value;
  return state.snapshot.providers.filter((p) => (!model || p.model === model) && (!search || `${p.name} ${p.base_url} ${p.model}`.toLowerCase().includes(search)));
}
function assessmentFor(round) {
  if (round?.assessment || round?.fingerprint?.assessment) return round.assessment || round.fingerprint.assessment;
  if (round?.fingerprint) return {code: 'review', label: '待复核', tone: 'warning', score: null, reason: '暂无完整判读信息，请查看本轮指纹详情。', prediction_name: round.fingerprint.analysis?.prediction_name, probability: round.fingerprint.analysis?.probability};
  return {code: 'untested', label: '本轮未测指纹', tone: 'muted', score: null, reason: '监测后才会生成本轮判读。'};
}
function roundFor(provider) {
  return provider.latest_round || {provider_id: provider.id, provider_name: provider.name, base_url: provider.base_url, model: provider.model, reasoning_effort: provider.reasoning_effort, api: provider.api, assessment: provider.assessment};
}
function verdictColor(assessment) { return ({danger: 'red', success: 'green', warning: 'amber', info: 'blue', muted: 'muted'})[assessment.tone] || 'muted'; }
function score(value) { return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(1) : '—'; }
function filteredProviders() {
  const verdict = $('verdict-filter').value;
  // Pin CCSwitch's current provider, then enabled monitors; keep source order within each group.
  return baseProviders().filter((p) => !verdict || (verdict === 'risk' ? ['mismatch', 'sample_anomaly'].includes(assessmentFor(roundFor(p)).code) : assessmentFor(roundFor(p)).code === verdict))
    .sort((a, b) => Number(Boolean(b.current)) - Number(Boolean(a.current)) || Number(Boolean(b.enabled)) - Number(Boolean(a.enabled)));
}
function renderResultCounts() {
  const providers = baseProviders();
  const codes = providers.map((p) => assessmentFor(roundFor(p)).code);
  if (unchanged('result-counts', codes)) return;
  const highRisk = codes.filter((code) => ['mismatch', 'sample_anomaly'].includes(code)).length;
  const untested = codes.filter((code) => code === 'untested').length;
  $('overview-stats').replaceChildren(node('span', {class: highRisk ? 'summary-risk' : '', text: `需核查 ${highRisk}`}), node('span', {text: `未监测 ${untested}`}));
}
function selectedKinds(prefix = 'check') {
  return ['fingerprint', 'pelican'].filter((kind) => $(`${prefix}-${kind}`).checked);
}
function providerView(providers) {
  return [Boolean(state.snapshot.providers.length), providers.map((p) => [p.id, p.name, p.provider_source, p.current, p.base_url, p.model, p.api, p.ready, p.reason, p.enabled, state.selected.has(p.id), p.assessment, p.latest_round])];
}

const thumbnails = new Map();
const thumbnailTargets = new WeakMap();
const thumbnailObserver = typeof IntersectionObserver === 'function' ? new IntersectionObserver((entries) => {
  for (const entry of entries) if (entry.isIntersecting) {
    thumbnailObserver.unobserve(entry.target);
    const target = thumbnailTargets.get(entry.target);
    if (target) loadThumbnail(target.jobId, target.image, target.placeholder);
  }
}, {rootMargin: '120px'}) : null;

/** Fetch each saved artifact once; thumbnail rendering updates only the image, never card controls. */
async function loadThumbnail(jobId, image, placeholder) {
  if (!thumbnails.has(jobId)) thumbnails.set(jobId, Promise.resolve().then(() => window.monitor?.thumbnail ? window.monitor.thumbnail(jobId) : {status: 'unavailable'}).catch(() => ({status: 'unavailable'})));
  const result = await thumbnails.get(jobId);
  if (result?.status === 'ready' && typeof result.data_url === 'string' && result.data_url.startsWith('data:image/png;base64,')) {
    image.src = result.data_url; image.hidden = false; placeholder.hidden = true;
  } else placeholder.textContent = '缩略图暂不可用 · 点击查看动画';
}
function clearThumbnailObservers(container) {
  if (thumbnailObserver) for (const image of container.querySelectorAll('[data-thumbnail]')) thumbnailObserver.unobserve(image);
}
function pelicanArtwork(pelican, supplierName, missingText = '未生成鹈鹕') {
  const jobId = pelican?.job_id || pelican?.id;
  const pendingText = pelican?.status === 'queued' ? '鹈鹕等待生成' : '鹈鹕正在生成';
  const placeholder = node('span', {class: 'artwork-placeholder', text: pelican?.has_html ? '正在加载鹈鹕作品…' : pelican && isActive(pelican) ? pendingText : missingText});
  if (!pelican?.has_html || !jobId) return node('div', {class: 'result-artwork empty'}, placeholder);
  const image = node('img', {class: 'pelican-thumbnail', alt: `${supplierName} 本轮鹈鹕作品`, loading: 'lazy', hidden: true});
  const artwork = node('button', {class: 'result-artwork', ariaLabel: `查看 ${supplierName} 本轮鹈鹕动画`, title: '打开本轮原始动画', onclick: () => preview(jobId)}, image, placeholder, node('span', {class: 'artwork-open', text: '查看动画 ↗'}));
  artwork.setAttribute('data-thumbnail', jobId);
  thumbnailTargets.set(artwork, {jobId, image, placeholder});
  if (thumbnailObserver) thumbnailObserver.observe(artwork); else loadThumbnail(jobId, image, placeholder);
  return artwork;
}

/** Cancel only this provider's round, including its queued type hidden by a history filter. */
function activeRoundJobs(round) {
  const batch = round.batch_id || round.id;
  const snapshotJobs = round.provider_id && batch ? state.snapshot.jobs.filter((job) => job.provider_id === round.provider_id && (job.batch_id || job.id) === batch) : [];
  const jobs = new Map([round.fingerprint, round.pelican, ...snapshotJobs].filter(Boolean).map((job) => [job.job_id || job.id, job]));
  return [...jobs.values()].filter(isActive);
}

/** Distinguish queue time from actual execution and freeze elapsed time after both checks stop. */
function roundTiming(round) {
  const jobs = [round.fingerprint, round.pelican].filter(Boolean);
  const starts = [round.started_at, ...jobs.map((job) => job.started_at)].filter(Boolean).map((value) => new Date(value).getTime()).filter(Number.isFinite);
  const started = starts.length ? Math.min(...starts) : null;
  const active = jobs.some(isActive);
  const finishes = [round.finished_at, ...jobs.map((job) => job.finished_at)].filter(Boolean).map((value) => new Date(value).getTime()).filter(Number.isFinite);
  const finished = !active && finishes.length ? Math.max(...finishes) : null;
  const time = started === null ? round.created_at : new Date(started).toISOString();
  const elapsed = node('span', {class: 'timing-elapsed'});
  if (started !== null && (active || finished !== null)) {
    elapsed.dataset.elapsedStart = String(started);
    if (finished !== null) elapsed.dataset.elapsedEnd = String(finished);
    elapsed.dataset.elapsedLabel = active ? '已用时' : '总耗时';
    elapsed.textContent = `${elapsed.dataset.elapsedLabel} ${duration(Math.max(0, ((finished ?? Date.now()) - started) / 1000))}`;
  } else if (active) elapsed.textContent = '排队中';
  else {
    const seconds = jobs.reduce((sum, job) => sum + Number(job.elapsed_seconds || 0), 0);
    elapsed.textContent = seconds > 0 ? `总耗时 ${duration(seconds)}` : time ? '本轮已结束' : '尚未开始';
  }
  return node('div', {class: 'card-timing'}, node('div', {class: 'timing-start'}, node('span', {class: 'meta-label', text: started === null ? '提交时间' : '开始时间'}), node('time', {class: 'started-time', dateTime: time || '', text: time ? date(time) : '尚未监测'})), elapsed);
}

/** Tick only the elapsed labels, leaving card controls, thumbnails and keyboard focus intact. */
function updateRoundTimers(now = Date.now()) {
  for (const timer of document.querySelectorAll('[data-elapsed-start]')) {
    const end = timer.dataset.elapsedEnd ? Number(timer.dataset.elapsedEnd) : now;
    timer.textContent = `${timer.dataset.elapsedLabel} ${duration(Math.max(0, (end - Number(timer.dataset.elapsedStart)) / 1000))}`;
  }
}

/** Sum only the visible round's saved usage; filtered history must not borrow another test's tokens. */
function roundUsage(round) {
  if (round.usage) return round.usage;
  const jobs = [round.fingerprint, round.pelican].filter(Boolean);
  const usage = {request_count: 0, reported_requests: 0};
  for (const job of jobs) {
    usage.request_count += job.usage?.request_count ?? job.request_count ?? 0;
    usage.reported_requests += job.usage?.reported_requests ?? 0;
  }
  for (const key of ['input_tokens', 'output_tokens', 'total_tokens', 'cached_tokens', 'reasoning_tokens']) {
    const values = jobs.map((job) => job.usage?.[key]).filter((value) => typeof value === 'number');
    usage[key] = values.length ? values.reduce((sum, value) => sum + value, 0) : null;
  }
  usage.complete = usage.request_count > 0 && usage.reported_requests === usage.request_count;
  return usage;
}

/** Distinguish reported totals, partial coverage and missing data without fabricating zero usage. */
function usageText(usage, active = false) {
  if (typeof usage?.total_tokens === 'number') return `${tokens(usage.total_tokens)}${active ? '（累计）' : usage.complete ? '' : '（部分）'}`;
  return active ? '统计中' : usage?.request_count ? '未返回' : '尚未请求';
}

/** Keep artwork, result columns, timing and reported round usage above aligned controls. */
function resultCard(round, provider = null) {
  const assessment = assessmentFor(round);
  const color = assessment.code === 'grouped' ? 'blue' : verdictColor(assessment);
  const fingerprint = round.fingerprint;
  const pelican = round.pelican;
  const activeJobs = activeRoundJobs(round);
  const supplierName = text(round.provider_name || provider?.name);
  const identity = node('div', {class: 'result-identity'}, node('h3', {text: supplierName}), provider?.current ? badge('当前') : null, badge((provider?.provider_source || round.provider_source) === 'local' ? '手工' : 'CCSwitch'));
  const header = node('div', {class: 'result-card-heading'}, identity);
  if (provider) {
    const check = node('input', {type: 'checkbox', checked: state.selected.has(provider.id), ariaLabel: `选择 ${provider.name}`, title: `选择 ${provider.name}`, onchange: (event) => {
      if (event.target.checked) state.selected.add(provider.id); else state.selected.delete(provider.id);
      updateSelection(); unchanged('providers', providerView(filteredProviders()));
    }});
    const toggle = node('button', {class: `switch${provider.enabled ? ' on' : ''}`, title: provider.enabled ? '停用监测' : '启用监测', ariaLabel: `${provider.name} ${provider.enabled ? '停用' : '启用'}监测`, onclick: () => action(() => call('set_enabled', {ids: [provider.id], enabled: !provider.enabled}))});
    toggle.setAttribute('role', 'switch'); toggle.setAttribute('aria-checked', String(Boolean(provider.enabled)));
    header.append(node('div', {class: 'card-tools'}, toggle, check));
    if (provider.provider_source === 'local') {
      const menu = node('details', {class: 'provider-menu'}, node('summary', {text: '⋯', ariaLabel: `${provider.name} 更多操作`}),
        node('div', {class: 'provider-menu-items'}, button('编辑', 'small ghost', () => openProvider(provider.id), activeJobs.length > 0),
          button('移除', 'small ghost danger-text', () => openArchiveProvider(provider.id), activeJobs.length > 0)));
      header.children[header.children.length - 1].append(menu);
    }
  }
  // Saved rounds show the endpoint actually tested; untested cards use the current configuration.
  const baseUrl = round.base_url || provider?.base_url;
  const endpoint = node('div', {class: 'card-endpoint', title: text(baseUrl, '未配置 API 地址')}, node('span', {class: 'endpoint-label', text: 'API'}), node('span', {class: 'endpoint-address', text: text(baseUrl, '未配置地址')}));
  const chips = node('div', {class: 'card-statuses'});
  let verdict = assessment.label;
  if (!provider && !fingerprint) verdict = '指纹未在筛选内';
  else if (assessment.code === 'sample_anomaly') verdict = '样本异常';
  else if (assessment.code === 'grouped') verdict = '同组匹配';
  chips.append(badge(`${verdict}${typeof assessment.score === 'number' ? ` · ${score(assessment.score)}分` : ''}`, color));
  if (pelican) chips.append(badge(pelican.has_html ? '鹈鹕已生成' : pelican.status === 'queued' ? '鹈鹕排队中' : isActive(pelican) ? '鹈鹕生成中' : '鹈鹕无作品'));
  if (round.config_current === false) chips.append(badge('旧配置', 'amber'));
  // Keep unavailable reasons in the status row so they cannot stretch every equal-height card.
  if (provider && !provider.ready) {
    const reason = text(provider.reason, '配置暂不可用');
    chips.append(node('span', {class: 'provider-unavailable', text: reason, title: reason}));
  }
  // The backend verified that this reference group contains the configured model; preserve the full group in details.
  let prediction = assessment.code === 'grouped' ? round.model : assessment.prediction_name;
  if (!prediction) prediction = !fingerprint ? provider ? '本轮未测指纹' : '当前筛选未包含指纹' : assessment.code === 'sample_anomaly' ? '数字样本异常' : isActive(fingerprint) ? '数字指纹检测中' : '未取得有效指纹';
  const matchLabel = assessment.code === 'grouped' ? '参考组匹配度' : '库内匹配度';
  const result = node('div', {class: 'fingerprint-result'}, node('span', {class: 'result-label', text: '数字指纹'}), node('strong', {class: 'fingerprint-candidate', text: prediction, title: prediction}), typeof assessment.probability === 'number' ? node('span', {class: 'match-weight', text: `${matchLabel} ${probability(assessment.probability)}`}) : null);
  const metadata = node('div', {class: 'compact-meta'}, node('span', {class: 'result-label', text: '监测模型'}), node('span', {class: 'tested-model', text: text(round.model || provider?.model, '未配置'), title: text(round.model || provider?.model, '未配置')}), node('span', {class: 'tested-effort', text: `推理 · ${effortText(round)}`}));
  const information = node('div', {class: 'result-information'}, result, metadata);
  const usage = roundUsage(round);
  const tokenSummary = node('div', {class: 'card-token-usage', title: `按供应商已返回用量汇总，包含重试；${usage.reported_requests}/${usage.request_count} 次请求返回用量。输入 ${tokens(usage.input_tokens)}，输出 ${tokens(usage.output_tokens)}。`}, node('span', {text: '本轮 Token'}), node('strong', {text: usageText(usage, activeJobs.length > 0)}));
  const controls = node('div', {class: 'compact-controls'});
  if (provider) controls.append(button(activeJobs.length ? '监测中' : '监测', 'small primary', () => openMonitor(provider.id), !provider.ready || !provider.enabled || activeJobs.length > 0));
  const detailId = fingerprint?.job_id || fingerprint?.id || pelican?.job_id || pelican?.id;
  if (detailId) controls.append(button('详情', 'small secondary', () => showDetail(detailId)));
  if (fingerprint && pelican) controls.append(button('鹈鹕原文', 'small ghost', () => showDetail(pelican.job_id || pelican.id)));
  if (activeJobs.length) controls.append(button('取消本轮', 'small ghost danger-text', () => action(() => Promise.all(activeJobs.map((job) => call('cancel', {job_id: job.job_id || job.id}))), '已停止本轮未完成的检测。')));
  if (provider && !provider.ready) controls.title = text(provider.reason, '暂不支持此配置');
  return node('article', {class: `provider-card result-${color}`, ariaLabel: `${supplierName} ${verdict}`}, pelicanArtwork(pelican, supplierName, provider ? '未生成鹈鹕' : '当前筛选未包含鹈鹕'), node('div', {class: 'result-card-body'}, header, endpoint, chips, information, roundTiming(round), tokenSummary, controls));
}
function updateSelection() {
  const selected = state.snapshot.providers.filter((p) => state.selected.has(p.id));
  const eligible = selected.filter((p) => p.enabled && p.ready);
  const count = eligible.length * (selectedKinds().includes('fingerprint') ? 3 : 0) + eligible.length * (selectedKinds().includes('pelican') ? 1 : 0);
  $('selection-info').textContent = selected.length ? `已选 ${selected.length} 家 · 可监测 ${eligible.length} 家 · 基础请求 ${count} 次` : '选择供应商，或监测全部已启用渠道';
  $('enable-selected').disabled = !selected.some((p) => !p.enabled);
  $('monitor-selected').disabled = !eligible.length || !selectedKinds().length;
  $('monitor-selected').textContent = eligible.length ? `监测所选 (${eligible.length})` : '监测所选';
  const allEligible = state.snapshot.providers.filter((p) => p.enabled && p.ready);
  const requestsPerProvider = (selectedKinds().includes('fingerprint') ? 3 : 0) + (selectedKinds().includes('pelican') ? 1 : 0);
  const allRequests = allEligible.length * requestsPerProvider;
  $('monitor-all').textContent = `监测全部已启用 · ${allRequests} 次`;
  $('monitor-all').title = `全部已启用且可执行的 ${allEligible.length} 家供应商，基础请求 ${allRequests} 次（不含重试）`;
  $('monitor-all').disabled = !allEligible.length || !selectedKinds().length;
  if (!selected.length) $('selection-info').textContent = `${allEligible.length} 家可监测`;
  const visible = filteredProviders();
  $('select-all').checked = visible.length > 0 && visible.every((p) => state.selected.has(p.id));
  $('select-all').indeterminate = visible.some((p) => state.selected.has(p.id)) && !$('select-all').checked;
}
function renderProviders() {
  const providers = filteredProviders();
  renderResultCounts();
  $('provider-count').textContent = `${providers.length}`;
  if (unchanged('providers', providerView(providers))) { updateSelection(); return; }
  clearThumbnailObservers($('provider-cards'));
  $('provider-cards').replaceChildren(...providers.map((provider) => resultCard(roundFor(provider), provider)));
  $('provider-empty').hidden = Boolean(providers.length);
  if (!providers.length) empty($('provider-empty'), state.snapshot.providers.length ? '没有匹配的供应商' : '添加你的第一个供应商', state.snapshot.providers.length ? '调整配置模型、监测结论或搜索关键词。' : '点击“新增供应商”直接创建，或同步 CCSwitch 中的 Codex 配置。', '▦');
  updateSelection();
}

/** Edit app-owned metadata only; an existing credential is never read into the form. */
function openProvider(id) {
  const provider = state.snapshot.providers.find((item) => item.id === id);
  if (id && (!provider || provider.provider_source !== 'local')) return;
  $('provider-id').value = provider?.id || '';
  $('provider-dialog-title').textContent = provider ? '编辑供应商' : '新增供应商';
  $('provider-name').value = provider?.name || '';
  $('provider-url').value = provider?.base_url || '';
  $('provider-api').value = provider?.api || 'responses';
  $('provider-key').value = '';
  $('provider-key').required = !provider;
  $('provider-key').placeholder = provider ? '已配置，留空保持原 Key' : '输入 API Key';
  $('provider-key-help').textContent = provider && !provider.ready ? '若 Key 无法解锁，请重新填写。留空会保留已有凭据。' : 'Key 使用系统密钥保护加密保存，不同步到 CCSwitch。';
  $('provider-default-model').value = provider?.model || '';
  $('provider-default-effort').value = provider?.reasoning_effort || '';
  $('provider-enabled').checked = Boolean(provider?.enabled);
  $('provider-override-help').hidden = !provider?.monitor_settings?.model_override && (!provider?.monitor_settings?.reasoning_effort || provider.monitor_settings.reasoning_effort === 'inherit');
  $('provider-form-error').hidden = true;
  $('provider-dialog').showModal();
}

/** Clear the entered secret even when a save fails; the host owns encryption and storage. */
async function saveProvider(event) {
  event.preventDefault();
  $('save-provider').disabled = true;
  const params = {id: $('provider-id').value || undefined, name: $('provider-name').value.trim(), base_url: $('provider-url').value.trim(),
    api: $('provider-api').value, api_key: $('provider-key').value, model: $('provider-default-model').value.trim(),
    reasoning_effort: $('provider-default-effort').value || null, enabled: $('provider-enabled').checked};
  $('provider-key').value = '';
  try {
    await window.monitor.saveProvider(params);
    $('provider-dialog').close(); toast('供应商已保存。'); await refresh(true);
  } catch (error) {
    $('provider-form-error').textContent = error.message || '保存失败，请重试。';
    $('provider-form-error').hidden = false;
  } finally { params.api_key = ''; $('save-provider').disabled = false; }
}

function openArchiveProvider(id) {
  const provider = state.snapshot.providers.find((item) => item.id === id);
  if (!provider || provider.provider_source !== 'local') return;
  $('archive-provider-id').value = id;
  $('archive-provider-message').textContent = `移除“${provider.name}”后停止监测并清除保存的 Key，历史结果仍可查询。关联的固定计划将跳过该供应商。`;
  $('archive-provider-dialog').showModal();
}

async function syncProviders() {
  $('sync-ccswitch').disabled = true;
  await action(async () => {
    const result = await call('sync_ccswitch');
    if (result.error) throw new Error(result.error);
    toast(`CCSwitch 同步完成：新增 ${result.added}，更新 ${result.updated}，移除 ${result.removed}。`);
  });
}

/** Keep last choices visible while supplier-specific model discovery finishes. */
async function openMonitor(id) {
  const provider = state.snapshot.providers.find((item) => item.id === id);
  if (!provider) return;
  const settings = provider.monitor_settings || {model_override: provider.model, reasoning_effort: 'inherit'};
  $('monitor-provider-id').value = id;
  $('monitor-title').textContent = `${provider.name} · 监测`;
  $('monitor-endpoint').textContent = text(provider.base_url);
  const model = settings.model_override || provider.model || '';
  $('monitor-custom-model').value = model;
  const effort = settings.reasoning_effort || 'inherit';
  // Native selects clear values absent from the previous supplier's option list.
  $('monitor-effort').replaceChildren(node('option', {value: effort, text: effort}));
  $('monitor-effort').value = effort;
  providerModels = [];
  referenceModels = null;
  renderMonitorModels(model);
  $('monitor-dialog').showModal();
  await loadProviderModels(id);
}

/** Ignore old responses after switching suppliers or closing the dialog. */
async function loadProviderModels(id, refresh = false) {
  const request = ++modelRequest;
  $('monitor-model-help').textContent = '正在读取该供应商的模型列表…';
  $('refresh-provider-models').disabled = true;
  try {
    const result = await call('provider_models', {provider_id: id, refresh});
    if (request !== modelRequest || !$('monitor-dialog').open || $('monitor-provider-id').value !== id) return;
    providerModels = result.models || [];
    referenceModels = result.reference_ready ? result.reference_models || {} : null;
    renderMonitorModels();
    $('monitor-model-help').textContent = result.message || '可选择或输入该供应商支持的模型。';
  } catch (error) {
    if (request === modelRequest && $('monitor-dialog').open) $('monitor-model-help').textContent = '模型列表读取失败，可输入该供应商支持的模型。';
  } finally {
    if (request === modelRequest) $('refresh-provider-models').disabled = false;
  }
}

function renderMonitorModels(initialModel) {
  const manual = initialModel === undefined && $('monitor-model').value === '__custom__';
  const selected = initialModel ?? monitorSettings().model_override;
  const labels = {listed: '已收录', grouped: '合并类别', unlisted: '本地未收录'};
  const rows = providerModels.map((model) => {
    const label = model.label === model.id ? model.id : `${model.label} · ${model.id}`;
    const reference = referenceModels === null ? null : referenceModels[model.id.toLowerCase()] || 'unlisted';
    return [model.id, labels[reference] ? `${label} · ${labels[reference]}` : label];
  });
  if (selected && !rows.some(([value]) => value === selected) && !manual) rows.unshift([selected, `${selected}（上次选择 / 本地配置）`]);
  rows.push(['__custom__', '手动输入模型名…']);
  $('monitor-model').replaceChildren(...rows.map(([value, label]) => node('option', {value, text: label})));
  $('monitor-model').value = manual || !selected ? '__custom__' : selected;
  monitorModelChanged();
}

function monitorModelChanged() {
  const custom = $('monitor-model').value === '__custom__';
  $('monitor-custom-field').hidden = !custom;
  $('monitor-custom-model').required = custom;
  const model = monitorSettings().model_override?.toLowerCase();
  const status = referenceModels?.[model];
  let reference = '参考库尚未加载；首次数字监测时获取，模型选择不受影响。';
  if (referenceModels !== null) {
    reference = status === 'listed' ? '指纹参考库已收录此模型。' : '本地指纹参考库未收录此模型，可在设置中更新指纹库；仍可监测和生成鹈鹕，身份判读可能需要复核。';
    if (status === 'grouped') reference = '此模型属于合并参考类别，指纹结果不能区分组内模型。';
  }
  $('monitor-reference-help').textContent = reference;
  renderMonitorEfforts();
}

function renderMonitorEfforts() {
  const selected = $('monitor-effort').value || 'inherit';
  const model = providerModels.find((item) => item.id === monitorSettings().model_override);
  const declared = model?.efforts?.length > 0;
  const efforts = declared ? [...model.efforts] : ['low', 'medium', 'high', 'xhigh'];
  const rows = [['inherit', '使用供应商默认配置'], ['default', '服务端默认（不传）'], ...efforts.map((value) => [value, value])];
  if (!rows.some(([value]) => value === selected)) rows.push([selected, `${selected}（上次选择，未列出）`]);
  $('monitor-effort').replaceChildren(...rows.map(([value, label]) => node('option', {value, text: label})));
  $('monitor-effort').value = selected;
  $('monitor-effort-help').textContent = declared ? '可用强度来自该模型的目录信息。' : '接口未提供可用强度列表，显示常用档位，以实际请求结果为准。';
}

async function submitMonitor(event) {
  event.preventDefault();
  const id = $('monitor-provider-id').value;
  $('submit-monitor').disabled = true;
  try {
    const result = await start([id], {[id]: monitorSettings()});
    if (result && $('monitor-provider-id').value === id) $('monitor-dialog').close();
  } finally { $('submit-monitor').disabled = false; }
}

async function start(ids, providerOptions = null) {
  const kinds = selectedKinds();
  if (!ids.length || !kinds.length) { toast('请选择可执行的供应商和检测类型。', true); return; }
  const settings = providerOptions ? {provider_options: providerOptions} : {};
  return action(() => call('start', {provider_ids: ids, kinds, ...settings}), (result) => `已创建 ${result.job_ids?.length ?? ids.length * kinds.length} 项检测，可在任务历史查看进度。`);
}
function historyParams() { return {provider_id: $('history-provider').value, kind: $('history-kind').value, status: $('history-status').value, date_from: $('history-from').value, date_to: $('history-to').value}; }
/** Preserve the requested page during polling; older replies cannot overwrite newer filters or navigation. */
async function refreshHistory(page = state.historyPage) {
  const sequence = ++historyRequest;
  state.historyPage = page;
  state.historyLoading = true;
  renderHistoryPagination();
  try {
    const result = await call('history', {...historyParams(), page});
    if (sequence !== historyRequest) return;
    state.history = result.items || []; state.historyStats = result.stats || {};
    state.historyPagination = result.pagination || null;
    state.historyPage = result.pagination?.page || page;
    renderHistory();
  } catch (error) {
    if (sequence === historyRequest) {
      state.historyPage = state.historyPagination?.page || 1;
      toast(error.message, true);
    }
  }
  finally { if (sequence === historyRequest) { state.historyLoading = false; renderHistoryPagination(); } }
}

/** Keep totals global while showing the current range of complete round cards. */
function renderHistoryPagination() {
  const pagination = state.historyPagination;
  const total = pagination?.total_rounds ?? historyRounds().length;
  const page = pagination?.page || state.historyPage;
  const pages = pagination?.total_pages || 1;
  const first = total ? (page - 1) * 20 + 1 : 0;
  const last = Math.min(page * 20, total);
  $('history-page-info').textContent = `第 ${first}–${last} 轮，共 ${total} 轮 · 每页 20 轮`;
  $('history-page-number').textContent = `${page} / ${pages}`;
  $('history-prev').disabled = state.historyLoading || page <= 1;
  $('history-next').disabled = state.historyLoading || page >= pages;
  $('history-pagination').setAttribute('aria-busy', String(state.historyLoading));
}
/** Group only the currently filtered jobs; a hidden type must not be presented as a failed test. */
function historyRounds() {
  const rounds = new Map();
  for (const job of state.history) {
    const key = `${job.provider_id}::${job.batch_id || job.id}`;
    if (!rounds.has(key)) rounds.set(key, {id: key, batch_id: job.batch_id, provider_id: job.provider_id, provider_name: job.provider_name, base_url: job.base_url, model: job.model, api: job.api, created_at: job.created_at});
    const round = rounds.get(key);
    if (Object.hasOwn(job, 'reasoning_effort')) round.reasoning_effort = job.reasoning_effort;
    if (job.created_at < round.created_at) round.created_at = job.created_at;
    round[job.kind] = job;
    if (job.kind === 'fingerprint' && job.assessment) round.assessment = job.assessment;
  }
  return [...rounds.values()];
}
function renderHistory() {
  const stats = state.historyStats;
  $('history-stats').textContent = `${stats.total ?? state.history.length} 项检测 · ${stats.completed || 0} 项完成 · ${stats.failed || 0} 项失败 · ${stats.request_count || 0} 次请求 · 已报告 Token ${usageText(stats.usage || {request_count: stats.request_count})}`;
  $('cancel-all').disabled = !state.snapshot.jobs.some(isActive);
  const rounds = historyRounds();
  $('history-round-count').textContent = String(state.historyPagination?.total_rounds ?? rounds.length);
  renderHistoryPagination();
  if (unchanged('history', rounds)) return;
  clearThumbnailObservers($('history-cards'));
  $('history-cards').replaceChildren(...rounds.map((round) => resultCard(round)));
  $('history-empty').hidden = Boolean(rounds.length);
  if (!rounds.length) empty($('history-empty'), '还没有匹配的监测记录', '调整筛选条件，或在监测总览开始监测。', '◷');
}

async function preview(id) {
  try { await window.monitor.preview(id); } catch (error) { toast(error.message || '无法打开作品预览。', true); }
}

function renderPlans() {
  const plans = state.snapshot.plans || [];
  $('plan-count').textContent = String(plans.length);
  if (unchanged('plans', plans)) return;
  $('plan-list').replaceChildren(...plans.map((plan) => {
    const toggle = node('button', {class: `switch${plan.enabled ? ' on' : ''}`, ariaLabel: `${plan.enabled ? '暂停' : '启用'} ${plan.name}`, onclick: () => action(() => call('save_plan', {...plan, enabled: !plan.enabled}), plan.enabled ? '计划已暂停。' : '计划已启用。')});
    toggle.setAttribute('role', 'switch'); toggle.setAttribute('aria-checked', String(Boolean(plan.enabled)));
    const schedule = plan.mode === 'daily' ? `每天 ${plan.at || '09:00'}` : `每 ${plan.interval_minutes || 60} 分钟`;
    const lastStatus = ({missed: '错过', skipped: '已跳过', triggered: '已触发', completed: '已完成', failed: '失败'})[plan.last_status] || statusNames[plan.last_status] || plan.last_status;
    const lastOutcome = plan.last_error || (lastStatus ? `最近状态：${lastStatus}` : '');
    const effort = ({inherit: '使用供应商默认配置', default: '服务端默认'})[plan.reasoning_effort || 'inherit'] || plan.reasoning_effort;
    const parameters = plan.use_provider_settings ? '模型与思考强度：使用各家上次的选择' : `模型：${plan.model_override || '使用供应商默认配置'} · 思考：${effort}`;
    return node('article', {class: 'plan-card'}, node('div', {class: 'plan-top'}, node('h3', {text: text(plan.name)}), toggle), node('div', {class: 'plan-schedule', text: schedule}), node('p', {class: 'plan-description', text: plan.provider_ids?.length ? `固定 ${plan.provider_ids.length} 家供应商 · 仅执行已启用项` : '全部已启用供应商'}), node('p', {class: 'plan-description', text: parameters}), node('p', {class: 'plan-description', text: `下次执行：${plan.enabled ? date(plan.next_run || plan.next_run_at) : '已暂停'}`}), node('p', {class: 'plan-description', text: `上次执行：${plan.last_run ? date(plan.last_run) : '尚未执行'}`}), lastOutcome ? node('p', {class: plan.last_error ? 'row-note' : 'plan-description', text: lastOutcome}) : null, node('div', {class: 'plan-badges'}, ...(plan.kinds || []).map((kind) => badge(kindNames[kind] || kind, 'green'))), node('div', {class: 'plan-bottom'}, button('删除', 'small ghost danger-text', () => action(() => call('delete_plan', {id: plan.id}), '计划已删除，历史记录保留。')), button('编辑', 'small secondary', () => openPlan(plan)), button('立即执行', 'small secondary', () => action(() => call('run_plan', {id: plan.id}), '计划已提交本次执行。'))));
  }));
  $('plan-empty').hidden = Boolean(plans.length);
  if (!plans.length) empty($('plan-empty'), '还没有定时计划', '新建每日或间隔计划，自动监测你已启用的供应商。', '◴');
}
function planFields() {
  const daily = $('plan-mode').value === 'daily';
  $('plan-time-field').hidden = !daily; $('plan-interval-field').hidden = daily;
  $('plan-at').required = daily; $('plan-interval').required = !daily;
  $('plan-provider-list').hidden = $('plan-scope').value !== 'selected';
  $('plan-fixed-settings').hidden = $('plan-settings-mode').value !== 'fixed';
}
function openPlan(plan = null) {
  $('plan-form').reset();
  $('plan-id').value = plan?.id || ''; $('plan-dialog-title').textContent = plan ? '编辑定时计划' : '新建定时计划';
  $('plan-name').value = plan?.name || ''; $('plan-mode').value = plan?.mode || 'daily';
  $('plan-at').value = plan?.at || '09:00'; $('plan-interval').value = plan?.interval_minutes || 60;
  $('plan-enabled').checked = Boolean(plan?.enabled);
  $('plan-settings-mode').value = !plan || plan.use_provider_settings ? 'provider' : 'fixed';
  $('plan-model').value = plan?.model_override || ''; $('plan-effort').value = plan?.reasoning_effort || 'inherit';
  $('plan-fingerprint').checked = !plan || plan.kinds?.includes('fingerprint'); $('plan-pelican').checked = !plan || plan.kinds?.includes('pelican');
  $('plan-scope').value = plan?.provider_ids?.length ? 'selected' : 'all';
  const planProviders = new Map(state.snapshot.providers.map((provider) => [provider.id, provider]));
  for (const id of plan?.provider_ids || []) if (!planProviders.has(id)) planProviders.set(id, {id, name: state.snapshot.history_providers?.find((provider) => provider.id === id)?.name || '已移除供应商'});
  $('plan-provider-list').replaceChildren(...[...planProviders.values()].map((provider) => node('label', {}, node('input', {type: 'checkbox', value: provider.id, checked: Boolean(plan?.provider_ids?.includes(provider.id))}), node('span', {text: provider.name}), node('small', {text: provider.enabled ? '已启用' : '已停用 / 不可用'}))));
  planFields(); $('plan-dialog').showModal();
}
async function savePlan(event) {
  event.preventDefault();
  const kinds = selectedKinds('plan');
  if (!kinds.length) { toast('请选择至少一种检测类型。', true); return; }
  const providerIds = $('plan-scope').value === 'selected' ? [...$('plan-provider-list').querySelectorAll('input:checked')].map((input) => input.value) : [];
  if ($('plan-scope').value === 'selected' && !providerIds.length) { toast('请选择计划中的供应商。', true); return; }
  $('save-plan').disabled = true;
  try {
    await call('save_plan', {id: $('plan-id').value || undefined, name: $('plan-name').value.trim(), enabled: $('plan-enabled').checked, mode: $('plan-mode').value, interval_minutes: Number($('plan-interval').value), at: $('plan-at').value, provider_ids: providerIds, kinds, use_provider_settings: $('plan-settings-mode').value === 'provider', ...monitorSettings('plan')});
    $('plan-dialog').close(); toast('计划已保存。'); await refresh(true);
  } catch (error) { toast(error.message, true); }
  finally { $('save-plan').disabled = false; }
}

/** Refresh active request evidence as text, preserving expanded sections and dialog position. */
async function showDetail(id, updating = false) {
  const sequence = ++detailRequest;
  try {
    const result = await call('detail', {id});
    const dialog = $('detail-dialog');
    if (sequence !== detailRequest || (updating && (!dialog.open || (state.detail?.job || state.detail)?.id !== id))) return;
    if (updating && JSON.stringify(result) === JSON.stringify(state.detail)) return;
    const expanded = new Set([...$('detail-content').querySelectorAll('details')].filter((item) => item.open).map((item) => item.id || item.firstElementChild?.textContent));
    const scrollTop = dialog.scrollTop;
    state.detail = result;
    const job = result.job || result; const analysis = result.analysis || job.analysis;
    $('detail-title').textContent = `${text(job.provider_name)} · ${kindNames[job.kind] || job.kind}`;
    const metadata = [['API 地址', job.base_url], ['请求模型', job.model], ['执行状态', statusNames[job.status] || job.status], ['实际请求', `${job.request_count || 0} 次 · 重试 ${job.retry_count || 0} 次`], ['开始时间', date(job.started_at || job.created_at)], ['耗时', duration(job.elapsed_seconds)]];
    const sources = {local: '手工默认配置', ccswitch: 'CCSwitch 配置', override: '本次指定', default: '服务端默认'};
    metadata.splice(2, 0, ['推理强度', effortText(job)], ['模型来源', sources[job.model_source] || '未记录'], ['强度来源', sources[job.reasoning_source] || '未记录']);
    if (Object.hasOwn(job, 'configured_model')) metadata.push(['供应商默认模型', job.configured_model], ['供应商默认强度', job.configured_reasoning_effort || '未配置']);
    const meta = node('dl', {class: 'detail-meta'}, ...metadata.map(([label, value]) => node('div', {}, node('dt', {text: label}), node('dd', {text: text(value)}))));
    const contents = [meta];
    const usage = result.usage || job.usage;
    const usageFields = [['总 Token', usageText(usage, isActive(job))], ['统计覆盖', `${usage?.reported_requests || 0} / ${usage?.request_count ?? job.request_count ?? 0} 次请求`], ['输入 Token（已报告）', tokens(usage?.input_tokens)], ['输出 Token（已报告）', tokens(usage?.output_tokens)], ['缓存 Token（输入内）', tokens(usage?.cached_tokens)], ['推理 Token（输出内）', tokens(usage?.reasoning_tokens)]];
    contents.push(node('section', {class: 'detail-section'}, node('h3', {text: `${kindNames[job.kind] || '本项'} Token 用量`}), node('dl', {class: 'detail-meta'}, ...usageFields.map(([label, value]) => node('div', {}, node('dt', {text: label}), node('dd', {text: value})))), node('p', {class: 'footnote', text: '按供应商已返回数据汇总，包含重试。缓存计入输入，推理计入输出；缺失用量显示未返回。'})));
    const assessment = result.assessment || job.assessment;
    if (assessment) {
      contents.push(node('section', {class: `detail-assessment ${verdictColor(assessment)}`}, node('strong', {text: `${assessment.label} · 降智风险参考分 ${score(assessment.score)}${typeof assessment.score === 'number' ? ' / 100' : ''}`}), node('p', {text: text(assessment.reason)}), assessment.evidence_source ? node('p', {text: `评分依据：${assessment.evidence_source}`}) : null));
      if (assessment.sample_evidence?.length) {
        const evidence = node('div', {class: 'sample-evidence'}, node('strong', {text: '历史样本校验（旧规则）'}));
        for (const item of assessment.sample_evidence) {
          const limits = typeof item.lower === 'number' && typeof item.upper === 'number' ? `（允许 ${item.lower}–${item.upper}）` : '';
          const actual = typeof item.minimum === 'number' && typeof item.maximum === 'number' ? `，实际 ${item.minimum}–${item.maximum}` : '';
          evidence.append(node('p', {text: `样本 ${text(item.sample)} · 尝试 ${text(item.attempt)}：${text(item.parsed_count)} / ${text(item.expected_count)} 个，越界 ${text(item.out_of_range_count, '未知')} 个${limits}${actual}`}));
        }
        contents.push(evidence);
      }
      contents.push(node('details', {}, node('summary', {text: '参考分规则'}), node('p', {class: 'score-detail-rule', text: '数字指纹为主要证据。新监测将完整回复原文直接交给 lmfpd 识别，不做额外的精确数量或格式拦截；识别引擎按自身规则判断是否有足够样本评分。模型不符分按预期参考类之外的库内匹配权重计算。模型不符分≥90且首选匹配度≥90%时提示疑似不符；≤10且首选精确匹配度≥90%时支持预期。其余待复核。旧历史记录仍保留旧版样本校验结论。这是筛查规则，不是已验证的降智概率。'})));
    }

    if (job.error) contents.push(node('div', {class: 'detail-note', text: job.error}));
    if (job.has_html) contents.push(button('查看原始动画', 'primary', () => preview(job.id)));
    if (analysis) {
      const ranking = analysis.results || analysis.ranking || [];
      const section = node('section', {class: 'detail-section'}, node('h3', {text: `数字指纹 · ${analysis.prediction_name || analysis.prediction || '库内排名'}`}));
      if (ranking.length) section.append(...ranking.map((item, index) => node('div', {class: 'ranking-row'}, node('span', {text: `${index + 1}. ${item.display_name || item.model || item.name || '—'}`}), node('span', {class: 'ranking-probability', text: probability(item.probability)}))));
      else section.append(node('pre', {text: JSON.stringify(analysis, null, 2)}));
      section.append(node('p', {class: 'footnote', text: '置信度表示参考库内的相对匹配，不是模型身份认证。'})); contents.push(section);
    }
    const replies = node('section', {class: 'detail-section'}, node('h3', {text: '原始回复'}));
    for (const [index, reply] of (result.replies || []).entries()) replies.append(node('details', {}, node('summary', {text: reply.label || `回复 ${index + 1}`}), node('pre', {text: text(reply.text, '尚无正文')})));
    if (!(result.replies || []).length) replies.append(node('p', {class: 'muted-text', text: '尚未收到可保存的正文。'}));
    contents.push(replies);
    const attempts = result.attempts || [];
    const pending = job.status === 'queued' ? '等待发送请求。' : isActive(job) ? '正在准备请求，记录将自动更新。' : '未保存请求记录。';
    contents.push(node('details', {id: 'detail-request-records'}, node('summary', {text: `请求记录 · ${attempts.length} 次尝试`}), attempts.length ? node('pre', {text: JSON.stringify(attempts, null, 2)}) : node('p', {class: 'request-empty', text: pending})));
    $('detail-content').replaceChildren(...contents);
    if (updating) {
      for (const item of $('detail-content').querySelectorAll('details')) item.open = expanded.has(item.id || item.firstElementChild?.textContent);
      dialog.scrollTop = scrollTop;
    }
    if (!dialog.open) dialog.showModal();
  } catch (error) { if (!updating) toast(error.message, true); }
}

function setPage(page) {
  if (!pageInfo[page]) return;
  state.page = page;
  window.scrollTo?.(0, 0);
  document.querySelectorAll('.page').forEach((section) => { section.hidden = section.id !== `page-${page}`; });
  document.querySelectorAll('[data-page]').forEach((item) => item.classList.toggle('active', item.dataset.page === page));
  const [eyebrow, title, description] = pageInfo[page];
  $('page-eyebrow').textContent = eyebrow; $('page-title').textContent = title; $('page-description').textContent = description;
  $('provider-header-actions').hidden = page !== 'providers';
  if (page === 'history') refreshHistory(); else if (page === 'plans') renderPlans();
}

async function refresh(explicit = false) {
  if (state.refreshing) return;
  state.refreshing = true;
  if (explicit) $('refresh').disabled = true;
  try {
    const snapshot = await call('snapshot');
    state.snapshot = {providers: [], jobs: [], plans: [], stats: {}, engine: {}, ...snapshot};
    const ids = new Set(state.snapshot.providers.map((p) => p.id));
    for (const id of state.selected) if (!ids.has(id)) state.selected.delete(id);
    $('connection-error').hidden = !snapshot.inventory_error;
    $('connection-error').textContent = snapshot.inventory_error || '';
    $('connection-dot').className = 'connection-dot online'; $('connection-label').textContent = '本地服务已连接'; state.connected = true;
    renderOverview(); renderProviders();
    if (state.page === 'history') await refreshHistory(); else if (state.page === 'plans') renderPlans();
    const detailJob = state.detail?.job || state.detail;
    if ($('detail-dialog').open && detailJob && isActive(detailJob)) await showDetail(detailJob.id, true);
  } catch (error) {
    $('connection-dot').className = 'connection-dot offline'; $('connection-label').textContent = '本地服务未连接';
    $('connection-error').textContent = error.message || '连接失败，请尝试刷新。'; $('connection-error').hidden = false;
    if (explicit) toast(error.message, true);
    state.connected = false;
  } finally { state.refreshing = false; $('refresh').disabled = false; }
}

document.querySelectorAll('[data-page]').forEach((item) => item.addEventListener('click', () => setPage(item.dataset.page)));
document.querySelectorAll('[data-close]').forEach((item) => item.addEventListener('click', () => $(item.dataset.close).close()));
$('refresh').addEventListener('click', () => refresh(true));
$('new-provider').addEventListener('click', () => openProvider());
$('provider-form').addEventListener('submit', saveProvider);
$('provider-dialog').addEventListener('close', () => { $('provider-key').value = ''; });
$('sync-ccswitch').addEventListener('click', syncProviders);
$('confirm-archive-provider').addEventListener('click', () => action(async () => { await call('archive_provider', {id: $('archive-provider-id').value}); $('archive-provider-dialog').close(); }, '供应商已移除，历史已保留。'));
$('ccswitch-enabled').addEventListener('change', () => action(() => call('configure_ccswitch', {enabled: $('ccswitch-enabled').checked})));
$('choose-source').addEventListener('click', () => action(() => window.monitor.chooseSourceDatabase()));
$('refresh-reference').addEventListener('click', () => action(() => call('refresh_reference'), '已开始检查指纹库更新，不会发送模型生成请求。'));
$('provider-search').addEventListener('input', renderProviders); $('model-filter').addEventListener('change', renderProviders); $('verdict-filter').addEventListener('change', renderProviders);
$('select-all').addEventListener('change', (event) => { for (const provider of filteredProviders()) { if (event.target.checked) state.selected.add(provider.id); else state.selected.delete(provider.id); } renderProviders(); });
for (const kind of ['fingerprint', 'pelican']) $(`check-${kind}`).addEventListener('change', updateSelection);
$('enable-selected').addEventListener('click', () => action(() => call('set_enabled', {ids: [...state.selected], enabled: true}), '所选供应商已启用。'));
$('monitor-selected').addEventListener('click', () => start(state.snapshot.providers.filter((p) => state.selected.has(p.id) && p.enabled && p.ready).map((p) => p.id)));
$('monitor-all').addEventListener('click', () => start(state.snapshot.providers.filter((p) => p.enabled && p.ready).map((p) => p.id)));
$('cancel-all').addEventListener('click', () => action(() => call('cancel'), '已停止全部任务的后续派发。'));
for (const id of ['history-provider', 'history-kind', 'history-status', 'history-from', 'history-to']) $(id).addEventListener('change', () => refreshHistory(1));
$('history-prev').addEventListener('click', () => refreshHistory(Math.max(1, state.historyPage - 1)));
$('history-next').addEventListener('click', () => refreshHistory(state.historyPage + 1));
$('monitor-form').addEventListener('submit', submitMonitor);
$('monitor-model').addEventListener('change', monitorModelChanged);
$('monitor-custom-model').addEventListener('input', monitorModelChanged);
$('refresh-provider-models').addEventListener('click', () => loadProviderModels($('monitor-provider-id').value, true));
$('monitor-dialog').addEventListener('close', () => { modelRequest++; });
$('plan-settings-mode').addEventListener('change', planFields);
$('new-plan').addEventListener('click', () => openPlan()); $('plan-mode').addEventListener('change', planFields); $('plan-scope').addEventListener('change', planFields); $('plan-form').addEventListener('submit', savePlan);
$('open-data').addEventListener('click', async () => { try { await window.monitor.openDataDir(); } catch (error) { toast(error.message, true); } });
$('copy-detail').addEventListener('click', async () => {
  const job = state.detail?.job || state.detail; if (!job) return;
  const assessment = state.detail?.assessment || job.assessment;
  const summary = `供应商：${text(job.provider_name)}\nAPI 地址：${text(job.base_url)}\n请求模型：${text(job.model)}\n推理强度：${effortText(job)}\n检测类型：${kindNames[job.kind] || job.kind}\n结果：${jobTitle(job)}${job.analysis ? `（库内匹配度 ${probability(job.analysis.probability)}）` : ''}${assessment ? `\n判读：${assessment.label}\n降智风险参考分：${score(assessment.score)}${typeof assessment.score === 'number' ? '/100' : ''}\n说明：${assessment.reason}` : ''}`;
  try { await window.monitor.copyText(summary); toast('结果摘要已复制。'); } catch (error) { toast(error.message, true); }
});
refresh();
setInterval(() => refresh(), 2500);
setInterval(() => updateRoundTimers(), 1000);
