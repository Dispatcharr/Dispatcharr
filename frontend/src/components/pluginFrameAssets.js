import runtimeUrl from '../plugin-sdk/v1/FrameRuntime.jsx?worker&url';
import wasmUrl from '@swc/wasm-web/wasm_bg.wasm?url';
import { UI_CONTRACT_VERSION } from '../plugin-sdk/v1/contract';
import { createHostUi } from '../plugin-sdk/v1/host';

const frameAssets = { runtimeUrl: import.meta.env.DEV ? '/__dispatcharr_plugin_frame.js' : runtimeUrl, wasmUrl };
const FRAME_LOADERS = { [UI_CONTRACT_VERSION]: { ...frameAssets, createHostUi } };
const cachedAssets = new Map();

export function supportsPluginFrame(contract) {
  return Object.hasOwn(FRAME_LOADERS, contract);
}

export function createPluginHostUi(contract, options) {
  if (!supportsPluginFrame(contract)) throw new Error(`Unsupported plugin frontend contract: ${contract}`);
  return FRAME_LOADERS[contract].createHostUi(options);
}

export function loadPluginFrameAssets(contract) {
  if (!supportsPluginFrame(contract)) {
    return Promise.reject(new Error(`Unsupported plugin frontend contract: ${contract}`));
  }
  if (!cachedAssets.has(contract)) {
    const loader = FRAME_LOADERS[contract];
    const assets = Promise.all([
      fetch(loader.runtimeUrl).then((response) => {
        if (!response.ok) throw new Error('Unable to load plugin runtime');
        return response.text();
      }),
      fetch(loader.wasmUrl).then((response) => {
        if (!response.ok) throw new Error('Unable to load JSX compiler');
        return response.arrayBuffer();
      }),
    ]).catch((error) => {
      cachedAssets.delete(contract);
      throw error;
    });
    cachedAssets.set(contract, assets);
  }
  return cachedAssets.get(contract);
}
