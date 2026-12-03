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
