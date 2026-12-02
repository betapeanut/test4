const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { createHash } = require('node:crypto')
const { execFile } = require('node:child_process')
const { promisify } = require('node:util')
const { Transform } = require('node:stream')
const { pipeline } = require('node:stream/promises')
const axios = require('axios')
const { ProxyAgent } = require('proxy-agent')
const xcodeTools = require('./bin/xcode-tools')
const Grid = require('./grid')
const releases = require('../system/prebuilt-homes.json')
const engine = require('../package.json').version
const repository = 'betapeanut/test4'
const files = {
  'darwin-arm64': 'macos-arm64-home-v2.zip',
  'linux-x64': 'linux-x64-home-v1.zip',
  'linux-arm64': 'linux-arm64-home-v1.zip',
  'win32-x64': 'windows-x64-home-v1.zip',
}
const target = process.platform + '-' + process.arch
let discovery
let hostGlibc

const run = promisify(execFile)

async function emptyDirectory(dir) {
  try {
    if (!(await fs.promises.lstat(dir)).isDirectory()) return false
    return (await fs.promises.readdir(dir)).every(name => name === '.DS_Store')
  } catch (error) {
    if (error.code === 'ENOENT') return true
    if (['EACCES', 'EPERM', 'ENOTDIR'].includes(error.code)) return false
    throw error
  }
}

async function fresh(home) {
  if (!home) return false
  // Kernel startup creates settings, logs and empty directories even in a new place.
  const [tools, apps] = await Promise.all(['bin', 'api'].map(name => emptyDirectory(path.join(home, name))))
  return tools && apps
}

function supported(platform = process.platform, arch = process.arch, release = os.release(), glibc) {
  if (platform === 'win32') return arch === 'x64'
  if (platform === 'linux' && files[platform + '-' + arch]) {
    if (glibc === undefined && process.platform === 'linux') hostGlibc ??= process.report.getReport().header.glibcVersionRuntime || ''
    const version = glibc ?? hostGlibc ?? ''
    const [major, minor] = String(version).split('.').map(Number)
    return major > 2 || (major === 2 && minor >= 28)
  }
  return platform === 'darwin' && arch === 'arm64' && Number.parseInt(release, 10) >= 24
}

function wrapperTag() {
  try {
    const cli = fs.realpathSync(process.argv[1])
    if (path.basename(cli) !== 'cli.js') return null
    const pkg = JSON.parse(fs.readFileSync(path.join(path.dirname(cli), 'package.json'), 'utf8'))
    if (pkg.name === 'pinokionet' && pkg.dependencies?.pinokiod === engine && /^\d+\.\d+\.\d+$/.test(pkg.version)) {
      return 'v' + pkg.version
    }
  } catch { /* A standalone server or Electron can also select a home. */ }
  return null
}

async function discover(tag) {
  const file = files[target]
  const base = 'https://api.github.com/repos/' + repository + '/releases'
  const agent = new ProxyAgent()
  const options = { proxy: false, httpsAgent: agent, signal: AbortSignal.timeout(5000),
    headers: { Accept: 'application/vnd.github+json', 'User-Agent': 'pinokiod/' + engine } }
  try {
    for (let page = 1; ; page++) {
      const response = await axios.get(tag ? base + '/tags/' + tag : base + '?per_page=100&page=' + page, options)
      const items = tag ? [response.data] : response.data
      for (const release of items) {
        if (release.draft || release.prerelease || !/^v\d+\.\d+\.\d+$/.test(release.tag_name)) continue
        const asset = release.assets.find(a => a.name === file && a.label === 'pinokiod@' + engine && a.state === 'uploaded')
        if (asset && Number.isSafeInteger(asset.size) && asset.size > 0 && /^sha256:[a-f0-9]{64}$/.test(asset.digest)) {
          return { tag: release.tag_name, file, bytes: asset.size, sha256: asset.digest.slice(7) }
        }
      }
      if (tag || items.length < 100) return null
    }
  } catch {
    return null
  } finally {
    agent.destroy()
  }
}

async function availableAsset() {
  if (!supported()) return null
  const tag = wrapperTag()
  const pin = releases[engine]?.[target]
  if (pin && (!tag || tag === pin.tag)) return pin
  // The workflow labels its verified asset with the engine from the published
  // wrapper. This also lets an already-published engine discover a future bundle.
  if (!discovery || discovery.expires <= Date.now()) {
    discovery = { expires: Date.now() + 60000, result: discover(tag) }
  }
  return discovery.result
}

