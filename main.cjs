// Desktop host: only this process owns the backend bridge and preview windows.
const { app, BrowserWindow, Menu, Tray, nativeImage, ipcMain, dialog, shell, clipboard, protocol, safeStorage } = require('electron');
const { spawn, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const readline = require('node:readline');
const crypto = require('node:crypto');

// Keep the original profile and single-instance lock while changing the display name.
app.setPath('userData', path.join(app.getPath('appData'), '模型监测台'));
app.setName('ModelProbe');
protocol.registerSchemesAsPrivileged([{ scheme: 'lm-preview', privileges: { standard: true, secure: true, supportFetchAPI: false } }]);
const dataDir = process.env.LM_MONITOR_DATA_DIR || (process.platform === 'win32'
  ? path.join(app.getPath('userData'), 'data') : path.join(os.homedir(), '.local', 'share', 'lm-monitor'));
const backendRoot = app.isPackaged ? path.join(process.resourcesPath, 'backend') : path.join(__dirname, 'core');
const pythonEnv = {...process.env, PYTHONUNBUFFERED: '1', PYTHONDONTWRITEBYTECODE: '1',
  PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8', PYTHONNOUSERSITE: '1'};
// A user's unrelated Python setup must not shadow packages in the shipped interpreter.
delete pythonEnv.PYTHONHOME;
delete pythonEnv.PYTHONPATH;
const methods = new Set(['snapshot', 'history', 'set_enabled', 'provider_models', 'refresh_reference', 'start', 'cancel', 'save_plan', 'delete_plan', 'run_plan', 'detail', 'sync_ccswitch', 'configure_ccswitch', 'archive_provider']);
const pending = new Map();
const previews = new Set();
const thumbnailWindows = new Set();
const thumbnailPending = new Map();
let thumbnailQueue = Promise.resolve();
let sequence = 0;
let backend;
let mainWindow;
let tray;
let quitting = false;
let quitFinished = false;
let backendError = '';

/** Find a compatible local Python without passing credentials in process arguments. */
function findPython() {
  const windows = process.platform === 'win32';
  // Packaged builds carry a relocatable interpreter; never search PATH implicitly in a release.
  const bundled = app.isPackaged ? path.join(process.resourcesPath, 'python', windows ? 'python.exe' : 'bin/python3') : null;
  const candidates = [process.env.LM_MONITOR_PYTHON, bundled, ...(!app.isPackaged ? [
    path.join(__dirname, '.venv', windows ? 'Scripts/python.exe' : 'bin/python'),
    path.join(dataDir, 'runtime', windows ? 'Scripts/python.exe' : 'bin/python'),
    ...(windows ? ['python', 'py'] : ['/opt/homebrew/bin/python3.11', '/usr/local/bin/python3.11', 'python3'])
  ] : [])].filter(Boolean);
  for (const candidate of candidates) {
    const result = spawnSync(candidate, ['-X', 'utf8', '-c', 'import sys,httpx,lmfpd; assert sys.version_info >= (3,11)'], { timeout: 10000, stdio: 'ignore', windowsHide: true, env: pythonEnv });
    if (result.status === 0) return candidate;
  }
  throw new Error(app.isPackaged ? '内置检测环境缺失或无法启动，请重新解压或安装完整应用。' : '没有找到 Python 3.11+ 检测环境。请按 README 安装源码依赖，或用 LM_MONITOR_PYTHON 指定解释器。');
}

/** Keep JSONL request/response bookkeeping independent of model execution time. */
function startBackend() {
  const args = ['-X', 'utf8', '-u', path.join(backendRoot, 'backend.py'), '--data-dir', dataDir];
  if (process.env.LM_MONITOR_SOURCE_DB) args.push('--db', process.env.LM_MONITOR_SOURCE_DB, '--source-locked');
  // Keep signed app resources immutable; workers inherit this flag as well.
  backend = spawn(findPython(), args, { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true,
    detached: process.platform !== 'win32',
    env: pythonEnv });
  const lines = readline.createInterface({ input: backend.stdout });
  lines.on('line', line => {
    try {
      const message = JSON.parse(line);
      const request = pending.get(message.id);
      if (!request) return;
      pending.delete(message.id);
      clearTimeout(request.timer);
      if (message.error) request.reject(new Error(message.error.message || '操作未完成'));
      else request.resolve(message.result);
    } catch { /* Ignore non-protocol output; raw backend content is never logged. */ }
  });
  // stderr is intentionally drained, never copied to UI or general logs.
  backend.stderr.on('data', () => {});
  backend.on('error', () => { backendError = '检测进程无法启动，请检查运行环境。'; });
  backend.on('exit', () => {
    backendError = '检测进程已退出，重新打开应用后可继续查看记录。';
    for (const request of pending.values()) {
      clearTimeout(request.timer);
      request.reject(new Error(backendError));
    }
    pending.clear();
  });
}

/** Resolve only allowlisted actions; the worker never receives UI-created shell commands. */
function callBackend(method, params = {}) {
  if (!backend || backend.exitCode !== null || backendError) return Promise.reject(new Error(backendError || '检测进程尚未就绪'));
  const id = ++sequence;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('本地操作超时，请稍后刷新查看状态。')); }, 45000);
    pending.set(id, { resolve, reject, timer });
    backend.stdin.write(JSON.stringify({ id, method, params }) + '\n', error => {
      if (!error || !pending.has(id)) return;
      pending.delete(id); clearTimeout(timer); reject(new Error('无法连接检测进程。'));
    });
  });
}

