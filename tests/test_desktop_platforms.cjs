'use strict';

// Check platform routing and graceful/forced shutdown without launching real provider requests.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const {EventEmitter} = require('node:events');
const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'main.cjs'), 'utf8');
for (const platform of ['darwin', 'win32']) {
  const calls = [], hooks = {}, timers = [];
  const profile = path.join(os.tmpdir(), 'modelprobe-platform-fixture');
  const resources = path.join(profile, 'resources');
  let available = true;
  const electron = {app: {
    isPackaged: true, setName() {}, setPath() {}, getPath: () => profile,
    requestSingleInstanceLock: () => true, quit() {}, on: (name, callback) => { hooks[name] = callback; },
    whenReady: () => ({then: () => ({catch() {}})})
  }, protocol: {registerSchemesAsPrivileged() {}}};
  const processStub = {platform, env: {}, resourcesPath: resources, kill: (...args) => calls.push(['kill', ...args])};
  const context = vm.createContext({__dirname: root, process: processStub, Buffer,
    setTimeout: callback => { timers.push(callback); return timers.length; }, clearTimeout() {},
    require: name => name === 'electron' ? electron : name === 'node:child_process' ? {
      spawnSync: (...args) => { calls.push(args); return {status: available ? 0 : 1}; }
    } : require(name)});
  vm.runInContext(source, context);
  const run = value => vm.runInContext(value, context);
  const expected = path.join(resources, 'python', platform === 'win32' ? 'python.exe' : 'bin/python3');
  assert.equal(run('findPython()'), expected);
  assert.equal(calls.at(-1)[2].windowsHide, true);
  assert.equal(run('backendRoot'), path.join(resources, 'backend'));
  assert.equal(run('dataDir'), platform === 'win32' ? path.join(profile, 'data') : path.join(os.homedir(), '.local/share/lm-monitor'));
  available = false;
  const before = calls.length;
  assert.throws(() => run('findPython()'), /内置检测环境/);
  assert.equal(calls.length - before, 1, 'release builds must not silently fall back to system Python');
  available = true;
  let ended = false;
  const child = new EventEmitter();
  Object.assign(child, {exitCode: null, pid: 12345, stdin: {end() { ended = true; }}});
  context.child = child;
  run('backend=child');
  hooks['before-quit']({preventDefault() {}});
  assert.equal(ended, true, 'normal shutdown closes the pipe on every platform');
  timers.at(-1)();
  if (platform === 'win32') {
    const forced = calls.at(-1);
    assert.equal(forced[0], 'taskkill');
    assert.deepEqual(Array.from(forced[1]), ['/PID', '12345', '/T', '/F']);
  } else assert.deepEqual(calls.at(-1), ['kill', -12345, 'SIGKILL']);
  child.emit('exit');
}
console.log('Desktop platform checks passed: bundled Python, data paths, EOF shutdown and process-tree fallback.');
