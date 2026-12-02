'use strict'

const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { execFileSync } = require('node:child_process')
const { performance } = require('node:perf_hooks')

const pkg = path.resolve(process.env.PINOKIOD_ROOT || 'node_modules/pinokiod')
const load = file => require(path.join(pkg, file))
const elapsed = start => Math.round((performance.now() - start) / 10) / 100

function run(command, args, options = {}) {
  return execFileSync(command, args, { stdio: 'inherit', ...options })
}

function output(command, args) {
  return run(command, args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'], maxBuffer: 16 * 1024 * 1024 }).trim()
}

function records(explicit) {
  const lines = explicit.trim().split(/\r?\n/).map(line => line.trim())
  assert(lines.includes('@EXPLICIT'), 'Expected a Conda explicit lock')
  const packages = lines.filter(line => line && !line.startsWith('#') && line !== '@EXPLICIT')
  assert(packages.length > 0, 'Empty explicit lock')
  assert(packages.every(line => /^https?:\/\/.+#(?:sha256:)?[a-f0-9]{64}$/i.test(line)), 'Require SHA-256 hashes for all packages')
  // The channel URL, subdir, full build filename, and digest are all significant.
  return packages.map(line => line.replace('#sha256:', '#')).sort()
}

function currentLock(prefix) {
  return records(output(path.join(prefix, 'bin/conda'), ['list', '--prefix', prefix, '--no-pip', '--explicit', '--sha256']))
}

async function startServer() {
  const Server = load('server')
  const server = new Server({ store: { store: {} }, agent: 'web', portal: '', newsfeed: '' })
  server.port = 43217
  await server.start({ debug: true })
  await server.kernel.sysReady
  return server.kernel
}

async function restoreAndCheck() {
  const selectedHome = process.env.PINOKIO_HOME
  const prefix = path.join(selectedHome, 'bin/miniforge')
  const artifact = path.join(process.env.PILOT_DIR, 'artifact')
  const lock = records(fs.readFileSync(path.join(artifact, 'explicit.txt'), 'utf8'))
  const { PIP_WHEEL } = load('kernel/bin/conda-pins')
  assert(!fs.existsSync(prefix), 'Expected a fresh home')
  const identity = fs.readFileSync(path.join(selectedHome, '.pinokio-place'))
  const start = performance.now()
  const { restore } = require(path.join(artifact, 'restore.cjs'))
  // Verify the complete staged filesystem before any normal kernel startup can
  // rewrite condarc, regenerate a launcher or mask missing files.
  await restore({ home: selectedHome, engine: pkg, progress: msg => process.stdout.write(msg), verify: async () => {} })
  const restoreSeconds = elapsed(start)
  const python = path.join(prefix, 'bin/python')
  assert.equal(fs.realpathSync(path.join(selectedHome, 'bin/miniconda')), prefix)
  const config = fs.readFileSync(path.join(selectedHome, 'condarc'), 'utf8')
  for (const dir of ['envs', 'pkgs']) assert(config.includes(path.join(prefix, dir)), 'Wrong path in condarc')
  assert.deepEqual(currentLock(prefix), lock, 'Restored Conda artifacts differ from release input')
  const Bin = load('kernel/bin')
  const Conda = load('kernel/bin/conda')
  let repair = false
  const unexpected = () => { repair = true; throw new Error('Installer invoked while validating a restored home') }
  Bin.prototype.install = Bin.prototype.tryInstall = Bin.prototype.download = unexpected
  Conda.prototype.install = Conda.prototype.preparePipSeed = unexpected
  const kernel = await startServer()
  assert.deepEqual(fs.readFileSync(path.join(selectedHome, '.pinokio-place')), identity)
  assert.equal(kernel.homedir, selectedHome)
  await kernel.bin.refreshInstalled()
  const check = await kernel.bin.check({ bin: kernel.bin.preset('dev') })
  assert(!check.error && !check.requirements_pending && !check.install_required, JSON.stringify(check))
  for (const r of check.requirements) if (r.relevant) assert(r.installed, r.name)
  assert(!repair)
  assert.equal(fs.readFileSync(path.join(prefix, 'conda-meta/pinned'), 'utf8'), kernel.bin.mod.conda.pinnedPackages())
  output(path.join(selectedHome, 'bin/homebrew/opt/gettext/bin/gettext'), ['--version'])
  output(path.join(selectedHome, 'bin/py/env/bin/python'), ['-I', '-c', 'import fastapi,uvicorn,importlib_metadata'])
  output(path.join(selectedHome, 'bin/npm/bin/pterm'), ['--help'])
  output(path.join(selectedHome, 'bin/npm/bin/bluefairy'), ['--version'])
  // The executable and certificate checks detect a runner's Conda on PATH and
  // stale absolute prefixes even when the archived package records look right.
  assert.equal(output(python, ['-I', '-c', 'import os,sys,ssl,sqlite3; assert ssl.create_default_context().get_ca_certs(); print(os.path.realpath(sys.prefix))']), prefix)
  assert.equal(output(path.join(prefix, 'bin/openssl'), ['version', '-d']), 'OPENSSLDIR: "' + prefix + '/ssl"')
  for (const [tool, arg] of [['git', '--version'], ['git-lfs', 'version'], ['gh', '--version'], ['node', '--version'], ['pnpm', '--version'], ['uv', '--version'], ['hf', '--help'], ['ffmpeg', '-version'], ['tmux', '-V'], ['7z', 'i']]) {
    output(path.join(prefix, 'bin', tool), [arg])
  }
  const venv = path.join(path.dirname(selectedHome), 'test-venv')
  run(python, ['-I', '-m', 'venv', venv])
  const venvInfo = JSON.parse(output(path.join(venv, 'bin/python'), ['-I', '-c',
    'import json, os, sys, pip; print(json.dumps([os.path.realpath(sys.base_prefix), os.path.realpath(sys.prefix), pip.__version__]))']))
  assert.deepEqual(venvInfo, [prefix, venv, PIP_WHEEL.version], 'Wrong venv base, prefix, or pip seed')
  const result = {
    home: selectedHome, condaPackages: lock.length, restoreSeconds,
    presetRequirements: check.requirements.filter(r => r.relevant).map(r => r.name)
  }
  fs.writeFileSync(process.env.PILOT_RESULT, JSON.stringify(result, null, 2))
  console.log('Restored and verified', JSON.stringify(result))
  process.exit(0)
}

function verify() {
  const pilot = fs.realpathSync(process.env.PILOT_DIR)
  const artifact = path.join(pilot, 'artifact')
  const files = fs.readFileSync(path.join(artifact, 'SHA256SUMS'), 'utf8').trim().split(/\r?\n/)
    .map(line => /^([0-9a-f]{64}) +([^/]+)$/.exec(line)?.[2])
  assert.deepEqual(files.sort(), ['bootstrap.sh', 'explicit.txt', 'scratch-seconds.txt', 'home.json.gz', 'home.tar.gz', 'home-image.py', 'restore.cjs'].sort(), 'Unexpected checksum manifest')
  run('/usr/bin/shasum', ['-a', '256', '-c', 'SHA256SUMS'], { cwd: artifact })
  const scratchSeconds = Number(fs.readFileSync(path.join(artifact, 'scratch-seconds.txt'), 'utf8').trim())
  assert(Number.isFinite(scratchSeconds) && scratchSeconds > 0, 'Invalid scratch setup duration')
  const scratch = fs.mkdtempSync(path.join(pilot, 'verify-'))
  const version = load('package.json').version
  const results = []
  for (const [index, target] of ['short', 'longer/nested/custom-location'].entries()) {
    const trial = path.join(scratch, String(index + 1))
    const profile = path.join(trial, 'profile')
    const temp = path.join(profile, 'tmp')
    const selectedHome = path.join(trial, target)
    const prefix = path.join(selectedHome, 'bin/miniforge')
    const report = path.join(trial, 'report.json')
    fs.mkdirSync(temp, { recursive: true })
    const preserved = Object.fromEntries(['PATH', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'SHELL', 'TERM', 'CI', 'DEVELOPER_DIR', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY']
      .filter(key => process.env[key]).map(key => [key, process.env[key]]))
    // HOME belongs only to this child process and its tools. The invoking
    // account's profile, package caches, and stored Pinokio home stay separate.
    const env = {
      ...preserved, HOME: profile, TMPDIR: temp, HOMEBREW_TEMP: temp, XDG_CACHE_HOME: path.join(profile, '.cache'),
      XDG_CONFIG_HOME: path.join(profile, '.config'), XDG_DATA_HOME: path.join(profile, '.local/share'),
      PINOKIOD_ROOT: pkg, PILOT_DIR: pilot, PILOT_RESULT: report,
      PINOKIO_HOME: selectedHome, PINOKIO_SETUP_MODE: 'dev', PINOKIO_FS_LINK: '0', PINOKIO_CUDA: '0',
      CONDARC: path.join(selectedHome, 'condarc'), CONDA_REGISTER_ENVS: 'false', CONDA_OFFLINE: 'true',
      PIP_DISABLE_PIP_VERSION_CHECK: '1', PIP_CONFIG_FILE: '/dev/null'
    }
    // Native subprocesses launched by shebang (e.g. pnpm) use this home's Node.
    const offline = { ...env, PATH: path.join(prefix, 'bin') + path.delimiter + env.PATH, PIP_NO_INDEX: '1', HF_HUB_OFFLINE: '1' }
    // Launching with a newly selected folder creates a version record and local
    // scaffold. Exercise the same disk state as the Home screen, then restart.
    for (const step of ['prime', 'restore']) {
      run('/usr/bin/sandbox-exec', ['-p', '(version 1)(allow default)(deny network-outbound)',
        process.execPath, __filename, step], { cwd: trial, env: offline })
    }
    const result = JSON.parse(fs.readFileSync(report, 'utf8'))
    results.push(result)
    // Make the first prefix inaccessible when verifying the second and avoid
    // retaining two complete toolchains on the hosted runner. Keep failed trials.
    fs.rmSync(trial, { recursive: true })
  }
  const backup = { pinokiodVersion: version, platform: process.platform, architecture: process.arch, scratchSetupSeconds: scratchSeconds, results }
  fs.writeFileSync(path.join(pilot, 'verify-report.json'), JSON.stringify(backup, null, 2) + '\n')
  console.log('Bootstrap verification report:', JSON.stringify(backup, null, 2))
}

async function main() {
  assert(process.platform === 'darwin' && ['arm64', 'x64'].includes(process.arch), 'Intel or Apple Silicon macOS required')
  if (process.env.MACOS_ARCH) assert.equal(process.arch, process.env.MACOS_ARCH, 'Unexpected macOS runner architecture')
  assert(process.env.PILOT_DIR, 'Set PILOT_DIR to the pilot directory containing artifact/')
  if (process.argv.length > 2) {
    const trial = fs.realpathSync(process.cwd())
    const scratch = path.dirname(trial)
    assert.equal(path.dirname(scratch), fs.realpathSync(process.env.PILOT_DIR))
    assert(/^verify-[a-zA-Z0-9]+$/.test(path.basename(scratch)), 'Private verifier directory required')
    const target = { 1: 'short', 2: 'longer/nested/custom-location' }[path.basename(trial)]
    assert(target && process.env.PINOKIO_HOME === path.join(trial, target), 'Unexpected test home')
    assert.equal(os.homedir(), path.join(trial, 'profile'), 'Isolated test profile required')
  }
  if (process.argv[2] === 'prime') {
    const kernel = await startServer()
    assert.equal(kernel.homedir, process.env.PINOKIO_HOME)
    const marker = path.join(kernel.homedir, '.pinokio-place')
    if (!fs.existsSync(marker)) fs.writeFileSync(marker, 'test-place-' + path.basename(process.cwd()))
    process.exit(0)
  }
  if (process.argv[2] === 'restore') return restoreAndCheck()
  assert.equal(process.argv.length, 2, 'Unexpected verifier arguments')
  verify()
}

main().catch(error => { console.error(error); process.exitCode = 1 })
