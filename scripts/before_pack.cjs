'use strict';

// Refuse incomplete or wrong-architecture releases before Electron copies any resources.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {Arch} = require('electron-builder');

module.exports = async context => {
  const platform = {darwin: 'mac', win32: 'win'}[context.electronPlatformName];
  const arch = Arch[context.arch];
  if (!platform || (platform === 'win' && arch !== 'x64')) throw new Error('首版仅构建 macOS 和 Windows x64。');
  const root = context.packager.projectDir;
  const runtime = path.join(root, 'runtime', `${platform}-${arch}`, 'python');
  const manifest = JSON.parse(fs.readFileSync(path.join(runtime, 'runtime.json'), 'utf8'));
  const hash = crypto.createHash('sha256').update(fs.readFileSync(path.join(root, 'requirements.lock'))).digest('hex');
  if (manifest.platform !== platform || manifest.arch !== arch || manifest.requirements_sha256 !== hash) {
    throw new Error('内置 Python 与目标平台或依赖锁不一致，请重新准备运行环境。');
  }
  const executable = path.join(runtime, platform === 'win' ? 'python.exe' : 'bin/python3');
  if (!fs.statSync(executable).isFile()) throw new Error('内置 Python 缺失。');
};
