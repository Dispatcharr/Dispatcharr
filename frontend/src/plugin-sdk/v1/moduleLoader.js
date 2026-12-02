function containsDynamicImport(node) {
  if (!node || typeof node !== 'object') return false;
  if (node.type === 'Import' || node.type === 'ImportExpression') return true;
  return Object.values(node).some(containsDynamicImport);
}

export function resolvePluginModule(from, specifier) {
  if (typeof specifier !== 'string' || !(specifier.startsWith('./') || specifier.startsWith('../')) ||
      /[\\%?#\0]/.test(specifier)) throw new Error('Only relative plugin-local imports are supported');
  const parts = from.split('/').slice(0, -1);
  for (const part of specifier.split('/')) {
    if (!part || part === '.') continue;
    if (part === '..') {
      if (!parts.length) throw new Error('Plugin import escapes the UI directory');
      parts.pop();
    } else parts.push(part);
  }
  const path = parts.join('/');
  if (path.length > 255 || !/\.(jsx|js)$/.test(path)) throw new Error('Plugin imports must reference .jsx or .js files');
  return path;
}

export async function loadPluginModules(entryPath, entrySource, parse, fetchModule) {
  const modules = new Map();
  const queued = new Set([entryPath]);
  const queue = [{ path: entryPath, source: entrySource }];
  while (queue.length) {
    // Keep below the host bridge's in-flight limit, while avoiding a serial
    // network request for every component in a wide dependency graph.
    const batch = queue.splice(0, 8);
    const sources = await Promise.all(batch.map(({ path, source }) => source ?? fetchModule(path)));
    for (let i = 0; i < batch.length; i++) {
      const { path } = batch[i];
      const ast = parse(sources[i]);
      if (containsDynamicImport(ast)) throw new Error('Dynamic imports are not supported');
      modules.set(path, ast);
      for (const statement of ast.body) {
        if (!['ImportDeclaration', 'ExportNamedDeclaration', 'ExportAllDeclaration'].includes(statement.type) || !statement.source) continue;
        const target = resolvePluginModule(path, statement.source.value);
        statement.source.value = `plugin:/${target}`;
        statement.source.raw = JSON.stringify(statement.source.value);
        if (!queued.has(target)) {
          queued.add(target);
          queue.push({ path: target });
        }
      }
    }
  }
  return modules;
}
