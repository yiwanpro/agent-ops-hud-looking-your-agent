/* ============================================================
   AGENT OPS HUD — Electron 主进程 (macOS / Windows 双端)
   无边框 · 透明 · 常驻挂件 + agent_server sidecar
   ------------------------------------------------------------
   生命周期：启动 → 静默拉起 Python 采集/自动化服务；
             退出 → 以进程组方式回收 Python 及其全部子进程，不残留僵尸。
   窗口能力：resizable / maximizable / minimizable · 最小 320×360；
             默认不置顶（像原生 App 一样切走即退后台，PIN 按钮可手动置顶）；
             「迷你窗」模式 ↔ 完整窗口，动画缩放且记忆原尺寸。
   sidecar 解析：
     · 开发模式  → 项目内 venv / 系统 Python 运行 agent_server.py
                   （候选链自动降级：坏掉的 venv 不阻塞启动）
     · 生产打包  → process.resourcesPath/bin 下的 PyInstaller 独立二进制
                   (macOS: agent_server · Windows: agent_server.exe)
                   彻底脱离系统全局 python3 环境
   快捷键：macOS Option+Space / Windows Alt+Space 一键隐藏 / 唤出。
   ============================================================ */
'use strict';
const { app, BrowserWindow, globalShortcut, ipcMain } = require('electron');
const { spawn } = require('node:child_process');
const path = require('node:path');
const fs = require('node:fs');
const os = require('node:os');

let win = null;
let py = null;
let quitting = false;

const isPackaged = app.isPackaged;
const isWin = process.platform === 'win32';
const isMac = process.platform === 'darwin';
const HUD_HTML = isPackaged
  ? path.join(process.resourcesPath, 'hud', 'agent_hud.html')
  : path.join(__dirname, '..', 'agent_hud.html');
const PY_SCRIPT = path.join(__dirname, '..', 'agent_server.py');

/* ---- 用户级配置文件 (API Key 等, 永不入包、永不入库) ---- */
const ENV_FILE = path.join(os.homedir(), '.agent-ops-hud.env');
const CONFIG_KEYS = ['OPENAI_BASE_URL', 'OPENAI_API_KEY', 'AGENT_MODEL'];

/* ---- 迷你悬浮窗模式 ---- */
const MINI_SIZE = { width: 320, height: 380 };
let savedBounds = null;   // 进入迷你窗前的完整窗口 bounds，还原时恢复
let miniMode = false;

/* ---- 生产模式 sidecar: resources/bin 下 PyInstaller 独立二进制 ---- */
function sidecarBinary() {
  return path.join(process.resourcesPath, 'bin', isWin ? 'agent_server.exe' : 'agent_server');
}

/* ---- 开发模式 sidecar 解释器候选链（venv 坏了自动降级，不阻塞启动） ---- */
function pythonCandidates() {
  const vpy = (...p) => path.join(__dirname, '..', ...p);
  return [
    ...(isWin
      ? [vpy('.venv', 'Scripts', 'python.exe'), vpy('.venv_build', 'Scripts', 'python.exe')]
      : [vpy('.venv', 'bin', 'python'), vpy('.venv_build', 'bin', 'python')]),
    isWin ? 'python' : 'python3',
  ];
}

function log(...m) { console.log('[sidecar]', ...m); }

