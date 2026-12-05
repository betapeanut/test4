'use strict'

const fs = require('node:fs/promises')
const path = require('node:path')
const { spawn } = require('node:child_process')

function run(cmd, args, env, progress, options = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, args, { env, stdio: ['ignore', 'pipe', 'pipe'], ...options })
    let tail = ''
    for (const stream of [child.stdout, child.stderr]) stream.on('data', data => {
      tail = (tail + data).slice(-1800)
      progress(data.toString())
    })
    child.once('error', reject)
    child.once('close', (code, signal) => code === 0 ? resolve() : reject(new Error(tail || `Restore stopped with ${signal || code}`)))
  })
}

async function installTools({ target, artifact, stage, engine, env, progress }) {
  const windows = process.platform === 'win32'
  const bin = path.join(target, 'bin')
  const prefix = path.join(bin, 'miniforge')
  const python = path.join(prefix, windows ? 'python.exe' : 'bin/python')
  const { PIP_WHEEL } = require(path.join(engine, 'kernel/bin/conda-pins'))
  const { runPipSeedRepair } = require(path.join(engine, 'kernel/bin/conda-meta'))
  const Conda = require(path.join(engine, 'kernel/bin/conda'))
  const wheel = path.join(bin, PIP_WHEEL.filename)
  progress('Installing the bundled Conda packages…\n')
  if (windows) {
    // NSIS requires /D to be last and unquoted, including paths with spaces.
    await run(path.join(artifact, 'runtime.exe'), ['/S', '/InstallationType=JustMe', '/NoRegistry=1',
      '/RegisterPython=0', '/KeepPkgCache=1', '/D=' + prefix], env, progress,
    { windowsHide: true, windowsVerbatimArguments: true })
  } else {
    const installer = process.platform === 'darwin' ? 'bootstrap.sh' : 'runtime.sh'
    await run('/bin/bash', [path.join(artifact, installer), '-b', '-k', '-p', prefix], env, progress)
  }

  progress('Setting up the Pinokio tools…\n')
  const pathDirs = windows ? [prefix, path.join(prefix, 'Library/bin'), path.join(prefix, 'Scripts')] : [path.join(prefix, 'bin')]
  const runtimeEnv = { ...env, PATH: [...pathDirs, env.PATH].join(path.delimiter),
    PIP_REQUIRE_VIRTUALENV: 'false', PIP_NO_INDEX: '1' }
  await runPipSeedRepair(prefix, wheel)
  await run(python, ['-I', '-m', 'pip', '--isolated', 'install', '--no-index', wheel], runtimeEnv, progress)
  if (windows) await fs.copyFile(python, path.join(prefix, 'python3.exe'))
  await fs.mkdir(path.join(prefix, 'envs'), { recursive: true })
  const conda = new Conda()
  conda.kernel = {
    platform: process.platform, homedir: target, path: name => path.join(name === 'condarc' ? stage : target, name),
    bin: { path: name => path.join(bin, name) },
    exists: async name => Boolean(await stat(path.join(target, name))),
  }
  await conda.init()

  const helper = path.join(bin, 'py', 'env')
  await run(python, ['-I', '-m', 'venv', helper], runtimeEnv, progress)
  await run(path.join(helper, windows ? 'Scripts/python.exe' : 'bin/python'), ['-I', '-m', 'pip', '--isolated', 'install', '--no-index',
    '--find-links', path.join(artifact, 'wheels'), '-r', path.join(artifact, 'helper.txt')], runtimeEnv, progress)
  const npm = path.join(bin, 'npm')
  const node = path.join(prefix, windows ? 'node.exe' : 'bin/node')
  const modules = windows ? 'node_modules' : 'lib/node_modules'
  await run(await stat(node) ? node : path.join(prefix, 'Library/bin/node.exe'), [path.join(npm, modules, 'bluefairy/scripts/postinstall.mjs')],
    { ...runtimeEnv, npm_config_global: 'true', npm_config_prefix: npm, BLUEFAIRY_HOME: path.join(bin, 'bluefairy') }, progress)

  if (process.platform === 'darwin') {
    progress('Setting up the bundled Homebrew tools…\n')
    await run(python, ['-I', '-B', path.join(artifact, 'brew-paths.py'), 'restore', target,
      path.join(artifact, 'brew-paths.json')], env, progress)
  }
}

async function stat(file) {
  try { return await fs.lstat(file) }
  catch (err) { if (err.code !== 'ENOENT') throw err }
}

