import { afterEach, describe, expect, it, vi } from 'vitest';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

describe('plugin frame assets', () => {
  it('shares in-flight downloads across page loads', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce({ ok: true, text: async () => 'runtime' })
      .mockResolvedValueOnce({ ok: true, arrayBuffer: async () => new ArrayBuffer(4) });
    vi.stubGlobal('fetch', fetch);
    const { loadPluginFrameAssets } = await import('../pluginFrameAssets');
    const first = loadPluginFrameAssets(1);
    const second = loadPluginFrameAssets(1);
    expect(first).toBe(second);
    const [runtime, wasm] = await first;
    expect(runtime).toBe('runtime');
    expect(wasm.byteLength).toBe(4);
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it('retries failed downloads and rejects unknown contracts', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce({ ok: false })
      .mockResolvedValueOnce({ ok: true, arrayBuffer: async () => new ArrayBuffer(1) })
      .mockResolvedValueOnce({ ok: true, text: async () => 'runtime' })
      .mockResolvedValueOnce({ ok: true, arrayBuffer: async () => new ArrayBuffer(1) });
    vi.stubGlobal('fetch', fetch);
    const { loadPluginFrameAssets } = await import('../pluginFrameAssets');
    await expect(loadPluginFrameAssets(3)).rejects.toThrow('Unsupported plugin frontend contract');
    expect(fetch).not.toHaveBeenCalled();
    await expect(loadPluginFrameAssets(1)).rejects.toThrow('Unable to load plugin runtime');
    await expect(loadPluginFrameAssets(1)).resolves.toBeDefined();
    expect(fetch).toHaveBeenCalledTimes(4);
  });
});