async function choices(home) {
  if (!await fresh(home)) return null
  if (process.platform === 'linux' && !await linuxPrefixFits(home)) return { home, prebuilt: false }
  return { home, prebuilt: Boolean(await availableAsset()) && new Grid().canHold(home).ok }
}

async function linuxPrefixFits(home) {
  // The locked Linux packages use 255-byte binary prefix placeholders.
  const selected = await fs.promises.realpath(home).catch(error => {
    if (error.code === 'ENOENT') return path.resolve(home)
    throw error
  })
  return Buffer.byteLength(path.join(selected, 'bin/miniforge')) <= 255
}

async function download(asset, dest, ondata) {
  const url = 'https://github.com/' + repository + '/releases/download/' + asset.tag + '/' + asset.file
  ondata({ raw: 'Downloading ' + url + '\r\n' })
  const agent = new ProxyAgent()
  const get = (headers = {}, signal) => axios.get(url, {
    responseType: 'stream', proxy: false, httpsAgent: agent, httpAgent: agent,
    timeout: 90000, headers: { 'Accept-Encoding': 'identity', ...headers }, signal
  })
  let received = 0
  let update = 0

  async function write(response, start, bytes) {
    let written = 0
    const meter = new Transform({
      transform(chunk, encoding, callback) {
        written += chunk.length
        if (written > bytes) return callback(new Error('The download exceeded its expected size.'))
        received += chunk.length
        if (Date.now() - update >= 500) {
          const detail = Math.floor(received / 1048576) + ' of ' + Math.ceil(asset.bytes / 1048576) + ' MiB'
          ondata({ raw: '\r' + detail })
          ondata({ html: '<b>Downloading the prebuilt home…</b><br>' + detail }, 'notify2')
          update = Date.now()
        }
        callback(null, chunk)
      }
    })
    await pipeline(response.data, meter, fs.createWriteStream(dest, { flags: 'r+', start }))
    if (written !== bytes) throw new Error('The download ended before the complete file arrived.')
  }

  async function parallel() {
    const controller = new AbortController()
    const width = Math.ceil(asset.bytes / 4)
    const jobs = []
    try {
      const fetchPart = (start, end) => get({ Range: 'bytes=' + start + '-' + end }, controller.signal)
      const first = await fetchPart(0, width - 1)
      // Some servers ignore Range and send the whole file in their first response.
      if (first.status === 200) return await write(first, 0, asset.bytes)
      const part = async (start, end) => {
        const response = start === 0 ? first : await fetchPart(start, end)
        const expected = 'bytes ' + start + '-' + end + '/' + asset.bytes
        if (response.status !== 206 || response.headers?.['content-range'] !== expected) {
          response.data.destroy()
          throw new Error('The server returned an unexpected byte range.')
        }
        await write(response, start, end - start + 1)
      }
      for (let start = 0; start < asset.bytes; start += width) {
        jobs.push(part(start, Math.min(start + width, asset.bytes) - 1))
      }
      await Promise.all(jobs)
    } catch (error) {
      controller.abort()
      await Promise.allSettled(jobs)
      throw error
    }
  }

  try {
    await fs.promises.writeFile(dest, '', { flag: 'wx', mode: 0o600 })
    if (asset.bytes >= 64 * 1024 * 1024) {
      try { await parallel() }
      catch {
        received = 0
        await fs.promises.truncate(dest)
        ondata({ raw: '\r\nRetrying the download over a single connection…\r\n' })
        await write(await get(), 0, asset.bytes)
      }
    } else {
      await write(await get(), 0, asset.bytes)
    }
    const hash = createHash('sha256')
    for await (const chunk of fs.createReadStream(dest)) hash.update(chunk)
    if (received !== asset.bytes || hash.digest('hex') !== asset.sha256) {
      throw new Error('The prebuilt home download failed its size or SHA-256 check.')
    }
  } finally {
    agent.destroy()
  }
}

