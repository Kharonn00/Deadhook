// Semantics-preserving CSS minifier for app/static/deadhook.css -> app/static/deadhook.min.css.
// Strips CSS comments and blank/leading/trailing whitespace without altering spaces inside
// calc(), clamp(), @container, or descendant pseudo-class selectors.
import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const srcPath = resolve('app/static/deadhook.css');
const outPath = resolve('app/static/deadhook.min.css');

const raw = readFileSync(srcPath, 'utf8');
const noComments = raw.replace(/\/\*[\s\S]*?\*\//g, '');
const lines = noComments
  .split(/\r?\n/)
  .map((line) => line.trim())
  .filter((line) => line.length > 0);
const minified = lines.join('\n') + '\n';

writeFileSync(outPath, minified, 'utf8');
console.log(`Minified deadhook.css: ${raw.length}B -> ${minified.length}B`);
