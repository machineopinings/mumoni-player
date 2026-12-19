// Checks the player's pages still work in older TV browsers (Samsung TVs can be
// years behind phones): every inline script must be 2017-era JavaScript, and
// scripts loaded from the web must name an exact version.
//   npm install --prefix tests acorn@8 && node tests/check_pages.js
const fs = require('fs');
const path = require('path');
const acorn = require(require.resolve('acorn', { paths: [__dirname] }));

const pages = ['index.html', 'login.html'].map(p => path.join(__dirname, '..', 'static', p));
let failed = false;
for (const file of pages) {
  const html = fs.readFileSync(file, 'utf8');
  const name = path.basename(file);
  for (const [i, m] of [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].entries()) {
    try {
      acorn.parse(m[1], { ecmaVersion: 2017, sourceType: 'script' });
    } catch (e) {
      const line = m[1].split('\n')[e.loc.line - 1].trim();
      console.error(`${name} script ${i + 1}: too new for older TV browsers (${e.message}):\n    ${line}`);
      failed = true;
    }
  }
  for (const [, src] of html.matchAll(/<script[^>]+src="(https?:[^"]+)"/g)) {
    if (!/@\d+\.\d+\.\d+/.test(src)) {
      console.error(`${name}: ${src} should name an exact version (name@1.2.3)`);
      failed = true;
    }
  }
  if (!failed) console.log(`${name}: ok`);
}
process.exit(failed ? 1 : 0);
