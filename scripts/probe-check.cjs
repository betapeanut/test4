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
    return execFileSync(process.env.ComSpec||'cmd.exe',['/d','/c',command,...args],options).trim()
  }
  return execFileSync(command,args,options).trim()
}
function canonical(p) { const value=fs.realpathSync(p);return win ? value.toLowerCase():value }
async function main() {
  const pkg = type=>require(path.join(engine,type))
  let installerCalled = false
  const no=()=>{installerCalled = true; throw Error('Unexpected package installation during verification')}
  const Bin=pkg('kernel/bin'), Conda=pkg('kernel/bin/conda')
  Bin.prototype.install=Bin.prototype.download=Bin.prototype.tryInstall=no
  Conda.prototype.install=Conda.prototype.preparePipSeed=no
  if (process.argv[2] === 'restore') {
    const restore = require(path.join(process.argv[3], 'restore.cjs')).restore
    await restore({home, engine, progress: msg => process.stdout.write(msg), verify: async () => {}})
    return
  }
  const live = process.argv[2] === 'live'
  const phase = name => { if (live) console.log('NATIVE_STAGE',new Date().toISOString(),name) }
  const Server=pkg('server')
  const server=new Server({store:{store:{}},agent:'web',portal:'',newsfeed:''})
  server.port=43217
  phase('starting server')
  await server.start({debug:true})
  phase('server listening')
  assert.equal(canonical(server.kernel.homedir),canonical(home))
  const identity = path.join(home, '.pinokio-place')
  if (process.argv[2] === 'prime') {
    assert.equal(pkg('kernel/home_version').read(home), pkg('package.json').version)
    if (!fs.existsSync(identity)) fs.writeFileSync(identity, 'selected-' + path.basename(home))
    fs.writeFileSync(path.join(os.homedir(), 'selected-place'), fs.readFileSync(identity))
    return
  }
  await server.kernel.sysReady
  phase('kernel ready')
  let elapsed
  let status
  const globalCheck = async () => {
    phase('refreshing installed tools')
    const bin = server.kernel.bin
    await bin.refreshInstalled()
    phase('checking dev requirements')
    status = await bin.check({bin:bin.preset('dev')})
    assert.deepEqual(status.requirements.filter(r=>r.relevant && !r.installed).map(r=>r.name),[])
    assert.ok(!status.error && !status.install_required && !status.requirements_pending,'Incomplete dev preset')
  }
  if (live) {
    assert.equal(pkg('kernel/home_version').read(home),pkg('package.json').version)
    new (pkg('kernel/grid'))().ensure(home)
    const mark=fs.readFileSync(identity)
    phase('restoring selected folder')
    const start=performance.now()
    await require(path.join(process.argv[3], 'restore.cjs')).restore({
      home,engine,progress:s=>process.stdout.write(s),verify:async()=>{
        await globalCheck()
        await server.kernel.proto.init()
        server.kernel.shell?.reset()
      }
    })
    elapsed=(performance.now()-start)/1000
    assert.deepEqual(fs.readFileSync(identity),mark)
  } else {
    if (process.env.NATIVE_CHECK_PLACE === '1') {
      assert.deepEqual(fs.readFileSync(identity), fs.readFileSync(path.join(os.homedir(), 'selected-place')))
    }
    await globalCheck()
  }
  const smokeStart=performance.now()
  phase('running relocated tools')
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
  phase('creating a venv')
  const trial=fs.mkdtempSync(path.join(os.tmpdir(),'native-venv-')), venv=path.join(trial,'env')
  try {
    run(python,['-I','-m','venv',venv])
    const r=JSON.parse(run(bin(venv,'python'),['-I','-c','import sys,pip,json; print(json.dumps([sys.base_prefix,sys.prefix,pip.__version__]))']))
    assert.deepEqual([canonical(r[0]),canonical(r[1]),r[2]],[canonical(prefix),canonical(venv),expected])
  } finally { fs.rmSync(trial,{recursive:true,force:true}) }
  assert.equal(installerCalled, false)
  if (live) console.log('MEASURE',JSON.stringify({target:home,restoreAndDevSeconds:Number(elapsed.toFixed(2)),smokeSeconds:Number(((performance.now()-smokeStart)/1000).toFixed(2))}))
  console.log('NATIVE_RESTORE_OK', JSON.stringify({platform:process.platform,arch:process.arch,home,requirements:status.requirements.filter(r=>r.relevant).map(r=>r.name),python:info.slice(1)}))
}
main().then(()=>process.exit(0),e=>{console.error(e.stack);process.exit(1)})
