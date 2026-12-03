// Expose a small, fixed desktop API; preview windows never load this bridge.
const { contextBridge, ipcRenderer } = require('electron');
contextBridge.exposeInMainWorld('monitor', {
  call: (method, params = {}) => ipcRenderer.invoke('monitor:call', method, params),
  saveProvider: params => ipcRenderer.invoke('monitor:save-provider', params),
  chooseSourceDatabase: () => ipcRenderer.invoke('monitor:choose-source'),
  preview: jobId => ipcRenderer.invoke('monitor:preview', jobId),
  thumbnail: jobId => ipcRenderer.invoke('monitor:thumbnail', jobId),
  openDataDir: () => ipcRenderer.invoke('monitor:open-data'),
  copyText: text => ipcRenderer.invoke('monitor:copy', text)
});
