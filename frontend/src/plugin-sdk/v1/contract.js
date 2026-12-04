// The host and isolated frame both implement this explicit contract version.
export const UI_CONTRACT_VERSION = 1;

export function createFrameUi(request) {
  return Object.freeze({
    version: UI_CONTRACT_VERSION,
    runAction: (action, params = {}) => request('runAction', { action, params }),
    request: (command, params = {}) => request('command', { command, params }),
    getTask: (taskId) => request('taskStatus', { taskId }),
    loadImage: (source) => request('loadImage', { source }),
    downloadFile: (filename, content, options = {}) => request('downloadFile', { filename, content, options }),
    notify: (options) => request('notify', options),
  });
}
