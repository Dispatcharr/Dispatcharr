import { build } from 'vite';
import react from '@vitejs/plugin-react-swc';
import { resolve } from 'node:path';

// Vite serves worker entries as module graphs in development, while the
// sandbox can only execute a self-contained script. Build that script on
// demand without granting the frame access to the dev server.
export default function pluginFrameDevRuntime() {
  let bundle;
  return {
    name: 'plugin-frame-dev-runtime',
    apply: 'serve',
    configureServer(server) {
      server.watcher.on('change', (file) => {
        if (file.includes('/plugin-sdk/v1/') || file.endsWith('/mantineTheme.jsx')) bundle = undefined;
      });
      server.middlewares.use('/__dispatcharr_plugin_frame.js', async (_request, response, next) => {
        try {
          bundle ||= build({
            configFile: false,
            root: server.config.root,
            logLevel: 'error',
            plugins: [react()],
            build: {
              write: false,
              assetsInlineLimit: 0,
              rollupOptions: {
                input: resolve(server.config.root, 'src/plugin-sdk/v1/FrameRuntime.jsx'),
                output: { format: 'iife' },
              },
            },
          }).then((result) => {
            const outputs = (Array.isArray(result) ? result : [result]).flatMap((item) => item.output);
            const script = outputs.find((item) => item.type === 'chunk' && item.isEntry);
            if (!script) throw new Error('Plugin frame runtime build produced no entry');
            return script.code;
          }).catch((error) => { bundle = undefined; throw error; });
          const code = await bundle;
          response.setHeader('Content-Type', 'text/javascript; charset=utf-8');
          response.setHeader('Cache-Control', 'no-store');
          response.end(code);
        } catch (error) {
          next(error);
        }
      });
    },
  };
}
