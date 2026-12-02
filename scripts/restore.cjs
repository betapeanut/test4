'use strict'

const fs = require('node:fs/promises')
const path = require('node:path')
const { spawn } = require('node:child_process')

function run(cmd, args, env, progress) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, args, { env, stdio: ['ignore', 'pipe', 'pipe'] })
    let tail = ''
    for (const stream of [child.stdout, child.stderr]) stream.on('data', data => {
      tail = (tail + data).slice(-1800)
      progress(data.toString())
    })
    child.once('error', reject)
    child.once('close', code => code === 0 ? resolve() : reject(new Error(tail || `Restore exited with ${code}`)))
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
  if (relative === 'prototype/system' && (await stat(path.join(dest, '.git')))?.isDirectory()) return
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

async function restore({ home, engine, verify, progress = () => {} }) {
  const target = await fs.realpath(home)
  const artifact = __dirname
  const work = await fs.mkdtemp(path.join(target, '.pinokio-restore-'))
  const stage = path.join(work, 'home')
  const installed = []
  let clean = true
  try {
    await fs.mkdir(path.join(stage, 'bin'), { recursive: true })
    const prefix = path.join(target, 'bin/miniforge')
    const env = { ...process.env, PINOKIOD_ROOT: engine, CONDA_OFFLINE: 'true',
      CONDA_REGISTER_ENVS: 'false', MAMBA_RELOCATE_PREFIX: prefix, PYTHONDONTWRITEBYTECODE: '1' }
    progress('Restoring the managed runtime…\n')
    await run('/bin/bash', [path.join(artifact, 'bootstrap.sh'), '-b', '-p', path.join(stage, 'bin/miniforge')], env, progress)
    await run(path.join(stage, 'bin/miniforge/bin/python'), ['-I', '-B', path.join(artifact, 'home-image.py'),
      'assemble', stage, target, artifact, work], env, progress)
    const moves = []
    await additions(stage, target, '', moves)
    for (const name of moves) {
      const src = path.join(stage, name)
      const dest = path.join(target, name)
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
    throw err
  } finally {
    if (clean) await fs.rm(work, { recursive: true, force: true })
  }
}
module.exports = { restore }
