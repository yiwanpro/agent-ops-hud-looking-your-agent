/* AGENT OPS HUD — preload：最小化桌面桥
   置顶/隐藏/退出 + 迷你窗切换与模式事件 + API 配置读写 + 桌面模式标记 */
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('hudAPI', {
  isDesktop: true,
  setAlwaysOnTop: v => ipcRenderer.send('hud', 'alwaysOnTop', !!v),
  hide: () => ipcRenderer.send('hud', 'hide'),
  quit: () => ipcRenderer.send('hud', 'quit'),
  saveApiConfig: cfg => ipcRenderer.invoke('config:save', cfg),
  setMini: v => ipcRenderer.send('hud:mini', !!v),
  onMode: cb => ipcRenderer.on('hud:mode', (_e, m) => { try { cb(m); } catch {} }),
});