function startPython(attempt = 0) {
  let bin, args;
  let pyLastErr = '';
  if (isPackaged) {
    bin = sidecarBinary();
    if (!fs.existsSync(bin)) {
      log('sidecar binary missing ::', bin, '→ HUD 将以 MOCK 模式运行');
      return;
    }
    args = [];
  } else {
    const candidates = pythonCandidates();
    bin = candidates[Math.min(attempt, candidates.length - 1)];
    args = [PY_SCRIPT];
  }
  try {
    // detached → 自成进程组；退出时整组回收（连带 agent_server 自己拉起的 playground 子服务）
    py = spawn(bin, args, {
      detached: true,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: { ...process.env, PYTHONUNBUFFERED: '1' },
      windowsHide: true, // Windows: 不闪出控制台窗口
    });
    py.stdout.on('data', d => log(String(d).trim()));
    py.stderr.on('data', d => {
      const s = String(d);
      pyLastErr = (pyLastErr + s).slice(-4000);
      process.stdout.write('[sidecar:err] ' + s);
    });
    py.on('exit', code => {
      log('exited ::', code);
      py = null;
      // 端口被其他实例占用 → 换解释器无意义, 不重试
      const portBusy = /address already in use|EADDRINUSE|only one usage of each socket/i.test(pyLastErr);
      if (portBusy) {
        log('port busy :: sidecar 无法绑定端口 → HUD 以 MOCK 模式运行 (关闭占用端口的旧实例后重启即可恢复 LIVE)');
        return;
      }
      // 开发模式下 sidecar 启动即失败（venv 损坏等）→ 自动尝试下一个解释器候选
      if (!isPackaged && !quitting && code !== 0 && attempt + 1 < pythonCandidates().length) {
        log('sidecar crashed early ::', bin, '→ trying next python candidate');
        setTimeout(() => startPython(attempt + 1), 300);
      }
    });
    log('spawned ::', bin, ...args, 'pid', py.pid);
  } catch (e) {
    log('spawn failed ::', e.message, '→ HUD 将以 MOCK 模式运行');
    py = null;
  }
}

function stopPython() {
  if (!py) return;
  const pid = py.pid;
  py = null;
  try { process.kill(-pid, 'SIGTERM'); } catch { try { process.kill(pid, 'SIGTERM'); } catch {} }
  setTimeout(() => {
    try { process.kill(-pid, 'SIGKILL'); } catch { try { process.kill(pid, 'SIGKILL'); } catch {} }
  }, 1500);
  log('process group', pid, 'terminated');
}

