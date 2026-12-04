import { notifications } from '@mantine/notifications';
import API from '../../api';
import { refreshAfterPluginAction, usePluginStore } from '../../store/plugins';
import { UI_CONTRACT_VERSION } from './contract';

export function createHostUi({ pluginKey, pluginName, actions }) {
  return {
    version: UI_CONTRACT_VERSION,
    request: async (command, params = {}) => {
      const response = await API.requestPluginPage(pluginKey, command, params);
      if (response?.success && response.result?.status !== 'error') refreshAfterPluginAction(response.result);
      return response;
    },
    getTask: async (taskId) => {
      if (typeof taskId !== 'string' || !taskId || taskId.length > 128) throw new Error('Invalid task ID');
      const tasks = await API.getPluginTaskHistory(pluginKey);
      return tasks.find((task) => task.task_id === taskId) || null;
    },
    loadImage: async (source) => {
      const result = await API.loadPluginImage(pluginKey, source);
      if (typeof result?.src !== 'string' || result.src.length > 1400000 || !/^data:image\/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/]+=*$/.test(result.src)) {
        throw new Error('Invalid image response');
      }
      return result.src;
    },
    downloadFile: (filename, content, options = {}) => {
      if (typeof filename !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9._ -]{0,199}$/.test(filename)) {
        throw new Error('Invalid download filename');
      }
      if (typeof content !== 'string' || !options || typeof options !== 'object' || Array.isArray(options)) throw new Error('Invalid download content');
      const { mimeType = 'application/octet-stream', encoding = 'utf8' } = options;
      if (typeof mimeType !== 'string' || mimeType.length > 127 || !/^[a-zA-Z0-9!#$&^_.+-]+\/[a-zA-Z0-9!#$&^_.+-]+$/.test(mimeType)) throw new Error('Invalid download MIME type');
      let bytes;
      if (encoding === 'utf8') bytes = new TextEncoder().encode(content);
      else if (encoding === 'base64') {
        try { bytes = Uint8Array.from(atob(content), (char) => char.charCodeAt(0)); }
        catch { throw new Error('Invalid base64 download content'); }
      } else throw new Error('Invalid download encoding');
      if (bytes.byteLength > 64 * 1024 * 1024) throw new Error('Download is too large');
      const url = URL.createObjectURL(new Blob([bytes], { type: mimeType }));
      const link = document.createElement('a');
      try {
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
      } finally {
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
    },
    runAction: async (action, params = {}) => {
      if (!actions?.some((item) => item.id === action)) throw new Error('Unknown plugin action');
      const response = await API.runPluginAction(pluginKey, action, params);
      if (response?.status === 'started' && response.task_id) {
        const definition = actions.find((item) => item.id === action);
        usePluginStore.getState().startPluginTask(response.task_id, {
          pluginKey, plugin: pluginName, actionId: action,
          actionLabel: definition?.label || action, trigger: response.trigger,
        });
      } else if (response?.success) {
        refreshAfterPluginAction(response.result);
      }
      return response;
    },
    notify: (options) => {
      if (!options || typeof options.message !== 'string') throw new Error('Invalid notification');
      notifications.show({
        message: options.message.slice(0, 1000),
        title: typeof options.title === 'string' ? options.title.slice(0, 100) : undefined,
        color: typeof options.color === 'string' ? options.color.slice(0, 30) : undefined,
      });
    },
  };
}
