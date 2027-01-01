const { contextBridge, ipcRenderer } = require('electron')
contextBridge.exposeInMainWorld('browser', {
  command: (action,value) => ipcRenderer.invoke('command',action,value),
  listen: handler => ipcRenderer.on('state', (_,type,data) => handler(type,data))
})