function createWindow() {
  // macOS: 原生红黄绿窗口控制按钮（隐藏标题栏但保留系统按钮，功能完整：关闭/最小化到程序坞/全屏缩放）。
  // 注意必须保留默认 frame（不能 frame:false），否则 traffic lights 不会渲染。
  // Windows: 维持无边框（frame:false），无红黄绿概念。
  const macChrome = isMac
    ? { titleBarStyle: 'hiddenInset', trafficLightPosition: { x: 14, y: 14 } }
    : { frame: false };
  win = new BrowserWindow({
    width: 1500,
    height: 900,
    minWidth: 320,                // 自由缩放下限（迷你悬浮窗尺寸量级）
    minHeight: 360,
    transparent: true,            // 透明支持：纯黑面板与桌面自然融合
    hasShadow: false,
    backgroundColor: '#00000000',
    alwaysOnTop: false,           // 默认不置顶：切到其他软件时像原生 App 一样自动退到后台
    resizable: true,              // 原生窗口自由调节大小（迷你模式同样可拖拽边缘微调）
    maximizable: true,
    minimizable: true,
    fullscreenable: true,
    show: false,
    ...macChrome,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  win.loadFile(HUD_HTML);
  win.once('ready-to-show', () => win.show());
  win.on('closed', () => { win = null; });
}

/* ---- 迷你窗 ↔ 完整窗口 的平滑尺寸切换 ---- */
function animatedResize(target, done) {
  if (isMac) {                                   // macOS: 原生动画
    win.setBounds(target, { animate: true });
    setTimeout(done, 300);
    return;
  }
  const b = win.getBounds();                     // 其他平台: 手动缓动
  const steps = 8, dt = 28;
  let i = 0;
  const timer = setInterval(() => {
    i++;
    const k = Math.min(1, i / steps);
    const e = 1 - Math.pow(1 - k, 3);            // easeOutCubic
    win.setBounds({
      x: b.x, y: b.y,
      width: Math.round(b.width + (target.width - b.width) * e),
      height: Math.round(b.height + (target.height - b.height) * e),
    });
    if (k >= 1) { clearInterval(timer); done(); }
  }, dt);
}

app.whenReady().then(() => {
  if (isMac) app.dock?.hide();   // 纯挂件：不占 Dock (macOS)
  startPython();
  createWindow();
  try {
    const toggleKey = isMac ? 'Option+Space' : 'Alt+Space';
    globalShortcut.register(toggleKey, () => {
      if (!win) return;
      if (win.isMinimized()) { win.restore(); win.show(); win.focus(); }  // 黄灯最小化后快捷键唤回
      else if (win.isVisible()) win.hide();
      else { win.show(); win.focus(); }
    });
  } catch (e) { log('global shortcut failed ::', e.message); }
});

/* ============================================================
   API 配置 IPC — 渲染进程「⚙ API 配置」面板经此写入用户目录
   文件位置固定为 ~/.agent-ops-hud.env，权限 0600；
   打包产物内绝不携带该文件与任何密钥。
   ============================================================ */
function upsertEnvFile(updates) {
  let lines = [];
  try { lines = fs.readFileSync(ENV_FILE, 'utf8').split(/\r?\n/); } catch { lines = []; }
  for (const [k, v] of Object.entries(updates)) {
    if (!CONFIG_KEYS.includes(k) || v == null || String(v) === '') continue; // 空值 = 保持原状
    const line = `${k}=${String(v).replace(/\r?\n/g, '')}`;
    const re = new RegExp(`^\\s*(?:export\\s+)?${k}\\s*=`);
    const idx = lines.findIndex(l => re.test(l));
    if (idx >= 0) lines[idx] = line;
    else lines.push(line);
  }
  while (lines.length && lines[lines.length - 1].trim() === '') lines.pop();
  fs.mkdirSync(path.dirname(ENV_FILE), { recursive: true });
  fs.writeFileSync(ENV_FILE, lines.join('\n') + (lines.length ? '\n' : ''), { mode: 0o600 });
  try { fs.chmodSync(ENV_FILE, 0o600); } catch {}
}

ipcMain.handle('config:save', async (_e, cfg) => {
  if (!cfg || typeof cfg !== 'object') return { ok: false, error: 'invalid payload' };
  upsertEnvFile(cfg);
  return { ok: true, path: ENV_FILE };
});

/* ---- 迷你窗切换 IPC：缩小(记忆 bounds) / 还原(恢复 bounds) ---- */
ipcMain.on('hud:mini', (_e, want) => {
  if (!win || win.isDestroyed()) return;
  const toMini = !!want;
  if (toMini === miniMode) { win.webContents.send('hud:mode', miniMode ? 'mini' : 'full'); return; }
  if (toMini) {
    savedBounds = win.getBounds();
    animatedResize({ x: savedBounds.x, y: savedBounds.y, ...MINI_SIZE }, () => {
      miniMode = true;
      win.webContents.send('hud:mode', 'mini');
    });
  } else {
    const t = savedBounds || win.getBounds();
    animatedResize({ x: t.x, y: t.y, width: t.width, height: t.height }, () => {
      miniMode = false;
      win.webContents.send('hud:mode', 'full');
    });
  }
});

ipcMain.on('hud', (_e, cmd, arg) => {
  if (!win) return;
  if (cmd === 'alwaysOnTop') {
    win.setAlwaysOnTop(!!arg, arg ? 'floating' : 'normal');
  } else if (cmd === 'hide') win.hide();
  else if (cmd === 'quit') { quitting = true; stopPython(); app.quit(); }
});

app.on('before-quit', () => { quitting = true; stopPython(); });
app.on('will-quit', () => { try { globalShortcut.unregisterAll(); } catch {} });
app.on('window-all-closed', () => { stopPython(); app.quit(); });
app.on('activate', () => { if (!win) createWindow(); });
process.on('exit', () => { if (!quitting) stopPython(); });
