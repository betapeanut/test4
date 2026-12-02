const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { Readable } = require('node:stream')
const setup = require('../kernel/home-setup')

test('setup is offered for an initialized empty place and scoped to its selected home', async t => {
  const home = await fs.mkdtemp(path.join(os.tmpdir(), 'pinokio-home-setup-'))
  t.after(() => fs.rm(home, { recursive: true, force: true }))
  for (const dir of ['bin', 'api', 'cache', 'history']) await fs.mkdir(path.join(home, dir))
  for (const file of ['.pinokio-place', '.pinokio-version', 'ENVIRONMENT', 'key.json', 'api/.DS_Store']) {
    await fs.writeFile(path.join(home, file), '')
  }
  assert.equal((await setup.choices(home)).home, home)
  const bin = { kernel: { homedir: home } }
  let calls = 0
  const normal = () => ++calls
  await assert.rejects(setup.install(bin, { params: JSON.stringify({ setup: 'prebuilt', home: home + '-other' }) }, null, normal), /selected Pinokio home changed/)
  assert.equal(calls, 0)
  await fs.mkdir(path.join(home, 'api', 'existing-app'))
  assert.equal(await setup.choices(home), null)
  await fs.rmdir(path.join(home, 'api', 'existing-app'))
  await fs.mkdir(path.join(home, 'bin', 'miniconda'))
  assert.equal(await setup.choices(home), null)
  assert.equal(await setup.install(bin, { params: 'dev' }, null, normal), 1)
  assert.equal(setup.supported('linux', 'x64', '', '2.35'), true)
  assert.equal(setup.supported('linux', 'arm64', '', '2.39'), true)
  assert.equal(setup.supported('linux', 'x64', '', '2.27'), false)
  assert.equal(setup.supported('linux', 'x64', '', ''), false)
  assert.equal(setup.supported('linux', 'ia32', '', '2.39'), false)
  assert.equal(setup.supported('win32', 'x64'), true)
  assert.equal(setup.supported('win32', 'arm64'), false)
})

test('each selected folder has its own setup state and preserves existing linked tools', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'pinokio-folders-'))
  t.after(() => fs.rm(root, { recursive: true, force: true }))
  const first = path.join(root, 'first')
  const second = path.join(root, 'other', 'nested')
  await fs.mkdir(path.join(first, 'bin', 'miniforge'), { recursive: true })
  await fs.mkdir(second, { recursive: true })
  assert.equal(await setup.choices(first), null)
  assert.equal((await setup.choices(second)).home, second)
  await fs.symlink(path.join(first, 'bin'), path.join(second, 'bin'), os.platform() === 'win32' ? 'junction' : 'dir')
  assert.equal(await setup.choices(second), null)
})

test('a second setup cannot race a download, and checksum failure leaves scratch setup available', {
  skip: !setup.supported()
}, async t => {
  const home = await fs.mkdtemp(path.join(os.tmpdir(), 'pinokio-restore-failure-'))
  t.after(() => fs.rm(home, { recursive: true, force: true }))
  const assets = require('../system/prebuilt-homes.json')
  const version = require('../package.json').version
  const previous = assets[version]
  t.after(() => { if (previous) assets[version] = previous; else delete assets[version] })
  assets[version] = { [process.platform + '-' + process.arch]: {
    tag: 'test', file: 'home.zip', bytes: 5, sha256: '0'.repeat(64), minimumKernel: 0
  } }
  t.mock.method(require('../kernel/bin/xcode-tools'), 'detectCommandLineTools', async () => ({ valid: true }))
  let started, release
  const downloading = new Promise(resolve => { started = resolve })
  const ready = new Promise(resolve => { release = resolve })
  t.mock.method(require('axios'), 'get', async () => {
    started()
    await ready
    return { data: Readable.from([Buffer.from('wrong')]) }
  })
  await fs.writeFile(path.join(home, '.pinokio-place'), 'original identity')
  const bin = { compatible() {}, kernel: { homedir: home, sysReady: Promise.resolve() } }
  bin.kernel.bin = bin
  const restore = setup.install(bin, { params: { setup: 'prebuilt', home } }, () => {}, assert.fail)
  await downloading
  try {
    await assert.rejects(setup.install(bin, { params: 'dev' }, () => {}, assert.fail), /already running/)
  } finally { release() }
  await assert.rejects(restore, /SHA-256/)
  const contents = (await fs.readdir(home)).filter(entry => !(process.platform !== 'darwin' && entry === 'cache'))
  assert.deepEqual(contents, ['.pinokio-place'])
  assert.equal(await fs.readFile(path.join(home, '.pinokio-place'), 'utf8'), 'original identity')
  assert.equal(await setup.install(bin, { params: 'dev' }, () => {}, () => 'scratch'), 'scratch')
})

