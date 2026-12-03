'use strict';

// Exercise the real screenshot queue with a controlled Electron renderer, without opening a model connection.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const {EventEmitter} = require('node:events');

const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'lm-thumbnail-'));
const data = path.join(temporary, 'data');
fs.mkdirSync(path.join(data, 'runs'), {recursive: true});
const artifacts = {};
for (const id of ['a', 'b', 'hang']) {
  artifacts[id] = path.join(data, 'runs', `${id}.html`);
  fs.writeFileSync(artifacts[id], `<html><body><svg><text>${id}</text></svg></body></html>`);
}
artifacts.outside = path.join(temporary, 'outside.html');
fs.writeFileSync(artifacts.outside, '<html>outside app data</html>');
const windows = [];
let active = 0;
let maximumActive = 0;
let hang = false;
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jMZkAAAAASUVORK5CYII=', 'base64');

class FakeWindow extends EventEmitter {
  constructor(options) {
    super(); this.options = options; this.destroyed = false;
    active++; maximumActive = Math.max(maximumActive, active); windows.push(this);
    this.session = {
      protocol: {handle: (_scheme, handler) => { this.handler = handler; }, unhandle() {}},
      setPermissionRequestHandler: handler => { this.permission = handler; },
      setPermissionCheckHandler: handler => { this.permissionCheck = handler; },
      on() {}, closeAllConnections: async () => {},
      webRequest: {onBeforeRequest: handler => { this.network = handler; }},
    };
    this.webContents = new EventEmitter();
    this.webContents.session = this.session;
    this.webContents.setWindowOpenHandler = handler => { this.popup = handler; };
    this.webContents.capturePage = async (_rect, options) => {
      assert.equal(options.stayHidden, true);
      return {isEmpty: () => false, toPNG: () => png};
    };
  }
  loadURL(url) { this.url = url; return hang ? new Promise(() => {}) : Promise.resolve(); }
  isDestroyed() { return this.destroyed; }
  destroy() { if (!this.destroyed) { this.destroyed = true; active--; this.emit('closed'); } }
}

const electron = {app: {setName() {}, setPath() {}, getPath: () => temporary, requestSingleInstanceLock: () => false, quit() {}, getAppMetrics: () => []},
  protocol: {registerSchemesAsPrivileged() {}}, BrowserWindow: FakeWindow};
const context = vm.createContext({
  require: id => id === 'electron' ? electron : require(id), __dirname: path.join(__dirname, '..'),
  process: {env: {...process.env, LM_MONITOR_DATA_DIR: data}}, artifacts, Buffer, Response,
  setTimeout: (fn, ms) => setTimeout(fn, ms === 650 ? 0 : hang ? 30 : 1000), clearTimeout,
  setInterval: () => 0, clearInterval() {},
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../main.cjs'), 'utf8'), context);
vm.runInContext('callBackend = async (_method, params) => ({path: artifacts[params.job_id]});', context);

(async () => {
  try {
    const requests = vm.runInContext('[thumbnailArtifact("a"), thumbnailArtifact("a"), thumbnailArtifact("b")]', context);
    assert.equal(requests[0], requests[1], 'one card job must share its pending capture');
    for (const result of await Promise.all(requests)) {
      assert.equal(result.status, 'ready');
      assert.ok(result.data_url.startsWith('data:image/png;base64,'));
    }
    assert.equal(windows.length, 2);
    assert.equal(maximumActive, 1, 'background captures must remain serial');
    const first = windows[0];
    assert.equal(first.options.show, false);
    assert.equal(first.options.webPreferences.offscreen, true);
    assert.equal(first.options.webPreferences.sandbox, true);
    assert.equal(first.options.webPreferences.nodeIntegration, false);
    assert.equal(first.options.webPreferences.preload, undefined);
    assert.equal(first.permissionCheck(), false);
    assert.equal(first.popup().action, 'deny');
    for (const url of ['https://example.test/', 'file:///etc/passwd']) {
      first.network({url, resourceType: 'image'}, value => assert.equal(value.cancel, true));
    }
    const artifact = first.handler({url: first.url + 'artifact'});
    assert.match(artifact.headers.get('Content-Security-Policy'), /connect-src 'none'/);
    const wrapper = await first.handler({url: first.url}).text();
    assert.ok(!wrapper.includes('供应商原始 HTML'), 'thumbnail must contain artwork without the preview header');
    assert.match(wrapper, /iframe sandbox="allow-scripts"/);

    await vm.runInContext('thumbnailArtifact("a")', context);
    assert.equal(windows.length, 2, 'same immutable artifact should use its disk image');
    fs.appendFileSync(artifacts.a, '\n<!-- changed -->');
    await vm.runInContext('thumbnailArtifact("a")', context);
    assert.equal(windows.length, 3, 'changed content must not reuse a stale image');
    assert.equal((await vm.runInContext('thumbnailArtifact("../secret")', context)).status, 'unavailable');
    assert.equal((await vm.runInContext('thumbnailArtifact("outside")', context)).status, 'unavailable');
    assert.equal(windows.length, 3, 'out-of-root files must never be rendered');
    hang = true;
    assert.equal((await vm.runInContext('thumbnailArtifact("hang")', context)).status, 'unavailable');
    assert.equal(active, 0, 'timeout must destroy the hidden renderer');
    assert.equal(vm.runInContext('thumbnailWindows.size', context), 0);
    console.log('Thumbnail regression passed: real capture contract, isolation, cache, serial queue, timeout cleanup.');
  } finally { fs.rmSync(temporary, {recursive: true, force: true}); }
})().catch(error => { console.error(error); process.exitCode = 1; });
