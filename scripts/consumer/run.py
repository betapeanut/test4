from pathlib import Path
import os
import runpy
import shutil
here=Path(__file__).resolve().parent
base=runpy.run_path(str(here.parent/'probe-native.py'))
root,engine=base['ROOT'],base['ENGINE']
shutil.copy2(here/'home-setup.js',engine/'kernel/home-setup.js')
(engine/'test').mkdir(exist_ok=True)
shutil.copy2(here/'home-setup.test.js',engine/'test/home-setup.test.js')
(engine/'system/prebuilt-homes.json').write_text('{}')
p=engine/'kernel/bin/index.js'
s=p.read_text(encoding='utf8')
old='  async install(req, ondata) {'
assert s.count(old)==1
s=s.replace(old,old+"\n    return require('../home-setup').install(this, req, ondata, () => this.#installRequirements(req, ondata))\n  }\n  async #installRequirements(req, ondata) {")
p.write_text(s,encoding='utf8')
home=root/'old-home'
home.mkdir()
env=base['env_for'](home,root/'profile')
env['CONSUMER_DRIVE']=os.environ['NATIVE_SECOND_DRIVE_ROOT']
node=shutil.which('node')
base['run']('unit',[node,'--test',engine/'test/home-setup.test.js'],env)
base['run']('consumer',[node,here/'consumer.cjs',root/'ticket.json'],env,timeout=1800)
for line in (root/'consumer.log').read_text(encoding='utf8',errors='replace').splitlines():
    if line.startswith(('GRID_SELECTED','INVENTORY','HOME_SETUP_OK')): print(line,flush=True)
