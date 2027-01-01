import { readdir, readFile, access } from 'node:fs/promises';
import { resolve, dirname, basename } from 'node:path';
import { fileURLToPath } from 'node:url';
import assert from 'node:assert/strict';
import { surfaces, tableConsumers } from '../browser/ui-inventory.js';

const root = fileURLToPath(new URL('../src/', import.meta.url));
async function walk(directory) {
  const entries = await readdir(resolve(root, directory), { withFileTypes: true });
  const lists = await Promise.all(entries.filter((entry) => entry.name !== '__tests__').map(async (entry) => {
    const path = `${directory}/${entry.name}`;
    return entry.isDirectory() ? walk(path) : /\.(jsx?|css)$/.test(path) ? [path] : [];
  }));
  return lists.flat();
}
const actual = (await Promise.all(['pages', 'components'].map(walk))).flat().sort();
const expected = Object.values(surfaces).flat().sort();
assert.equal(new Set(expected).size, expected.length, 'Duplicate surface ownership');
assert.deepEqual(actual, expected, 'Reconcile new/removed UI with browser/ui-inventory.js and acceptance ownership');
const callers = [];
for (const path of actual) {
  if (path.includes('/CustomTable/')) continue;
  const source = await readFile(resolve(root, path), 'utf8');
  if (/import\s+[^;]*\bCustomTable\b[^;]*from\s+['"][^'"]*CustomTable/.test(source)) callers.push(path);
}
assert.deepEqual(callers.sort(), [...tableConsumers].sort(), 'Shared table callers changed');
for (const path of tableConsumers) {
  const test = `${dirname(path)}/__tests__/${basename(path, '.jsx')}.test.jsx`;
  await access(resolve(root, test));
}
console.log(`UI ownership reconciled: ${actual.length} surfaces, ${callers.length} table consumers with regression suites.`);
