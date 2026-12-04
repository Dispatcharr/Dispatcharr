import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Alert } from '@mantine/core';
import API from '../api';
import { createPluginHostUi, loadPluginFrameAssets, supportsPluginFrame } from './pluginFrameAssets';
import PluginPageLoading from './PluginPageLoading';

// No allow-same-origin: the frame has an opaque origin and cannot access the
// host's storage, cookies, DOM, or JavaScript objects. Its CSP forbids network
// access; the only supported host operations are handled on the message port.
const FRAME_DOCUMENT = `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval' blob:; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'">
<style>html,body{margin:0;background:transparent}#root{display:flow-root}</style></head><body><div id="root"></div>
<script>addEventListener('message',function init(e){
  if(e.source!==parent||e.data?.type!=='dispatcharr-plugin-init'||e.ports.length!==1)return;
  removeEventListener('message',init);
  window.__PLUGIN_FRAME_INIT__={...e.data.init,port:e.ports[0]};
  const url=URL.createObjectURL(new Blob([e.data.runtime],{type:'text/javascript'}));
  const script=document.createElement('script');
  script.onload=()=>URL.revokeObjectURL(url);
  script.onerror=()=>{URL.revokeObjectURL(url);e.ports[0].postMessage({type:'error',message:'Unable to load plugin runtime'});};
  script.src=url;document.head.appendChild(script);
});</script></body></html>`;

