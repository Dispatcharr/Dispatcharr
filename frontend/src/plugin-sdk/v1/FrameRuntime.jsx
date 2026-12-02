import React from 'react';
import { createRoot } from 'react-dom/client';
import * as Mantine from '@mantine/core';
import * as MantineHooks from '@mantine/hooks';
import * as MantineCharts from '@mantine/charts';
import mantineStyles from '@mantine/core/styles.css?inline';
import chartStyles from '@mantine/charts/styles.css?inline';
import initCompiler, { parseSync, transformSync } from '@swc/wasm-web';
import { ChartBar, Clock, Database, FileText, Folder, Globe, Info, LayoutDashboard,
  List, Play, Search, Settings, SlidersHorizontal } from 'lucide-react';
import mantineTheme from '../../mantineTheme';
import { loadPluginModules } from './moduleLoader';
import { createFrameUi, UI_CONTRACT_VERSION } from './contract';

const { source, entry, wasm, port, page, contract, colorScheme } = window.__PLUGIN_FRAME_INIT__;
delete window.__PLUGIN_FRAME_INIT__;

const frameStyles = `
  html, body { background-color: transparent; overflow: hidden; }
  .plugin-frame-content { padding: 12px; }
  @media (min-width: 75em) { .plugin-frame-content { padding: 16px 24px; } }
  .mantine-Modal-inner, .mantine-Drawer-inner {
    top: var(--plugin-viewport-top, 0px) !important;
    bottom: auto !important;
    height: var(--plugin-viewport-height, 100vh) !important;
  }
  .mantine-Modal-content, .mantine-Drawer-content {
    max-height: calc(var(--plugin-viewport-height, 100vh) - 2 * var(--modal-y-offset, 5vh));
  }
`;
for (const css of [mantineStyles, chartStyles, frameStyles]) {
  const style = document.createElement('style');
  style.textContent = css;
  document.head.appendChild(style);
}

let nextId = 0;
const pending = new Map();
let currentPage = page;
let Component;
const root = createRoot(document.getElementById('root'));

function request(method, payload) {
  return new Promise((resolve, reject) => {
    const id = ++nextId;
    pending.set(id, { resolve, reject });
    port.postMessage({ type: 'request', id, method, payload });
  });
}

const ui = createFrameUi(request);

class FrameErrorBoundary extends React.Component {
  state = { error: null };

  static getDerivedStateFromError(error) {
    return { error };
  }

  render() {
    if (this.state.error) return <Mantine.Alert color="red" title="Plugin page failed">{String(this.state.error.message || this.state.error)}</Mantine.Alert>;
    return this.props.children;
  }
}

function FrameReady() {
  React.useEffect(() => { port.postMessage({ type: 'ready' }); }, []);
  return null;
}

function render() {
  root.render(<Mantine.MantineProvider theme={mantineTheme} forceColorScheme={colorScheme}>
    <Mantine.Box className="plugin-frame-content">
      <FrameErrorBoundary key={currentPage}><Component page={currentPage} ui={ui} /></FrameErrorBoundary>
    </Mantine.Box>
    <FrameReady />
  </Mantine.MantineProvider>);
}

port.onmessage = (event) => {
  const message = event.data;
  if (message?.type === 'page' && typeof message.page === 'string') {
    currentPage = message.page;
    if (Component) render();
  } else if (message?.type === 'viewport' && Number.isFinite(message.top) && Number.isFinite(message.height)) {
    document.documentElement.style.setProperty('--plugin-viewport-top', `${Math.max(0, message.top)}px`);
    document.documentElement.style.setProperty('--plugin-viewport-height', `${Math.max(1, message.height)}px`);
  } else if (message?.type === 'response' && pending.has(message.id)) {
    const handlers = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) handlers.reject(new Error(message.error));
    else handlers.resolve(message.result);
  }
};

async function start() {
  if (contract !== UI_CONTRACT_VERSION) throw new Error('Unsupported plugin UI contract');
  await initCompiler({ module_or_path: wasm });
  const entryPath = entry || 'index.jsx';
  const modules = await loadPluginModules(entryPath, source,
    (text) => parseSync(text, { syntax: 'ecmascript', jsx: true }),
    (path) => request('loadModule', { path }));
  // These bindings are local to the opaque-origin iframe, never the host page.
  const Icons = { ChartBar, Clock, Database, FileText, Folder, Globe, Info, LayoutDashboard,
    List, Play, Search, Settings, SlidersHorizontal };
  window.__PLUGIN_FRAME_BINDINGS__ = { React, Mantine, MantineHooks, MantineCharts, Icons };
  const prefix = 'const { React, Mantine, MantineHooks, MantineCharts, Icons } = globalThis.__PLUGIN_FRAME_BINDINGS__;\n';
  const urls = [];
  try {
    const imports = {};
    for (const [path, ast] of modules) {
      const { code } = transformSync(ast, {
        jsc: { parser: { syntax: 'ecmascript', jsx: true }, transform: { react: { runtime: 'classic' } }, target: 'es2022' },
        module: { type: 'es6' },
      });
      const url = URL.createObjectURL(new Blob([prefix, code], { type: 'text/javascript' }));
      urls.push(url);
      imports[`plugin:/${path}`] = url;
    }
    const importMap = document.createElement('script');
    importMap.type = 'importmap';
    importMap.textContent = JSON.stringify({ imports });
    document.head.appendChild(importMap);
    const module = await import(/* @vite-ignore */ imports[`plugin:/${entryPath}`]);
    if (typeof module.default !== 'function') throw new Error('The plugin frontend must export a default React component.');
    Component = module.default;
  } finally {
    delete window.__PLUGIN_FRAME_BINDINGS__;
    for (const url of urls) URL.revokeObjectURL(url);
  }
  render();
  const element = document.getElementById('root');
  const observer = new ResizeObserver(() => port.postMessage({
    type: 'height', height: Math.max(element.scrollHeight, element.getBoundingClientRect().height),
  }));
  observer.observe(element);
}

start().catch((error) => port.postMessage({ type: 'error', message: String(error?.message || error) }));
