// pnpm-lock.yaml to a yarn 1 lock, through lockgraph's convert. Run by
// python/pnpm_to_yarn.py as `node <this file> <dir>`, with LOCKGRAPH_INDEX set
// to the absolute path of lockgraph's dist/index.js (lib/node/lockgraph.nix).
//
// It writes the yarn text to stdout and lockgraph's diagnostics to stderr, one
// JSON object per line. On an error it writes the error to stderr and exits 1.
// The text is cleaned and checked by the caller, not here.
//
// strict is off: at strict, lockgraph refuses one loss it reports for a dev
// edge yarn 1 has no way to keep (IRREDUCIBLE_LOSS on carbon_theme). The
// caller's gate checks what the lock must keep.

import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const dir = process.argv[2]
const index = process.env.LOCKGRAPH_INDEX
if (!dir || !index) {
  console.error('usage: LOCKGRAPH_INDEX=<lockgraph dist/index.js> node lockgraph-convert.mjs <dir>')
  process.exit(2)
}

try {
  const { convert } = await import(pathToFileURL(index).href)
  const lock = readFileSync(join(dir, 'pnpm-lock.yaml'), 'utf8')
  const yarn = await convert(lock, {
    target: 'yarn-classic',
    cwd: dir,
    registry: 'https://registry.npmjs.org/',
    strict: false,
    onDiagnostic: (d) => process.stderr.write(`${JSON.stringify(d)}\n`),
  })
  // convert(string, options) resolves to the lockfile text itself.
  if (typeof yarn !== 'string') {
    throw new Error(`convert returned ${typeof yarn}, not the lockfile text`)
  }
  process.stdout.write(yarn)
} catch (err) {
  console.error(err && err.stack ? err.stack : String(err))
  process.exitCode = 1
}
