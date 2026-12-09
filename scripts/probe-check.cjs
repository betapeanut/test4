'use strict'
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const {execFileSync} = require('node:child_process')
const home = fs.realpathSync(process.env.PINOKIO_HOME)
const engine = process.env.PINOKIOD_ROOT
const win = process.platform === 'win32'
const prefix = path.join(home, 'bin', 'miniforge')
const helper = path.join(home, 'bin', 'py', 'env')
const pathDirs = win ? [prefix, path.join(prefix,'Library','bin'), path.join(prefix,'Library','mingw64','bin'), path.join(prefix,'Scripts'), path.join(prefix,'condabin')] : [path.join(prefix,'bin')]
const shellEnv = {...process.env, PATH:[...pathDirs,process.env.PATH].join(path.delimiter), NO_COLOR:'1'}
if (win) shellEnv.BLUEFAIRY_HOME = path.join(home, 'bin/bluefairy')
function checkedPath(values) {
  const resolved = values.find(v=>fs.existsSync(v))
  if (!resolved) throw Error('Missing tool: '+values.join(', '))
  return resolved
}
function bin(root, name) {
  return checkedPath((win ? ['', 'Scripts', 'Library/bin', 'Library/mingw64/bin', 'Library/usr/bin', 'bin'] : ['bin']).map(d=>path.join(root,d, name+(win?'.exe':''))))
}
function run(command,args) {
  const options={env:shellEnv,encoding:'utf8',timeout:60000,maxBuffer:8*1024*1024,stdio:['ignore','pipe','pipe']}
  if (win && /\.cmd$/i.test(command)) {
    return execFileSync(process.env.ComSpec||'cmd.exe',['/d','/s','/c',`""${command}" ${args.join(' ')}"`],
      {...options,windowsVerbatimArguments:true}).trim()
  }
  return execFileSync(command,args,options).trim()
}
function canonical(p) { const value=fs.realpathSync(p);return win ? value.toLowerCase():value }
function checkCondaSnapshot(artifact, Conda, scratch) {
  const lockRows = text => text.split(/\r?\n/).filter(line => line.startsWith('https://')).map(line => line.replace('#sha256:', '#')).sort()
  const actual = run(bin(prefix,'conda'), ['list','--prefix',prefix,'--no-pip','--explicit','--sha256'])
  const packages = lockRows(actual)
  const expected = lockRows(fs.readFileSync(path.join(artifact,'explicit.txt'),'utf8'))
  if (!scratch) assert.deepEqual(packages,expected)
  if (win) console.log('CONDA_PACKAGES', JSON.stringify({count:packages.length,exactPackageSet:JSON.stringify(packages)===JSON.stringify(expected)}))
  assert.equal(canonical(path.join(home,'bin/miniconda')),canonical(prefix))
  const yaml = require(require.resolve('yaml', {paths:[engine]}))
  const config = yaml.parse(fs.readFileSync(path.join(home,'condarc'),'utf8'))
  for (const dir of ['envs','pkgs']) assert.deepEqual(config[dir+'_dirs'].map(canonical), [canonical(path.join(prefix,dir))])
  assert.equal(fs.readFileSync(path.join(prefix,'conda-meta/pinned'),'utf8'),new Conda().pinnedPackages())
  if (process.platform === 'darwin') {
    const gettext = path.join(home,'bin/homebrew/opt/gettext/bin/gettext')
    const stock = JSON.parse(fs.readFileSync(path.join(artifact,'stock.json')))
    assert.equal(fs.existsSync(gettext) ? run(gettext,['--version']).split('\n')[0] : null, stock.gettext)
  }
}
async function main() {
  const pkg = type=>require(path.join(engine,type))
  let installerCalled = false
  const no=()=>{installerCalled = true; throw Error('Unexpected package installation during verification')}
  const Bin=pkg('kernel/bin'), Conda=pkg('kernel/bin/conda')
  const scratch = process.argv[2] === 'scratch'
  if (!scratch) {
    Bin.prototype.install=Bin.prototype.download=Bin.prototype.tryInstall=no
    Conda.prototype.install=Conda.prototype.preparePipSeed=no
  }
  const live = scratch || process.argv[2] === 'live'
  const phase = name => { if (live) console.log('NATIVE_STAGE',new Date().toISOString(),name) }
  const Server=pkg('server')
  const server=new Server({store:{store:{}},agent:'web',portal:'',newsfeed:''})
  server.port=43217
  phase('starting server')
  await server.start({debug:true})
  phase('server listening')
  assert.equal(canonical(server.kernel.homedir),canonical(home))
  const identity = path.join(home, '.pinokio-place')
  await server.kernel.sysReady
  phase('kernel ready')
  let elapsed
  let status
  // A ready-made home doesn't carry these: Microsoft's compiler (msvc) stays out of the archive,
  // the C++ runtime is part of Windows, and the nvcc stand-in is only for NVIDIA machines (on
  // Windows built with that compiler). Pinokio's own restore check skips the same three
  // (kernel/home-setup.js). The g++ stand-ins are in the archive and must be there. A fresh setup
  // (scratch) must have every one.
  const later = scratch ? [] : ['msvc', 'vcredist', 'cuda_ondemand']
  const globalCheck = async () => {
    phase('refreshing installed tools')
    const bin = server.kernel.bin
    await bin.refreshInstalled()
    phase('checking dev requirements')
    status = await bin.check({bin:bin.preset('dev')})
    const missing = status.requirements.filter(r=>r.relevant && !r.installed).map(r=>r.name)
    if (missing.length && !scratch) console.log('SET UP AFTER RESTORE', missing.join(' '))
    assert.deepEqual(missing.filter(name=>!later.includes(name)),[])
    // The setup check counts those three as required while they are missing; with nothing
    // missing it must require nothing.
    assert.ok(!status.error && !status.requirements_pending && (!status.install_required || missing.length > 0),'Incomplete dev preset')
  }
  if (live) {
    assert.equal(pkg('kernel/home_version').read(home),pkg('package.json').version)
    new (pkg('kernel/grid'))().ensure(home)
    const mark=fs.readFileSync(identity)
    phase('setting up the selected folder')
    const start=performance.now()
    const ready = async () => {
      if (!win) checkCondaSnapshot(process.argv[3], Conda, scratch)
      await globalCheck()
      await server.kernel.proto.init()
      server.kernel.shell?.reset()
    }
    if (scratch) {
      await server.kernel.bin.install({params:{setup:'scratch',mode:'dev',home}}, message => {
        if (message?.raw) process.stdout.write(message.raw)
      })
      await ready()
    } else {
      await require(path.join(process.argv[3], 'restore.cjs')).restore({home,engine,progress:s=>process.stdout.write(s),verify:ready})
    }
    elapsed=(performance.now()-start)/1000
    assert.deepEqual(fs.readFileSync(identity),mark)
  } else {
    await globalCheck()
  }
  const smokeStart=performance.now()
  phase('running relocated tools')
  if (live && win) checkCondaSnapshot(process.argv[3], Conda, scratch)
  assert.equal(canonical(path.join(home,'bin','miniconda')),canonical(prefix))
  const python=bin(prefix,'python')
  const info=JSON.parse(run(python,['-I','-c','import sys,ssl,sqlite3,pip,json; assert ssl.create_default_context().get_ca_certs(); print(json.dumps([sys.prefix,ssl.OPENSSL_VERSION,sqlite3.sqlite_version,pip.__version__]))']))
  assert.equal(canonical(info[0]),canonical(prefix))
  phase('checking native and Python executables')
  const expected=pkg('kernel/bin/conda-pins').PIP_WHEEL.version
  assert.equal(info[3],expected)
  const ref=run(bin(prefix,'node'),['-p','process.execPath'])
  assert.equal(canonical(ref),canonical(bin(prefix,'node')))
  for (const [name,flag] of [['git','--version'],['ffmpeg','-version'],['uv','--version']]) console.log('TOOL',name,run(bin(prefix,name),[flag]).split(/\r?\n/)[0])
  run(bin(helper,'python'),['-I','-c','import fastapi,uvicorn,importlib_metadata'])
  run(bin(helper,'uvicorn'), ['--version'])
  assert.match(run(bin(prefix,'pip'), ['--version']), /pip /)
  assert.match(run(bin(helper,'pip'), ['--version']), /pip /)
  phase('running npm CLIs')
  const cliDir=path.join(home,win?'bin/npm':'bin/npm/bin')
  for (const [name,flag] of [['bluefairy','--version'],['pterm','--help']]) run(path.join(cliDir,name+(win?'.cmd':'')),[flag])
  if (win) {
    assert.equal(canonical(JSON.parse(run(bin(helper,'python'),['-I','-c','import sys,json;print(json.dumps(sys.base_prefix))']))),canonical(prefix))
    assert.match(run(path.join(home,'bin/bluefairy/shims/npm.cmd'),['--version']), /^\d+\.\d+\.\d+/)
  }
  if (process.platform === 'darwin') {
    assert.equal(run(bin(prefix,'openssl'),['version','-d']), 'OPENSSLDIR: "'+prefix+'/ssl"')
    for (const [name,flag] of [['git-lfs','version'],['gh','--version'],['pnpm','--version'],['hf','--help'],['tmux','-V'],['7z','i']]) run(bin(prefix,name),[flag])
  }
  phase('creating a venv')
  const trial=fs.mkdtempSync(path.join(os.tmpdir(),'native-venv-')), venv=path.join(trial,'env')
  try {
    run(python,['-I','-m','venv',venv])
    const r=JSON.parse(run(bin(venv,'python'),['-I','-c','import sys,pip,json; print(json.dumps([sys.base_prefix,sys.prefix,pip.__version__]))']))
    assert.deepEqual([canonical(r[0]),canonical(r[1]),r[2]],[canonical(prefix),canonical(venv),expected])
  } finally { fs.rmSync(trial,{recursive:true,force:true}) }
  assert.equal(installerCalled, false)
  if (live) {
    const {scratchSeconds} = JSON.parse(fs.readFileSync(path.join(process.argv[3],'stock.json')))
    console.log('MEASURE', JSON.stringify({target:home, scratchSeconds, restoreAndDevSeconds:elapsed,
      smokeSeconds:(performance.now()-smokeStart)/1000}))
    if (win) console.log('BENCHMARK', JSON.stringify({method:scratch?'scratch':'constructor',home,setupSeconds:elapsed,
      smokeSeconds:(performance.now()-smokeStart)/1000}))
  }
  console.log('NATIVE_RESTORE_OK', JSON.stringify({platform:process.platform,arch:process.arch,home,requirements:status.requirements.filter(r=>r.relevant).map(r=>r.name),python:info.slice(1)}))
}
main().then(()=>process.exit(0),e=>{console.error(e.stack);process.exit(1)})
