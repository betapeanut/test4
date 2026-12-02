import json,os,runpy,shutil,subprocess,time,winreg
from pathlib import Path
base=runpy.run_path(str(Path(__file__).with_name('probe-bundle.py')))
root=base['ROOT']; engine=base['ENGINE']; method=os.environ['POLICY_TEST_METHOD']
with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,r'SYSTEM\CurrentControlSet\Control\FileSystem') as key:
    assert winreg.QueryValueEx(key,'LongPathsEnabled')[0]==0
home=root/('f'*(69-len(str(root))))
assert len(str(home))==70,(str(home),len(str(home)))
home.mkdir()
env=base['env_at'](home,root/'policy-profile')
node=shutil.which('node')
start=time.monotonic()
if method=='quick':
    code="const path=require('node:path');require(path.join(process.argv[1],'restore.cjs')).restore({home:process.env.PINOKIO_HOME,engine:process.env.PINOKIOD_ROOT,progress:s=>process.stdout.write(s),verify:async()=>{}}).catch(e=>{console.error(e.stack);process.exitCode=1})"
    assert base['sums']()==json.loads((base['ART']/'digests.json').read_bytes())
    base['run']('policy-quick',[node,'-e',code,'--',base['ART']],env)
else:
    base['run']('policy-scratch',[node,engine/'script/install-mode.js'],env,timeout=1000)
code="import sys,ssl,pip; assert ssl.create_default_context().get_ca_certs(); print(sys.prefix,pip.__version__)"
out=subprocess.check_output([home/'bin/miniforge/python.exe','-I','-c',code],env=env,text=True)
assert str(home).casefold() in out.casefold()
print('PATH_POLICY_OK',method,'selected length',len(str(home)),'seconds',round(time.monotonic()-start,2),'python',out.strip(),flush=True)
