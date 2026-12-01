/* ============================================================
   AGENT OPS HUD — Electron 主进程 (macOS / Windows 双端)
   无边框 · 透明 · 置顶常驻挂件 + agent_server sidecar
   ------------------------------------------------------------
   生命周期：启动 → 静默拉起 Python 采集/自动化服务；
             退出 → 以进程组方式回收 Python 及其全部子进程，不残留僵尸。
   sidecar 解析：
     · 开发模式  → 项目内 venv / 系统 Python 运行 agent_server.py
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

/* ---- 生产模式 sidecar: resources/bin 下 PyInstaller 独立二进制 ---- */
function sidecarBinary() {
  return path.join(process.resourcesPath, 'bin', isWin ? 'agent_server.exe' : 'agent_server');
}

/* ---- 解析 sidecar Python：优先项目 venv（dev），兜底系统解释器 ---- */
function findPython() {
  const venvPy = isWin
    ? path.join(__dirname, '..', '.venv', 'Scripts', 'python.exe')
    : path.join(__dirname, '..', '.venv', 'bin', 'python');
  const cands = [
    isPackaged ? null : venvPy,
    isWin ? 'python' : 'python3',
  ].filter(Boolean);
  for (const c of cands) {
    if (c.includes(path.sep) || c.includes('/')) {
      if (fs.existsSync(c)) return c;
    } else {
      return c; // 系统 PATH 内的解释器
    }
  }
  return isWin ? 'python' : 'python3';
}

function log(...m) { console.log('[sidecar]', ...m); }

function startPython() {
  let bin, args;
  if (isPackaged) {
    bin = sidecarBinary();
    if (!fs.existsSync(bin)) {
      log('sidecar binary missing ::', bin, '→ HUD 将以 MOCK 模式运行');
      return;
    }
    args = [];
  } else {
    bin = findPython();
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
    py.stderr.on('data', d => process.stdout.write('[sidecar:err] ' + String(d)));
    py.on('exit', code => { log('exited ::', code); py = null; });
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
  win = new BrowserWindow({
    width: 1500,
    height: 900,
    minWidth: 980,
    minHeight: 640,
    frame: false,                 // 无边框：去掉原生标题栏
    transparent: true,            // 透明支持：纯黑面板与桌面自然融合
    hasShadow: false,
    backgroundColor: '#00000000',
    alwaysOnTop: true,            // 默认桌面级常驻置顶
    fullscreenable: true,
    resizable: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  win.setAlwaysOnTop(true, 'floating');
  win.loadFile(HUD_HTML);
  win.once('ready-to-show', () => win.show());
  win.on('closed', () => { win = null; });
}

app.whenReady().then(() => {
  if (isMac) app.dock?.hide();   // 纯挂件：不占 Dock (macOS)
  startPython();
  createWindow();
  try {
    const toggleKey = isMac ? 'Option+Space' : 'Alt+Space';
    globalShortcut.register(toggleKey, () => {
      if (!win) return;
      if (win.isVisible()) win.hide();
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

ipcMain.on('hud', (_e, cmd, arg) => {
  if (!win) return;
  if (cmd === 'alwaysOnTop') {
    win.setAlwaysOnTop(!!arg, 'floating');
    win.setAlwaysOnTop(!!arg, arg ? 'floating' : 'normal');
  } else if (cmd === 'hide') win.hide();
  else if (cmd === 'quit') { quitting = true; stopPython(); app.quit(); }
});

app.on('before-quit', () => { quitting = true; stopPython(); });
app.on('will-quit', () => { try { globalShortcut.unregisterAll(); } catch {} });
app.on('window-all-closed', () => { stopPython(); app.quit(); });
app.on('activate', () => { if (!win) createWindow(); });
process.on('exit', () => { if (!quitting) stopPython(); });