// Seed homes can already contain settings, a Grid identity, logs and templates
// created by kernel.init. Only add missing entries; never follow an existing link.
async function additions(source, dest, relative, moves) {
  const existing = await stat(dest)
  if (!existing) {
    moves.push(relative)
    return
  }
  const incoming = await fs.lstat(source)
  if (relative === path.join('prototype', 'system') && (await stat(path.join(dest, '.git')))?.isDirectory()) return
  if (incoming.isDirectory() && existing.isDirectory()) {
    for (const name of await fs.readdir(source)) {
      await additions(path.join(source, name), path.join(dest, name), path.join(relative, name), moves)
    }
    return
  }
  if (relative.startsWith('bin' + path.sep) || existing.isSymbolicLink() || incoming.isDirectory() !== existing.isDirectory()) {
    throw new Error('Existing home entry conflicts with restore: ' + relative)
  }
}

async function restore({ home, engine, verify, beforeCommit = () => {}, progress = () => {} }) {
  const target = await fs.realpath(home)
  const artifact = __dirname
  const prefix = path.join(target, 'bin/miniforge')
  const windows = process.platform === 'win32'
  if (process.platform === 'linux' && Buffer.byteLength(prefix) > 255) {
    throw new Error('Choose a shorter home path. The Linux runtime supports 255 bytes including /bin/miniforge.')
  }
  const work = await fs.mkdtemp(path.join(target, '.pinokio-restore-'))
  const stage = path.join(work, 'home')
  const installed = []
  let clean = true
  try {
    await fs.mkdir(path.join(stage, 'bin'), { recursive: true })
    const env = { ...process.env, PINOKIOD_ROOT: engine, PINOKIOD_VERSION: require(path.join(engine, 'package.json')).version, CONDA_OFFLINE: 'true',
      CONDA_REGISTER_ENVS: 'false', PYTHONDONTWRITEBYTECODE: '1' }
    delete env.MAMBA_RELOCATE_PREFIX
    const { engine: expected } = JSON.parse(await fs.readFile(path.join(artifact, 'stock.json'), 'utf8'))
    if (expected !== env.PINOKIOD_VERSION) throw new Error('This home was built for a different pinokiod version')
    progress('Restoring the managed runtime…\n')
    const tar = windows ? path.join(process.env.SystemRoot, 'System32', 'tar.exe') : 'tar'
    await run(tar, ['-xzf', path.join(artifact, 'tools.tar.gz'), '-C', stage], env, progress, { windowsHide: true })
    await beforeCommit()
    const bin = path.join(target, 'bin')
    const oldBin = await stat(bin)
    if (oldBin && (!oldBin.isDirectory() || (await fs.readdir(bin)).some(n => n !== '.DS_Store'))) {
      throw new Error('Restore requires an empty tools directory.')
    }
    const moves = []
    const move = async name => {
      const src = path.join(stage, name)
      const dest = path.join(target, name)
      if (name === 'bin' && oldBin) {
        const current = await fs.lstat(dest)
        const contents = await fs.readdir(dest)
        if (current.ino !== oldBin.ino || contents.some(n => n !== '.DS_Store')) throw new Error('The tools directory changed during setup.')
        if (contents.includes('.DS_Store')) await fs.copyFile(path.join(dest, '.DS_Store'), path.join(src, '.DS_Store'))
        await fs.rename(dest, path.join(work, 'original-bin'))
      }
      if (await stat(dest)) throw new Error('Home changed during setup: ' + name)
      const identity = await fs.lstat(src)
      await fs.rename(src, dest)
      installed.push({ name, identity })
    }
    await move('bin')
    await installTools({ target, artifact, stage, engine, env, progress })
    await beforeCommit()
    for (const name of await fs.readdir(stage)) {
      if (name !== 'bin') await additions(path.join(stage, name), path.join(target, name), name, moves)
    }
    for (const name of moves) await move(name)
    await verify()
  } catch (err) {
    for (const { name, identity } of installed.reverse()) {
      const dest = path.join(target, name)
      const current = await stat(dest)
      if (!current || current.ino !== identity.ino || current.dev !== identity.dev) continue
      try { await fs.rename(dest, path.join(stage, name)) }
      catch { clean = false }
    }
    const original = path.join(work, 'original-bin')
    if (await stat(original)) {
      if (await stat(path.join(target, 'bin'))) clean = false
      else await fs.rename(original, path.join(target, 'bin'))
    }
    throw err
  } finally {
    if (clean) await fs.rm(work, { recursive: true, force: true })
  }
}
module.exports = { restore }
