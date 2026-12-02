#!/usr/bin/env bash
set -euo pipefail

node - <<'JS'
const os = require('node:os')
const native = { x86_64: 'x64', arm64: 'arm64' }[os.machine()]
if (process.platform !== 'darwin' || native !== process.arch ||
    (process.env.MACOS_ARCH && process.env.MACOS_ARCH !== native)) {
  throw new Error(`Expected native macOS ${process.env.MACOS_ARCH || 'x64 or arm64'}, got ${process.platform}/${os.machine()} with Node ${process.arch}`)
}
JS
pilot="$RUNNER_TEMP/bootstrap-pilot"
mkdir -p "$pilot/npm"
version=${PINOKIONET_VERSION:-$(node -p "require('./package.json').version")}
npm install --prefix "$pilot/npm" --no-audit --no-fund "pinokionet@$version"
node - "$pilot" "$version" >> "$GITHUB_ENV" <<'JS'
const assert = require('node:assert/strict')
const path = require('node:path')
const { createRequire } = require('node:module')
const [pilot, version] = process.argv.slice(2)
const fromRelease = createRequire(path.join(pilot, 'npm/node_modules/pinokionet/package.json'))
const release = fromRelease('./package.json')
assert.equal(release.version, version)
const engine = fromRelease.resolve('pinokiod/package.json')
assert.equal(require(engine).version, release.dependencies.pinokiod)
console.log('PINOKIONET_VERSION=' + version)
console.log('PINOKIOD_ROOT=' + path.dirname(engine))
console.log('PILOT_DIR=' + pilot)
JS
