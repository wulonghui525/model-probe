'use strict';

// Native integration with source or bundled resources. Only loopback traffic is used.
const assert = require('node:assert/strict');
const electron = require('electron');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(process.argv[2] || path.join(__dirname, '..'));
const temporary = process.env.MODELPROBE_TEST_DIR;
assert.ok(temporary, 'Use npm run test:desktop or npm run test:packaged so the parent can clean the profile.');
const data = path.join(temporary, 'data');
process.env.LM_MONITOR_DATA_DIR = data;
process.env.LM_MONITOR_SOURCE_DB = path.join(temporary, 'missing.db');
process.env.LM_MONITOR_REFERENCE_AUTO_UPDATE = '0';
let startup;
const appProxy = new Proxy(electron.app, {get(target, property) {
  if (property === 'isPackaged') return Boolean(process.env.MODELPROBE_TEST_RESOURCES);
  if (property === 'getPath') return name => name === 'appData' ? temporary : target.getPath(name);
  if (property === 'whenReady') return () => ({then(callback) { startup = target.whenReady().then(callback); return startup; }});
  const value = target[property];
  return typeof value === 'function' ? value.bind(target) : value;
}});
const processProxy = new Proxy(process, {get(target, property) {
  if (property === 'resourcesPath' && process.env.MODELPROBE_TEST_RESOURCES) return process.env.MODELPROBE_TEST_RESOURCES;
  return Reflect.get(target, property);
}});
const context = vm.createContext({require: id => id === 'electron' ? {...electron, app: appProxy} : require(id), __dirname: root,
  process: processProxy, Buffer, Response, setTimeout, clearTimeout, setInterval, clearInterval});
vm.runInContext(fs.readFileSync(path.join(root, 'main.cjs'), 'utf8'), context);
const run = source => vm.runInContext(source, context);
const requests = [];
const server = http.createServer((request, response) => {
  let body = '';
  request.on('data', chunk => { body += chunk; });
  request.on('end', () => {
    requests.push({url: request.url, authorization: request.headers.authorization, body: JSON.parse(body)});
    const html = '<!doctype html><html><body><svg width="300" height="200"><text x="20" y="100">Offline pelican</text></svg></body></html>';
    const usage = request.url.endsWith('/responses') ? {input_tokens: 1, output_tokens: 2, total_tokens: 3} : {prompt_tokens: 1, completion_tokens: 2, total_tokens: 3};
    const result = request.url.endsWith('/responses') ? {status: 'completed', usage, output: [{type: 'message', content: [{type: 'output_text', text: html}]}]} : {usage, choices: [{index: 0, message: {role: 'assistant', content: html}, finish_reason: 'stop'}]};
    response.writeHead(200, {'Content-Type': 'application/json'});
    response.end(JSON.stringify(result));
  });
});

