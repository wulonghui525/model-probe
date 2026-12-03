'use strict';

// Execute the packaged main process and bundled Python against an isolated local mock server.
const fs = require('node:fs');
const path = require('node:path');
const {spawnSync} = require('node:child_process');
const root = path.resolve(__dirname, '..');
const output = path.join(root, 'dist/packages');
const resources = process.argv[2] || (process.platform === 'win32'
  ? path.join(output, 'win-unpacked/resources')
  : path.join(output, process.arch === 'arm64' ? 'mac-arm64' : 'mac', 'ModelProbe.app/Contents/Resources'));
if (!fs.existsSync(path.join(resources, 'app.asar'))) throw new Error('请先构建本机 App，再验证内置资源。');
const env = {...process.env, MODELPROBE_TEST_RESOURCES: path.resolve(resources)};
delete env.LM_MONITOR_PYTHON;
delete env.ELECTRON_RUN_AS_NODE;
const result = spawnSync(require('electron'), [path.join(root, 'tests/test_desktop_smoke.cjs'), path.join(resources, 'app.asar')],
  {stdio: 'inherit', env, timeout: 90000, windowsHide: true});
if (result.error) throw result.error;
process.exit(result.status ?? 1);