/** This guard also excludes all untrusted preview web contents from application IPC. */
function requireMainFrame(event) {
  if (!mainWindow || event.sender !== mainWindow.webContents || event.senderFrame !== mainWindow.webContents.mainFrame) {
    throw new Error('此页面不能调用应用操作。');
  }
}

/** Decrypt only in the desktop host; send plaintext over the private pipe, never to the renderer. */
async function loadLocalCredentials() {
  const rows = await callBackend('local_credentials');
  const keys = {};
  const errors = {};
  for (const row of rows) {
    try {
      if (!await safeStorage.isAsyncEncryptionAvailable()) throw new Error('Encryption unavailable');
      keys[row.id] = (await safeStorage.decryptStringAsync(Buffer.from(row.encrypted_key, 'base64'))).result;
    } catch { errors[row.id] = true; }
  }
  await callBackend('load_local_credentials', {keys, errors});
}

/** Accept a new Key only through this guarded entry; blank edits keep the existing encrypted value. */
async function saveLocalProvider(params) {
  if (!params || typeof params !== 'object' || Array.isArray(params) || JSON.stringify(params).length > 32768) throw new Error('供应商配置无效。');
  const values = {};
  for (const name of ['id', 'name', 'base_url', 'api', 'model', 'reasoning_effort', 'enabled']) {
    if (Object.hasOwn(params, name)) values[name] = params[name];
  }
  if (params.api_key !== undefined && typeof params.api_key !== 'string') throw new Error('API Key 无效。');
  const key = params.api_key?.trim();
  if (key) {
    try {
      if (!await safeStorage.isAsyncEncryptionAvailable()) throw new Error('Encryption unavailable');
      values.encrypted_key = (await safeStorage.encryptStringAsync(key)).toString('base64');
    } catch { throw new Error('系统密钥保护不可用，未保存 Key。请检查系统账户的密钥保护后重试。'); }
    values.runtime_key = key;
  }
  return callBackend('save_provider', values);
}

/** A native picker selects only the read-only external database; no local config is written back. */
async function chooseSourceDatabase() {
  if (process.env.LM_MONITOR_SOURCE_DB) throw new Error('数据库位置由 LM_MONITOR_SOURCE_DB 指定。');
  const result = await dialog.showOpenDialog(mainWindow, {title: '选择 CCSwitch 数据库', properties: ['openFile'], filters: [{name: 'SQLite 数据库', extensions: ['db', 'sqlite', 'sqlite3']}]});
  if (result.canceled || !result.filePaths.length) return {cancelled: true};
  return callBackend('configure_ccswitch', {path: result.filePaths[0]});
}

