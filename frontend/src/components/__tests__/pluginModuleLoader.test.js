import { describe, expect, it, vi } from 'vitest';
import { loadPluginModules, resolvePluginModule } from '../../plugin-sdk/v1/moduleLoader';

describe('plugin module loader', () => {
  it('resolves relative modules within the UI directory', () => {
    expect(resolvePluginModule('pages/main.jsx', '../components/card.jsx')).toBe('components/card.jsx');
    expect(resolvePluginModule('main.jsx', './page.js')).toBe('page.js');
  });

  it.each(['react', '/absolute.jsx', '../escape.jsx', './bad%2fpath.jsx', './bad\\path.jsx', './page.css'])(
    'rejects unsupported import %s', (specifier) => {
      expect(() => resolvePluginModule('main.jsx', specifier)).toThrow();
    }
  );

  it('loads and rewrites static imports and handles circular references', async () => {
    const sources = {
      main: { type: 'Module', body: [{ type: 'ImportDeclaration', source: { value: './component.jsx' } }] },
      component: { type: 'Module', body: [{ type: 'ExportAllDeclaration', source: { value: './main.jsx' } }] },
    };
    const fetchModule = vi.fn().mockResolvedValue('component');
    const modules = await loadPluginModules('main.jsx', 'main', (text) => sources[text], fetchModule);
    expect([...modules.keys()]).toEqual(['main.jsx', 'component.jsx']);
    expect(modules.get('main.jsx').body[0].source.value).toBe('plugin:/component.jsx');
    expect(modules.get('component.jsx').body[0].source.value).toBe('plugin:/main.jsx');
    expect(fetchModule).toHaveBeenCalledTimes(1);
  });

  it('rejects dynamic imports before fetching modules', async () => {
    const fetchModule = vi.fn();
    await expect(loadPluginModules('main.jsx', '', () => ({ type: 'Module', body: [
      { type: 'ExpressionStatement', expression: { type: 'Import' } },
    ] }), fetchModule)).rejects.toThrow('Dynamic imports are not supported');
    expect(fetchModule).not.toHaveBeenCalled();
  });

  it('loads sibling modules concurrently within the bridge limit', async () => {
    const entry = { type: 'Module', body: Array.from({ length: 20 }, (_, i) => ({
      type: 'ImportDeclaration', source: { value: `./component-${i}.jsx` },
    })) };
    let active = 0;
    let maxActive = 0;
    const fetchModule = vi.fn(async () => {
      active++;
      maxActive = Math.max(maxActive, active);
      await Promise.resolve();
      active--;
      return 'component';
    });
    const modules = await loadPluginModules('main.jsx', 'main',
      (text) => text === 'main' ? entry : { type: 'Module', body: [] }, fetchModule);
    expect(modules.size).toBe(21);
    expect(maxActive).toBe(8);
  });
});