(async () => {
  await startup;
  assert.equal(run('backendError'), '', 'real desktop bootstrap must succeed');
  if (process.env.MODELPROBE_TEST_RESOURCES) {
    assert.equal(run('findPython().startsWith(process.resourcesPath)'), true, 'packaged resources must use bundled Python');
  }
  assert.equal(await electron.safeStorage.isAsyncEncryptionAvailable(), true, 'system key protection unavailable');
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  const win = run('mainWindow');
  if (win.webContents.isLoading()) await new Promise(resolve => win.webContents.once('did-finish-load', resolve));
  const ui = source => win.webContents.executeJavaScript(source);
  await ui(`window.monitor.call('configure_ccswitch',{enabled:false})`);
  await ui(`openProvider();document.getElementById('provider-name').value='Offline Responses';document.getElementById('provider-url').value='http://127.0.0.1:${port}/v1';document.getElementById('provider-default-model').value='mock-responses';document.getElementById('provider-key').value='offline-desktop-responses-key';document.getElementById('provider-enabled').checked=true;saveProvider({preventDefault(){}});`);
  await ui(`new Promise((resolve,reject)=>{const end=Date.now()+5000;const check=()=>{if(!document.getElementById('provider-dialog').open)return resolve();if(Date.now()>end)return reject(Error('Creation form did not save'));setTimeout(check,20)};check();})`);
  await ui(`window.monitor.saveProvider({name:'Offline Chat',base_url:'http://127.0.0.1:${port}/v1',api:'chat_completions',model:'mock-chat',reasoning_effort:null,enabled:true,api_key:'offline-desktop-chat-key'})`);
  let snapshot = await ui(`window.monitor.call('snapshot')`);
  assert.equal(snapshot.providers.length, 2);
  assert.equal(snapshot.providers.every(provider => provider.ready && provider.provider_source === 'local'), true);
  assert.equal(await ui(`document.getElementById('provider-key').value`), '');
  for (const internal of ['local_credentials', 'load_local_credentials', 'save_provider']) {
    await assert.rejects(ui(`window.monitor.call('${internal}')`), /不支持的操作/);
  }
  // Restart the actual child process, then unlock from saved OS-protected ciphertext.
  await run(`new Promise(resolve=>{backend.once('exit',resolve);backend.stdin.end();})`);
  run(`backendError='';startBackend();`);
  await run('loadLocalCredentials()');
  snapshot = await ui(`window.monitor.call('snapshot')`);
  assert.equal(snapshot.providers.every(provider => provider.ready), true, 'restart must unlock local credentials');
  context.ids = snapshot.providers.map(provider => provider.id);
  await run(`callBackend('start',{provider_ids:ids,kinds:['pelican']})`);
  // Fresh Windows runners may scan the bundled interpreter before its first worker starts.
  const deadline = Date.now() + 30000;
  do {
    snapshot = await ui(`window.monitor.call('snapshot')`);
    if (snapshot.jobs.length === 2 && snapshot.jobs.every(job => job.status === 'completed')) break;
    await new Promise(resolve => setTimeout(resolve, 50));
  } while (Date.now() < deadline);
  assert.equal(snapshot.jobs.length === 2 && snapshot.jobs.every(job => job.status === 'completed' && job.has_html), true,
    JSON.stringify(snapshot.jobs.map(job => ({kind: job.kind, status: job.status, progress: job.progress,
      attempt_errors: job.attempts?.map(attempt => attempt.error_code)}))));
  assert.equal(snapshot.stats.usage.total_tokens, 6);
  for (const job of snapshot.jobs) {
    assert.equal((await run(`readArtifact('${job.id}')`)).includes(Buffer.from('Offline pelican')), true, 'saved HTML must resolve inside the temporary data directory');
    const thumbnail = await ui(`window.monitor.thumbnail('${job.id}')`);
    assert.equal(thumbnail.status, 'ready', `bundled HTML preview must render (${thumbnail.code || 'ready'})`);
  }
  const history = await ui(`window.monitor.call('history',{page:1})`);
  assert.equal(history.pagination.page_size, 20);
  assert.equal(history.pagination.total_rounds, 2);
  assert.equal(history.stats.usage.total_tokens, 6);
  await ui(`setPage('history');refreshHistory()`);
  assert.equal(await ui(`document.getElementById('history-round-count').textContent`), '2');
  assert.match(await ui(`document.getElementById('history-page-info').textContent`), /第 1–2 轮，共 2 轮/);
  assert.equal(await ui(`document.getElementById('history-next').disabled`), true);
  // Measure the rendered layout: long names stay on one line and time follows the result directly.
  const layout = await ui(`(() => {
    state.history[0].model='MiniMax-M2.7-highspeed';renderHistory();
    const card=document.querySelector('#history-cards .provider-card');
    const model=card.querySelector('.tested-model');
    const information=card.querySelector('.result-information').getBoundingClientRect();
    const timing=card.querySelector('.card-timing').getBoundingClientRect();
    return {height:model.getBoundingClientRect().height,lineHeight:parseFloat(getComputedStyle(model).lineHeight),
      title:model.title,gap:timing.top-information.bottom,
      heights:[...document.querySelectorAll('#history-cards .provider-card')].map(item=>item.getBoundingClientRect().height)};
  })()`);
  assert.equal(layout.title, 'MiniMax-M2.7-highspeed');
  assert.ok(layout.height <= layout.lineHeight + 1, 'model name must fit one rendered line');
  assert.ok(layout.gap >= 0 && layout.gap <= 10, 'time must remain close to the result columns');
  assert.ok(Math.max(...layout.heights) - Math.min(...layout.heights) <= 1, 'round cards must remain equal height');
  // A long unavailable reason must not add blank footer space to its ready peers.
  const footers = await ui(`(async () => {
    state.snapshot=await window.monitor.call('snapshot');
    state.snapshot.providers.push({...state.snapshot.providers[0],id:'unavailable-layout',name:'Unavailable peer',
      ready:false,reason:'远程 API 必须使用 HTTPS；仅本机回环地址允许 HTTP。请检查该供应商的连接配置。',
      latest_round:null,enabled:false});
    setPage('providers');renderProviders();
    return [...document.querySelectorAll('#provider-cards .provider-card')].map(card=>({
      gap:card.querySelector('.compact-controls').getBoundingClientRect().top-card.querySelector('.card-token-usage').getBoundingClientRect().bottom,
      height:card.getBoundingClientRect().height,
      footer:card.querySelector('.compact-controls').getBoundingClientRect().top
    }));
  })()`);
  assert.equal(footers.length, 3);
  assert.ok(footers.every(card => card.gap >= 0 && card.gap <= 10), 'Token-to-buttons spacing must remain compact with unavailable peers');
  assert.ok(Math.max(...footers.map(card=>card.height))-Math.min(...footers.map(card=>card.height))<=1, 'supplier cards must remain equal height');
  assert.ok(Math.max(...footers.map(card=>card.footer))-Math.min(...footers.map(card=>card.footer))<=1, 'supplier buttons must stay aligned');
  assert.equal(requests.length, 2);
  for (const request of requests) assert.equal(request.authorization, 'Bearer offline-desktop-' + (request.url.endsWith('/responses') ? 'responses' : 'chat') + '-key');
  for (const name of ['monitor.db', 'monitor.db-wal', 'monitor.db-shm']) {
    const target = path.join(data, name);
    if (fs.existsSync(target)) assert.equal(fs.readFileSync(target).includes(Buffer.from('offline-desktop-')), false, 'persisted plaintext credential');
  }
  assert.equal(JSON.stringify(snapshot).includes('offline-desktop-'), false);
  console.log('Real desktop smoke passed: OS encryption, UI save, IPC isolation, backend restart, both local protocols and token usage.');
  // Keep a stuck native quit distinct from a failed functional assertion on CI.
  for (const event of ['before-quit', 'will-quit', 'quit']) {
    electron.app.on(event, () => console.log(`Desktop shutdown: ${event}.`));
  }
  run('backend').once('exit', () => console.log('Desktop shutdown: backend exited.'));
  win.once('closed', () => console.log('Desktop shutdown: main window closed.'));
  setTimeout(() => {
    console.error('Desktop shutdown did not finish:', {
      quitting: run('quitting'), quitFinished: run('quitFinished'), backendExitCode: run('backend.exitCode'),
      windows: electron.BrowserWindow.getAllWindows().length
    });
    electron.app.exit(1);
  }, 12000).unref();
  server.close();
  electron.app.quit();
})().catch(error => {
  console.error(error);
  server.close();
  try { run('backend?.stdin.end()'); } catch {}
  electron.app.exit(1);
});