test('new releases must contain a verified asset for the running engine', { skip: !setup.supported() }, async t => {
  const home = await fs.mkdtemp(path.join(os.tmpdir(), 'pinokio-release-'))
  t.after(() => fs.rm(home, { recursive: true, force: true }))
  const pins = require('../system/prebuilt-homes.json')
  const version = require('../package.json').version
  const previous = pins[version]
  delete pins[version]
  t.after(() => { if (previous) pins[version] = previous })
  const name = process.platform === 'darwin' ? 'macos-arm64-home-v2.zip'
    : process.platform === 'win32' ? 'windows-x64-home-v1.zip' : 'linux-' + process.arch + '-home-v1.zip'
  const asset = { name, state: 'uploaded', size: 123, digest: 'sha256:' + 'a'.repeat(64) }
  const releases = [{ tag_name: 'v0.2.0', assets: [{ ...asset, label: 'pinokiod@1.0.0' }] }]
  t.mock.method(require('axios'), 'get', async url => {
    assert.match(url, /^https:\/\/api\.github\.com\/repos\/betapeanut\/test4\/releases\?/)
    return { data: releases }
  })
  // Each new process starts with an empty discovery cache.
  const modulePath = require.resolve('../kernel/home-setup')
  const cached = require.cache[modulePath]
  t.after(() => { require.cache[modulePath] = cached })
  const offer = async () => {
    delete require.cache[modulePath]
    return (await require(modulePath).choices(home)).prebuilt
  }
  assert.equal(await offer(), false)
  releases.push({ tag_name: 'v0.1.0', assets: [{ ...asset, label: 'pinokiod@' + version }] })
  assert.equal(await offer(), true)
  delete releases[1].assets[0].digest
  assert.equal(await offer(), false)
})

test('an invalid range retries over one connection and an incomplete download leaves the folder usable', { skip: !setup.supported() }, async t => {
  const home = await fs.mkdtemp(path.join(os.tmpdir(), 'pinokio-range-'))
  t.after(() => fs.rm(home, { recursive: true, force: true }))
  const assets = require('../system/prebuilt-homes.json')
  const version = require('../package.json').version
  const previous = assets[version]
  t.after(() => { if (previous) assets[version] = previous; else delete assets[version] })
  assets[version] = { [process.platform + '-' + process.arch]: {
    tag: 'test', file: 'home.zip', bytes: 64 * 1024 * 1024, sha256: '0'.repeat(64)
  } }
  t.mock.method(require('../kernel/bin/xcode-tools'), 'detectCommandLineTools', async () => ({ valid: true }))
  const ranges = []
  t.mock.method(require('axios'), 'get', async (_, opts) => {
    const range = opts.headers.Range
    ranges.push(range)
    return { status: range ? 206 : 200, headers: { 'content-range': 'bytes 0-0/1' }, data: Readable.from([Buffer.from('x')]) }
  })
  const bin = { compatible() {}, kernel: { homedir: home, sysReady: Promise.resolve() } }
  bin.kernel.bin = bin
  await assert.rejects(setup.install(bin, { params: { setup: 'prebuilt', home } }, () => {}, assert.fail), /complete file/)
  assert.equal(ranges.filter(Boolean).length, 4)
  assert.equal(ranges.filter(range => !range).length, 1)
  assert.equal((await fs.readdir(home)).some(name => name.startsWith('.pinokio-download-') || name === 'bin'), false)
})
