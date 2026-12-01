/* AGENT OPS HUD — preload：最小化桌面桥
   拖拽/置顶/隐藏/退出 + API 配置读写（写入 ~/.agent-ops-hud.env）+ 桌面模式标记 */
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('hudAPI', {
  isDesktop: true,
  setAlwaysOnTop: v => ipcRenderer.send('hud', 'alwaysOnTop', !!v),
  hide: () => ipcRenderer.send('hud', 'hide'),
  quit: () => ipcRenderer.send('hud', 'quit'),
  saveApiConfig: cfg => ipcRenderer.invoke('config:save', cfg),
});
