import { contextBridge, ipcRenderer } from 'electron';
import type { DesktopAPI } from '../shared/types';
const api: DesktopAPI = {
  gallery: () => ipcRenderer.invoke('gallery:list'), importImages: () => ipcRenderer.invoke('gallery:import'),
  loadMediaQueue: () => ipcRenderer.invoke('media:queue:load'),
  selectMediaFrame: input => ipcRenderer.invoke('media:queue:frame', input),
  openMediaSource: queueId => ipcRenderer.invoke('media:source:open', queueId),
  remove: id => ipcRenderer.invoke('gallery:remove', id), select: (id, mode) => ipcRenderer.invoke('session:select', { id, mode }),
  analyze: input => ipcRenderer.invoke('session:analyze', input), cancel: () => ipcRenderer.invoke('session:cancel'),
  openSource: sourceId => ipcRenderer.invoke('knowledge:source', sourceId),
  keyStatus: () => ipcRenderer.invoke('key:status'), saveKey: key => ipcRenderer.invoke('key:save', key),
  clearKey: () => ipcRenderer.invoke('key:clear'), testConnection: () => ipcRenderer.invoke('key:test')
};
contextBridge.exposeInMainWorld('yinduren', api);
