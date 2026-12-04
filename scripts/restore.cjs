'use strict'

const fs = require('node:fs/promises')
const path = require('node:path')
const { spawn } = require('node:child_process')

function run(cmd, args, env, progress, windowsVerbatimArguments = false) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, args, { env, windowsVerbatimArguments, stdio: ['ignore', 'pipe', 'pipe'] })
    let tail = ''
    for (const stream of [child.stdout, child.stderr]) stream.on('data', data => {
      tail = (tail + data).slice(-1800)
      progress(data.toString())
    })
    child.once('error', reject)
    child.once('close', (code, signal) => code === 0 ? resolve() : reject(new Error(tail || `Restore stopped with ${signal || code}`)))
  })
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
      CONDA_REGISTER_ENVS: 'false', MAMBA_RELOCATE_PREFIX: prefix, PYTHONDONTWRITEBYTECODE: '1' }
    progress('Restoring the managed runtime…\n')
    const stagedPrefix = path.join(stage, 'bin/miniforge')
    if (process.platform === 'win32') {
      progress('Installing the bundled Conda packages…\n')
      // NSIS requires /D to be last and unquoted, including when the path has spaces.
      await run(path.join(artifact, 'runtime.exe'), ['/S', '/InstallationType=JustMe', '/NoRegistry=1', '/KeepPkgCache=1',
        '/D=' + stagedPrefix], env, progress, true)
      env.PATH = [stagedPrefix, path.join(stagedPrefix, 'Library/bin'), env.PATH].join(path.delimiter)
    } else {
      const installer = process.platform === 'darwin' ? 'bootstrap.sh' : 'runtime.sh'
      await run('/bin/bash', [path.join(artifact, installer), '-b', '-p', stagedPrefix], env, progress)
    }
    const python = path.join(stagedPrefix, process.platform === 'win32' ? 'python.exe' : 'bin/python')
    await run(path.toNamespacedPath(python), ['-I', '-B', '-X', 'utf8', path.toNamespacedPath(path.join(artifact, 'home-image.py')),
      'assemble', stage, target, path.toNamespacedPath(artifact)], env, progress)
    const deferred = path.join(work, 'deferred-links.json')
    if (process.platform === 'win32' && await stat(deferred)) {
      const links = JSON.parse(await fs.readFile(deferred, 'utf8'))
      for (const [name, original] of Object.entries(links)) {
        const file = path.join(stage, name)
        await fs.unlink(file)
        await fs.link(path.join(stage, original), file)
      }
    }
    await beforeCommit()
    const bin = path.join(target, 'bin')
    const oldBin = await stat(bin)
    if (oldBin && (!oldBin.isDirectory() || (await fs.readdir(bin)).some(n => n !== '.DS_Store'))) {
      throw new Error('Restore requires an empty tools directory.')
    }
    const moves = []
    // Publish the complete toolchain as the last rename. An interruption before
    // that point still leaves a fresh home eligible to retry.
    for (const name of await fs.readdir(stage)) {
      if (name !== 'bin') await additions(path.join(stage, name), path.join(target, name), name, moves)
    }
    moves.push('bin')
    for (const name of moves) {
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