async function restore(bin, home, ondata) {
  const checkSelection = () => {
    if (bin.kernel.homedir !== home || bin.kernel.bin !== bin) throw new Error('The selected Pinokio home changed during setup.')
  }
  checkSelection()
  if (process.platform === 'linux' && !await linuxPrefixFits(home)) {
    throw new Error('Choose a shorter home path. The Linux runtime supports 255 bytes including /bin/miniforge.')
  }
  const asset = await availableAsset()
  if (!asset || !await fresh(home)) throw new Error('A prebuilt home is unavailable for this folder.')
  if (process.platform === 'win32') bin.compatible()
  const disk = new Grid().canHold(home)
  if (!disk.ok) throw new Error('The selected folder must support writes and links to restore this home (' + disk.error + ').')
  if (process.platform === 'darwin') {
    const clt = await xcodeTools.detectCommandLineTools()
    if (!clt.valid) throw new Error('This home requires Apple Command Line Tools. Choose Install from scratch for guided setup.')
  }
  const work = await fs.promises.mkdtemp(path.join(home, '.pinokio-download-'))
  const report = raw => ondata({ raw })
  let checkingInstalledFiles = false
  try {
    const zip = path.join(work, 'download.zip')
    await download(asset, zip, ondata)
    const contents = path.join(work, 'bundle')
    await fs.promises.mkdir(contents)
    if (process.platform === 'darwin') await run('/usr/bin/unzip', ['-q', zip, '-d', contents])
    else await require('compressing').zip.uncompress(zip, contents)
    await fs.promises.unlink(zip)
    checkSelection()
    if (!await fresh(home)) throw new Error('This folder changed while downloading the prebuilt home.')
    ondata({ html: 'Restoring the prebuilt home…' }, 'notify2')
    await require(path.join(contents, 'restore.cjs')).restore({
      home, engine: path.resolve(__dirname, '..'), progress: report, beforeCommit: checkSelection,
      verify: async () => {
        checkSelection()
        checkingInstalledFiles = true
        await bin.refreshInstalled()
        const status = await bin.check({ bin: bin.preset('dev') })
        checkSelection()
        if (status.error || status.requirements_pending || status.install_required) {
          const missing = status.requirements.filter(r => r.relevant && !r.installed).map(r => r.name)
          throw new Error('The restored home failed the dev check. ' + (status.error || missing.join(', ')))
        }
        await bin.kernel.proto.init()
        bin.kernel.shell?.reset()
        checkSelection()
      }
    })
  } catch (error) {
    // The restore rolled its files back. A retry must see the current disk state.
    if (checkingInstalledFiles && bin.kernel.bin === bin && bin.kernel.homedir === home) {
      await bin.refreshInstalled()
    }
    throw error
  } finally {
    await fs.promises.rm(work, { recursive: true, force: true })
  }
}

// Other installs retain their existing behavior. A prebuilt restore requires
// exclusive access even if a second tab starts a normal dependency installation.
async function install(bin, req, ondata = () => {}, normal) {
  const home = bin.kernel.homedir
  let params = req.params
  if (typeof params === 'string' && params.trimStart().startsWith('{')) {
    try { params = JSON.parse(params) } catch { /* Standard install validates its own input. */ }
  }
  const prebuilt = params?.setup === 'prebuilt'
  if (params?.home && params.setup && params.home !== home) throw new Error('The selected Pinokio home changed. Open Home again.')
  if (!prebuilt && (!home || !supported())) return normal()
  if (!home || !supported()) throw new Error('A compatible prebuilt home is unavailable.')
  const mac = process.platform === 'darwin'
  const lock = mac ? path.join(home, '.pinokio-setup.lock') : path.join(home, 'cache', '.pinokio-setup.sqlite3')
  const empty = await fresh(home)
  if (!prebuilt && !empty && !fs.existsSync(lock)) return normal()
  const release = await acquire(lock, mac)
  if (!prebuilt && !empty) {
    await release()
    return normal()
  }
  try {
    if (!prebuilt) return await normal()
    await bin.kernel.sysReady
    return await restore(bin, home, ondata)
  } finally {
    await release()
  }
}

async function acquire(lock, mac) {
  if (mac) {
    try { await run('/usr/bin/shlock', ['-p', String(process.pid), '-f', lock]) }
    catch (error) {
      if (error.code === 1 && fs.existsSync(lock)) throw new Error('Setup is already running in this home.')
      throw error
    }
    return () => fs.promises.unlink(lock)
  }
  // SQLite releases the filesystem lock if the server exits, even mid-restore.
  // Keeping the cache file ensures every process locks the same inode.
  await fs.promises.mkdir(path.dirname(lock), { recursive: true })
  const Database = require('better-sqlite3')
  const db = new Database(lock, { timeout: 0 })
  try {
    db.exec('BEGIN EXCLUSIVE')
    return () => db.close()
  } catch (error) {
    db.close()
    if (error.code === 'SQLITE_BUSY') throw new Error('Setup is already running in this home.')
    throw error
  }
}

module.exports = { choices, supported, install }