/** Resolve only an app-owned HTML artifact; the renderer cannot choose arbitrary local paths. */
async function readArtifact(jobId) {
  if (typeof jobId !== 'string' || !/^[a-zA-Z0-9_-]{1,200}$/.test(jobId)) throw new Error('作品记录无效。');
  const artifact = await callBackend('artifact', { job_id: jobId });
  // Windows TEMP may use an 8.3 alias while Python resolves the long path. Resolve both
  // through the OS before checking containment; path.relative also handles drive-letter casing.
  const actual = fs.realpathSync.native(artifact.path);
  const root = fs.realpathSync.native(dataDir);
  const relative = path.relative(root, actual);
  if (!relative || path.isAbsolute(relative) || relative === '..' || relative.startsWith(`..${path.sep}`)
      || path.extname(actual).toLowerCase() !== '.html') throw new Error('作品路径无效。');
  if (fs.statSync(actual).size > 2 * 1024 * 1024) throw new Error('作品超过本版预览大小限制，原文仍已保留。');
  return fs.readFileSync(actual);
}

/** Share the same network-isolated renderer for visible originals and hidden screenshot capture. */
function artifactWindow(original, thumbnail = false) {
  const token = crypto.randomUUID();
  const origin = `lm-preview://${token}`;
  const win = new BrowserWindow({ width: thumbnail ? 960 : 1040, height: thumbnail ? 640 : 820,
    useContentSize: thumbnail, show: !thumbnail, title: '鹈鹕作品 · ModelProbe', backgroundColor: '#f2f5f8',
    // Offscreen rendering gives hidden thumbnail windows a compositor on Windows as well.
    webPreferences: { partition: `preview-${token}`, offscreen: thumbnail, sandbox: true, contextIsolation: true, nodeIntegration: false,
      webSecurity: true, spellcheck: false, backgroundThrottling: !thumbnail } });
  (thumbnail ? thumbnailWindows : previews).add(win);
  const session = win.webContents.session;
  session.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  session.setPermissionCheckHandler(() => false);
  session.on('will-download', event => event.preventDefault());
  session.webRequest.onBeforeRequest((details, callback) => {
    const local = details.url === `${origin}/` || details.url === `${origin}/artifact`;
    const embeddedImage = details.url.startsWith('data:image/') && details.resourceType === 'image';
    callback({ cancel: !local && !embeddedImage });
  });
  const csp = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; sandbox allow-scripts";
  const wrapper = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>鹈鹕作品</title><style>html,body{height:100%;margin:0;background:#f2f5f8;font:14px system-ui;color:#425267}header{height:42px;box-sizing:border-box;padding:11px 18px}iframe{display:block;border:0;width:100%;height:${thumbnail ? '100%' : 'calc(100% - 42px)'};background:white}</style></head><body>${thumbnail ? '' : '<header>鹈鹕作品 · 供应商原始 HTML</header>'}<iframe sandbox="allow-scripts" src="${origin}/artifact" referrerpolicy="no-referrer"></iframe></body></html>`;
  session.protocol.handle('lm-preview', request => {
    if (request.url === `${origin}/artifact`) return new Response(original, { headers: { 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': csp, 'Cache-Control': 'no-store' } });
    if (request.url === `${origin}/`) return new Response(wrapper, { headers: { 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': `default-src 'none'; style-src 'unsafe-inline'; frame-src ${origin}; base-uri 'none'; form-action 'none'`, 'Cache-Control': 'no-store' } });
    return new Response('Not found', { status: 404 });
  });
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.webContents.on('will-navigate', (event, url) => { if (url !== `${origin}/`) event.preventDefault(); });
  win.webContents.on('will-frame-navigate', event => {
    const url = event.url;
    if (url !== `${origin}/` && url !== `${origin}/artifact`) event.preventDefault();
  });
  win.webContents.on('will-prevent-unload', event => event.preventDefault());
  win.on('unresponsive', () => { if (!win.isDestroyed()) win.destroy(); });
  const monitor = setInterval(() => {
    if (win.isDestroyed()) return;
    const metric = app.getAppMetrics().find(item => item.pid === win.webContents.getOSProcessId());
    if (metric?.memory?.workingSetSize > 512 * 1024) win.destroy();
  }, 2000);
  win.on('closed', () => {
    clearInterval(monitor); previews.delete(win); thumbnailWindows.delete(win);
    session.protocol.unhandle('lm-preview');
    session.closeAllConnections().catch(() => {});
  });
  return {win, url: `${origin}/`};
}

/** Open the unchanged original on demand, independently from background thumbnail work. */
async function previewArtifact(jobId) {
  const original = await readArtifact(jobId);
  if (previews.size >= 2) previews.values().next().value.close();
  const {win, url} = artifactWindow(original);
  try { await win.loadURL(url); }
  catch (error) { if (!win.isDestroyed()) win.destroy(); throw error; }
  return { opened: true };
}

/** Cache a real first-frame screenshot by HTML content, with a strict lifetime for untrusted rendering. */
async function captureThumbnail(jobId) {
  let win;
  let deadline;
  let expired = false;
  let stage = 'artifact';
  try {
    return await Promise.race([
      (async () => {
        const original = await readArtifact(jobId);
        if (expired || quitting) throw new Error('缩略图生成已停止。');
        const key = crypto.createHash('sha256').update('pelican-960x640-v1\0').update(original).digest('hex');
        const directory = path.join(dataDir, 'thumbnails');
        const cached = path.join(directory, `${key}.png`);
        if (!fs.existsSync(cached)) {
          stage = 'renderer';
          const renderer = artifactWindow(original, true);
          win = renderer.win;
          await win.loadURL(renderer.url);
          // Allow CSS/SVG's first paint without waiting for an animation to finish.
          await new Promise(resolve => setTimeout(resolve, 650));
          if (expired || win.isDestroyed()) throw new Error('作品没有完成首帧渲染。');
          stage = 'capture';
          const image = await win.webContents.capturePage(undefined, {stayHidden: true, stayAwake: true});
          if (image.isEmpty()) stage = 'empty_frame';
          if (expired || win.isDestroyed() || image.isEmpty()) throw new Error('作品没有可用图片。');
          stage = 'cache';
          fs.mkdirSync(directory, {recursive: true, mode: 0o700});
          fs.writeFileSync(cached, image.toPNG(), {mode: 0o600});
        }
        if (expired) throw new Error('缩略图生成超时。');
        return {status: 'ready', data_url: `data:image/png;base64,${fs.readFileSync(cached).toString('base64')}`};
      })(),
      new Promise((_, reject) => { deadline = setTimeout(() => { expired = true; reject(new Error('缩略图生成超时。')); }, 10000); })
    ]);
  } catch {
    // A fixed stage helps diagnose renderer failures without exposing paths or generated HTML.
    return {status: 'unavailable', code: expired ? 'timeout' : stage, message: '暂时无法生成作品图片，可打开原始动画查看。'};
  } finally {
    clearTimeout(deadline);
    if (win && !win.isDestroyed()) win.destroy();
  }
}

/** Coalesce duplicate card requests and render one hidden document at a time. */
function thumbnailArtifact(jobId) {
  if (typeof jobId !== 'string' || !/^[a-zA-Z0-9_-]{1,200}$/.test(jobId)) {
    return Promise.resolve({status: 'unavailable', message: '作品记录无效。'});
  }
  if (thumbnailPending.has(jobId)) return thumbnailPending.get(jobId);
  const request = thumbnailQueue.then(() => captureThumbnail(jobId)).finally(() => thumbnailPending.delete(jobId));
  thumbnailQueue = request.catch(() => {});
  thumbnailPending.set(jobId, request);
  return request;
}

/** One tiny native menu icon avoids an asset/tooling dependency. */
function makeTrayIcon() {
  const pixels = Buffer.alloc(18 * 18 * 4);
  for (let y = 0; y < 18; y++) for (let x = 0; x < 18; x++) {
    const radius = Math.hypot(x - 8.5, y - 8.5);
    if ((radius > 5.5 && radius < 7.2) || (x >= 8 && x <= 9 && y >= 4 && y <= 10) || (y >= 8 && y <= 9 && x >= 8 && x <= 13)) {
      const offset = (y * 18 + x) * 4;
      if (process.platform !== 'darwin') { pixels[offset] = 59; pixels[offset + 1] = 130; pixels[offset + 2] = 246; }
      pixels[offset + 3] = 255;
    }
  }
  const icon = nativeImage.createFromBitmap(pixels, { width: 18, height: 18 });
  icon.setTemplateImage(process.platform === 'darwin');
  return icon;
}

/** Closing the main window keeps schedules alive; explicit Quit stops the backend. */
function createWindow() {
  mainWindow = new BrowserWindow({ width: 1320, height: 900, minWidth: 1000, minHeight: 700, title: 'ModelProbe · 模型探针',
    backgroundColor: '#f6f8fc', webPreferences: { preload: path.join(__dirname, 'preload.cjs'), sandbox: true, contextIsolation: true, nodeIntegration: false, spellcheck: false } });
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  mainWindow.webContents.on('will-navigate', event => event.preventDefault());
  mainWindow.on('close', event => { if (!quitting) { event.preventDefault(); mainWindow.hide(); } });
  mainWindow.loadFile(path.join(__dirname, 'ui', 'index.html'));
}

if (!app.requestSingleInstanceLock()) app.quit();
else {
  app.on('second-instance', () => { mainWindow?.show(); mainWindow?.focus(); });
  app.whenReady().then(async () => {
    try { startBackend(); await loadLocalCredentials(); } catch (error) { backendError = error.message; }
    ipcMain.handle('monitor:call', (event, method, params) => {
      requireMainFrame(event);
      if (!methods.has(method) || JSON.stringify(params ?? {}).length > 65536) throw new Error('不支持的操作。');
      if (method === 'configure_ccswitch' && Object.hasOwn(params ?? {}, 'path')) throw new Error('请通过文件选择器更换数据库。');
      return callBackend(method, params ?? {});
    });
    ipcMain.handle('monitor:save-provider', (event, params) => { requireMainFrame(event); return saveLocalProvider(params); });
    ipcMain.handle('monitor:choose-source', event => { requireMainFrame(event); return chooseSourceDatabase(); });
    ipcMain.handle('monitor:preview', (event, jobId) => { requireMainFrame(event); return previewArtifact(String(jobId)); });
    ipcMain.handle('monitor:thumbnail', (event, jobId) => { requireMainFrame(event); return thumbnailArtifact(jobId); });
    ipcMain.handle('monitor:open-data', event => { requireMainFrame(event); fs.mkdirSync(dataDir, { recursive: true, mode: 0o700 }); return shell.openPath(dataDir); });
    ipcMain.handle('monitor:copy', (event, text) => { requireMainFrame(event); clipboard.writeText(String(text).slice(0, 2 * 1024 * 1024)); return true; });
    createWindow();
    tray = new Tray(makeTrayIcon());
    tray.setToolTip('ModelProbe · 模型探针');
    tray.setContextMenu(Menu.buildFromTemplate([{ label: '打开 ModelProbe', click: () => mainWindow.show() }, { type: 'separator' }, { label: '退出并停止监测', click: () => app.quit() }]));
    tray.on('click', () => mainWindow.show());
    Menu.setApplicationMenu(Menu.buildFromTemplate([{ label: 'ModelProbe', submenu: [{ role: 'about', label: '关于 ModelProbe' }, { type: 'separator' }, ...(process.platform === 'darwin' ? [{ role: 'hide', label: '隐藏' }] : []), { role: 'quit', label: '退出并停止监测' }] }, { role: 'editMenu', label: '编辑' }, { role: 'windowMenu', label: '窗口' }]));
    if (backendError) dialog.showErrorBox('运行环境未就绪', backendError);
  }).catch(() => { dialog.showErrorBox('启动失败', '应用没有完成启动，请检查项目依赖。'); app.quit(); });
  app.on('activate', () => { mainWindow?.show(); });
  app.on('window-all-closed', () => {});
  app.on('before-quit', event => {
    if (quitFinished) return;
    event.preventDefault();
    if (quitting) return;
    quitting = true;
    for (const win of previews) win.destroy();
    for (const win of thumbnailWindows) win.destroy();
    if (!backend || backend.exitCode !== null) { quitFinished = true; app.quit(); return; }
    const deadline = setTimeout(() => {
      // The private pipe normally closes every worker; the fallback also removes the process tree.
      if (process.platform === 'win32') spawnSync('taskkill', ['/PID', String(backend.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore', timeout: 3000 });
      else { try { process.kill(-backend.pid, 'SIGKILL'); } catch { backend.kill('SIGKILL'); } }
      quitFinished = true; app.quit();
    }, 6000);
    backend.once('exit', () => { clearTimeout(deadline); quitFinished = true; app.quit(); });
    // EOF runs Python's finally/close path on both Windows and macOS.
    backend.stdin.end();
  });
}
