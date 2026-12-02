'use strict'
const fs=require('node:fs'), path=require('node:path'), assert=require('node:assert/strict'), os=require('node:os')
const engine=process.env.PINOKIOD_ROOT
let home=process.env.PINOKIO_HOME
const ticketPath=process.argv[2]
const ticket=JSON.parse(fs.readFileSync(ticketPath))
fs.unlinkSync(ticketPath)
const load = name=>require(path.join(engine,name))
const axios=require(require.resolve('axios',{paths:[engine]}))
const realGet=axios.get.bind(axios)
const assetName='windows-x64-home-v1.zip'
const release='https://github.com/betapeanut/test4/releases/download/v0.1.0/'+assetName
let downloads=0;const ranges=[]
axios.get=(url,...args)=>{
  if (url===release) {downloads++;ranges.push(args[0]?.headers?.Range||null);return realGet(ticket.download,...args)}
  return realGet(url,...args)
}
load('system/prebuilt-homes.json')['8.4.3']={'win32-x64':{tag:'v0.1.0',file:assetName,bytes:ticket.bytes,sha256:ticket.sha256}}
const setup=load('kernel/home-setup')
const Server=load('server')
const Bin=load('kernel/bin'),Conda=load('kernel/bin/conda')
let installs=0
const forbid=()=>{installs++;throw Error('Unexpected package install')}
Bin.prototype.tryInstall=Bin.prototype.download=Conda.prototype.install=Conda.prototype.preparePipSeed=forbid
async function main(){
  const server=new Server({store:{store:{}},agent:'web',portal:'',newsfeed:''});server.port=43217
  await server.start({debug:true});await server.kernel.sysReady
  const original=home
  const grid=load('kernel/grid')
  const first=new grid().ensure(original)
  const origin='http://127.0.0.1:'+server.port
  const post=async (route,data)=>{
    const res=await fetch(origin+'/pinokio/grid/'+route,{method:'POST',headers:{'Content-Type':'application/json',Origin:origin},body:JSON.stringify(data)})
    const body=await res.json()
    if(!res.ok) throw Error('Grid '+route+' '+res.status+' '+JSON.stringify(body))
    return body
  }
  const selected=path.join(process.env.CONSUMER_DRIVE,'new-disk')
  fs.mkdirSync(selected)
  const added=await post('add',{path:selected})
  assert.ok(added.place && added.place.id!==first.id)
  await post('switch',{id:added.place.id,confirm:true})
  home=added.place.path
  const deadline=Date.now()+300000
  while(server.kernel.homedir!==home && Date.now()<deadline) await new Promise(r=>setTimeout(r,250))
  assert.equal(server.kernel.homedir,home)
  await server.kernel.sysReady
  console.log('GRID_SELECTED',original,home);assert.notEqual(path.parse(original).root.toLowerCase(),path.parse(home).root.toLowerCase())
  const place=fs.readFileSync(path.join(home,'.pinokio-place'))
  assert.deepEqual(await setup.choices(home),{home,prebuilt:true})
  server.kernel.download=forbid
  const before=performance.now()
  const bin=server.kernel.bin
  await bin.install({params:JSON.stringify({setup:'prebuilt',home})},data=>{
    if(typeof data.raw==='string'&&data.raw.includes('Verified all')) console.log('INVENTORY',data.raw.trim())
  })
  const seconds=(performance.now()-before)/1000
  assert.deepEqual(fs.readFileSync(path.join(home,'.pinokio-place')),place)
  assert.equal(await setup.choices(home),null)
  const result=await bin.check({bin:bin.preset('dev')})
  assert.equal(result.install_required,false)
  assert.equal(result.requirements_pending,false)
  const message = "python -c \"import json,sys; open('shell-runtime.json','w').write(json.dumps(sys.prefix))\""
  await server.kernel.exec({path:os.homedir(),message}, () => {})
  const shellPrefix = JSON.parse(fs.readFileSync(path.join(os.homedir(),'shell-runtime.json'),'utf8'))
  assert.equal(fs.realpathSync(shellPrefix).toLowerCase(),fs.realpathSync(path.join(home,'bin/miniforge')).toLowerCase())
  assert.equal(fs.existsSync(path.join(original,'bin/miniforge')),false)
  assert.equal(new grid().markOf(original), first.id)
  assert.equal(downloads,4);assert.equal(new Set(ranges).size,4);assert.equal(installs,0)
  console.log('HOME_SETUP_OK',JSON.stringify({account:process.env.USERNAME,seconds:Math.round(seconds*100)/100,rangeRequests:downloads,gridSwitch:true,managedShell:true,packageInstalls:installs,bytes:ticket.bytes,requirements:result.requirements.map(x=>x.name)}))
}
main().then(()=>process.exit(0),e=>{console.error(e.stack);process.exit(1)})
