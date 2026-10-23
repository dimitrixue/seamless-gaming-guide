import { contextBridge, ipcRenderer } from 'electron';
import type { DesktopAPI } from '../shared/types';
const api: DesktopAPI = {
  gallery: () => ipcRenderer.invoke('gallery:list'), importImages: () => ipcRenderer.invoke('gallery:import'),
  remove: id => ipcRenderer.invoke('gallery:remove', id), select: (id, mode) => ipcRenderer.invoke('session:select', { id, mode }),
  guideCatalog: () => ipcRenderer.invoke('guide:catalog'), updateContext: context => ipcRenderer.invoke('session:context', context),
  updateRegions: rois => ipcRenderer.invoke('session:regions', rois), recognize: () => ipcRenderer.invoke('session:recognize'),
  confirmLocation: input => ipcRenderer.invoke('session:confirm-location', input),
  localize: input => ipcRenderer.invoke('session:localize', input), mapView: () => ipcRenderer.invoke('map:view'),
  routeTo: target_id => ipcRenderer.invoke('session:route', target_id), invalidatePosition: () => ipcRenderer.invoke('session:invalidate-position'),
  analyze: input => ipcRenderer.invoke('session:analyze', input), cancel: () => ipcRenderer.invoke('session:cancel'),
  keyStatus: () => ipcRenderer.invoke('key:status'), saveKey: key => ipcRenderer.invoke('key:save', key),
  clearKey: () => ipcRenderer.invoke('key:clear'), testConnection: () => ipcRenderer.invoke('key:test')
};
contextBridge.exposeInMainWorld('yinduren', api);
