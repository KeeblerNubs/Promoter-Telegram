'use strict';

const { contextBridge, ipcRenderer } = require('electron');

// Only these functions are exposed to the page. No raw ipcRenderer access.
contextBridge.exposeInMainWorld('setup', {
  status: () => ipcRenderer.invoke('app:status'),
  openFolder: () => ipcRenderer.invoke('app:openFolder'),

  loadEnv: () => ipcRenderer.invoke('env:load'),
  saveEnv: (state) => ipcRenderer.invoke('env:save', state),

  setupPython: () => ipcRenderer.invoke('python:setup'),
  validateToken: (token) => ipcRenderer.invoke('bot:validateToken', token),

  startLogin: (opts) => ipcRenderer.invoke('session:start', opts),
  sendLoginInput: (text) => ipcRenderer.invoke('session:send', text),
  cancelLogin: () => ipcRenderer.invoke('session:cancel'),

  startBot: () => ipcRenderer.invoke('bot:start'),
  stopBot: () => ipcRenderer.invoke('bot:stop'),

  onSetupLog: (cb) => ipcRenderer.on('setup:log', (_e, payload) => cb(payload)),
  onSessionEvent: (cb) => ipcRenderer.on('session:event', (_e, payload) => cb(payload)),
  onBotLog: (cb) => ipcRenderer.on('bot:log', (_e, line) => cb(line)),
  onBotStatus: (cb) => ipcRenderer.on('bot:status', (_e, payload) => cb(payload)),
});
