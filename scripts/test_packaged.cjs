'use strict';

// Execute source or packaged resources against a local mock server, then remove the closed profile.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawnSync} = require('node:child_process');
const root = path.resolve(__dirname, '..');
const output = path.join(root, 'dist/packages');
const source = process.argv[2] === '--source';
const resources = source ? null : process.argv[2] || (process.platform === 'win32'
  ? path.join(output, 'win-unpacked/resources')
  : path.join(output, process.arch === 'arm64' ? 'mac-arm64' : 'mac', 'ModelProbe.app/Contents/Resources'));
if (!source && !fs.existsSync(path.join(resources, 'app.asar'))) throw new Error('请先构建本机 App，再验证内置资源。');
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'modelprobe-desktop-'));
const env = {...process.env, MODELPROBE_TEST_DIR: temporary};
if (resources) env.MODELPROBE_TEST_RESOURCES = path.resolve(resources);
else delete env.MODELPROBE_TEST_RESOURCES;
if (!source) delete env.LM_MONITOR_PYTHON;
delete env.ELECTRON_RUN_AS_NODE;
let result;
try {
  result = spawnSync(require('electron'), [path.join(root, 'tests/test_desktop_smoke.cjs'), source ? root : path.join(resources, 'app.asar')],
    {stdio: 'inherit', env, timeout: 90000, windowsHide: true});
} finally {
  // Windows keeps Chromium profile files locked until Electron has exited, including will-quit.
  fs.rmSync(temporary, {recursive: true, force: true, maxRetries: 5, retryDelay: 100});
}
if (result.error) throw result.error;
process.exit(result.status ?? 1);
