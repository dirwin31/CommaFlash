import { createHash } from 'node:crypto';
import { copyFile, mkdir, readFile, writeFile } from 'node:fs/promises';

const output = 'dist/mayday';
await mkdir(output + '/assets/recovery', {recursive:true});
for (const file of ['favicon.svg', 'starpilot.svg', 'wordmark.png', 'sora.ttf', 'eclipse.png', 'recovery/rear-ports.svg', 'recovery/side-ports.svg']) {
  await copyFile('assets/' + file, output + '/assets/' + file);
}
await copyFile('style.css', output + '/style.css');
await copyFile('mayday/_headers', output + '/_headers');

const result = await Bun.build({entrypoints:['mayday/mayday.js'],outdir:output,target:'browser',minify:true});
if (!result.success) throw new AggregateError(result.logs, 'Mayday build failed');

let html = await readFile('mayday/index.html','utf8');
for (const file of ['mayday.js','style.css']) {
  const fingerprint = createHash('sha256').update(await readFile(output + '/' + file)).digest('hex').slice(0,12);
  html = html.replace('./' + file, './' + file + '?v=' + fingerprint);
}
await writeFile(output + '/index.html',html);