export default function PluginFrontend({ pluginKey, pluginName, actions, page, contract }) {
  const frame = useRef(null);
  const frameLoaded = useRef(false);
  const port = useRef(null);
  const pageRef = useRef(page);
  const sdk = useMemo(() => supportsPluginFrame(contract) ? createPluginHostUi(contract, { pluginKey, pluginName, actions }) : null,
    [pluginKey, pluginName, actions, contract]);
  const sdkRef = useRef(sdk);
  sdkRef.current = sdk;
  pageRef.current = page;
  const [state, setState] = useState({ loading: true });
  const [height, setHeight] = useState(400);
  const [frameReady, setFrameReady] = useState(false);

  useEffect(() => {
    const updateViewport = () => {
      if (!frame.current || !port.current) return;
      const rect = frame.current.getBoundingClientRect();
      const top = Math.max(0, -rect.top);
      const visibleHeight = Math.min(rect.height - top, window.innerHeight - Math.max(0, rect.top));
      if (visibleHeight > 0) port.current.postMessage({ type: 'viewport', top, height: visibleHeight });
    };
    window.addEventListener('scroll', updateViewport, true);
    window.addEventListener('resize', updateViewport);
    updateViewport();
    return () => {
      window.removeEventListener('scroll', updateViewport, true);
      window.removeEventListener('resize', updateViewport);
    };
  }, [height, state.ready]);

  useEffect(() => {
    let active = true;
    let channel;
    let loadTimeout;
    setState({ loading: true });
    if (!supportsPluginFrame(contract)) {
      setState({ error: new Error(`Unsupported plugin frontend contract: ${contract}`) });
      return undefined;
    }
    if (!frameReady) return undefined;
    Promise.all([
      API.getPluginFrontendSource(pluginKey),
      loadPluginFrameAssets(contract),
    ]).then(([{ source, entry, revision }, [runtime, cachedWasm]]) => {
      if (!active || !frame.current?.contentWindow) return;
      // Transfer a copy so the cached compiler bytes remain available to the next frame.
      const wasm = cachedWasm.slice(0);
      channel = new MessageChannel();
      port.current = channel.port1;
      let inFlight = 0;
      const moduleCache = new Map();
      let moduleBytes = new TextEncoder().encode(source).byteLength;
      channel.port1.onmessage = async ({ data }) => {
        if (!active || !data || typeof data !== 'object') return;
        if (data.type === 'height' && Number.isFinite(data.height)) {
          setHeight(Math.max(200, Math.min(100000, Math.ceil(data.height))));
        } else if (data.type === 'ready') {
          clearTimeout(loadTimeout);
          setState({ ready: true });
        } else if (data.type === 'error') {
          clearTimeout(loadTimeout);
          setState({ error: new Error(String(data.message).slice(0, 1000)) });
        } else if (data.type === 'request' && Number.isSafeInteger(data.id)) {
          let result;
          let error;
          let counted = false;
          try {
            const payloadSize = new TextEncoder().encode(JSON.stringify(data.payload) || '').byteLength;
            const maxPayloadSize = ['command', 'downloadFile'].includes(data.method) ? 64 * 1024 * 1024 : 65536;
            if (inFlight >= 10 || payloadSize > maxPayloadSize) throw new Error('Plugin request limit exceeded');
            inFlight++;
            counted = true;
            if (data.method === 'runAction') {
              const { action, params } = data.payload || {};
              if (typeof action !== 'string' || !params || typeof params !== 'object' || Array.isArray(params)) throw new Error('Invalid action request');
              result = await sdkRef.current.runAction(action, params);
            } else if (data.method === 'command') {
              const { command, params } = data.payload || {};
              if (typeof command !== 'string' || !command || command.length > 128 || !params || typeof params !== 'object' || Array.isArray(params)) throw new Error('Invalid plugin command');
              result = await sdkRef.current.request(command, params);
            } else if (data.method === 'taskStatus') {
              result = await sdkRef.current.getTask(data.payload?.taskId);
            } else if (data.method === 'loadImage') {
              result = await sdkRef.current.loadImage(data.payload?.source);
            } else if (data.method === 'downloadFile') {
              result = sdkRef.current.downloadFile(data.payload?.filename, data.payload?.content, data.payload?.options);
            } else if (data.method === 'loadModule') {
              const path = data.payload?.path;
              if (typeof path !== 'string' || path.length > 255) throw new Error('Invalid module path');
              if (!moduleCache.has(path)) {
                if (moduleCache.size >= 99) throw new Error('Plugin module limit exceeded');
                const module = await API.getPluginFrontendSource(pluginKey, path, revision);
                moduleBytes += new TextEncoder().encode(module.source).byteLength;
                if (moduleBytes > 2 * 1024 * 1024) throw new Error('Plugin source limit exceeded');
                moduleCache.set(path, module.source);
              }
              result = moduleCache.get(path);
            } else if (data.method === 'notify') {
              sdkRef.current.notify(data.payload);
            } else throw new Error('Unsupported plugin request');
          } catch (exception) {
            error = String(exception?.message || 'Plugin request failed');
          } finally {
            if (counted) inFlight--;
          }
          if (active) channel.port1.postMessage({ type: 'response', id: data.id, result, error });
        }
      };
      frame.current.contentWindow.postMessage({
        type: 'dispatcharr-plugin-init', runtime,
        init: { source, entry, wasm, page: pageRef.current, contract, colorScheme: document.documentElement.dataset.mantineColorScheme || 'dark' },
      }, '*', [channel.port2, wasm]);
      loadTimeout = setTimeout(() => {
        if (active) setState({ error: new Error('Plugin frame did not start. Check browser and content security policy support.') });
      }, 20000);
    }).catch((error) => { if (active) setState({ error }); });
    return () => { active = false; clearTimeout(loadTimeout); channel?.port1.close(); if (port.current === channel?.port1) port.current = null; };
  }, [pluginKey, contract, frameReady]);

  useEffect(() => { port.current?.postMessage({ type: 'page', page }); }, [page]);

  return <>
    {state.loading && <PluginPageLoading />}
    {state.error && <Alert color="red" title="Unable to load plugin page">{String(state.error.message || state.error)}</Alert>}
    <iframe ref={frame} title={`${pluginName || pluginKey} plugin page`} sandbox="allow-scripts" onLoad={() => {
      if (frameLoaded.current) {
        port.current?.close();
        setFrameReady(false);
        setState({ error: new Error('Plugin frame navigated away from its sandbox') });
      } else {
        frameLoaded.current = true;
        setFrameReady(true);
      }
    }}
      srcDoc={FRAME_DOCUMENT} referrerPolicy="no-referrer" scrolling="no"
      style={{ display: state.ready ? 'block' : 'none', border: 0, width: '100%', height }} />
  </>;
}
