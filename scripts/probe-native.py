"""Exercise the published dev preset in a disposable runner or Colab VM."""
import collections
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time

WIN = os.name == "nt"
REQUESTED = os.environ.get("PINOKIONET_VERSION") or json.loads((Path(__file__).resolve().parents[1]/"package.json").read_text())["version"]
ROOT = Path(os.environ["NATIVE_PROBE_ROOT"]).resolve()
SOURCE = Path(os.environ.get("NATIVE_PROBE_HOME", ROOT / "factory" / "home")).resolve()
ENGINE = ROOT / "packages" / "node_modules" / "pinokiod"
PREFIX = SOURCE / "bin" / "miniforge"

def env_for(home, profile, offline=False):
    keys = ("PATH", "SystemRoot", "SystemDrive", "ComSpec", "WINDIR", "PATHEXT", "ProgramFiles",
            "ProgramFiles(x86)", "ProgramW6432", "ProgramData", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
            "USER", "USERNAME", "LOGNAME", "LANG", "LC_ALL", "SHELL", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
    env = {k: os.environ[k] for k in keys if k in os.environ}
    tmp = profile / "tmp"
    app = profile / "AppData" / "Roaming"
    local = profile / "AppData" / "Local"
    for folder in (tmp, app, local):
        folder.mkdir(parents=True, exist_ok=True)
    env.update(HOME=str(profile), USERPROFILE=str(profile), TMPDIR=str(tmp), TEMP=str(tmp), TMP=str(tmp),
               APPDATA=str(app), LOCALAPPDATA=str(local), PINOKIO_HOME=str(home), PINOKIO_SETUP_MODE="dev",
               PINOKIO_CUDA="0", PINOKIO_FS_LINK="0", CI="true", NODE_DISABLE_COMPILE_CACHE="1",
               XDG_CACHE_HOME=str(profile/".cache"), XDG_CONFIG_HOME=str(profile/".config"),
               CONDA_REGISTER_ENVS="false", npm_config_cache=str(profile/"npm-cache"),
               PIP_DISABLE_PIP_VERSION_CHECK="1", PINOKIOD_ROOT=str(ENGINE))
    if WIN:
        env.update(HOMEDRIVE=profile.drive, HOMEPATH=str(profile)[len(profile.drive):])
    if offline:
        env.update(CONDA_OFFLINE="true", PIP_NO_INDEX="1", HF_HUB_OFFLINE="1",
                   HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
                   ALL_PROXY="http://127.0.0.1:9", NO_PROXY="localhost,127.0.0.1")
    return env

def run(label, cmd, env, timeout=1800, cwd=None):
    log = ROOT / (label + ".log")
    print("START", label, flush=True)
    start = time.monotonic()
    with log.open("wb") as f:
        p = subprocess.run(list(map(str, cmd)), cwd=cwd or ROOT, env=env,
                           stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
    seconds = round(time.monotonic()-start, 2)
    print("FINISH", label, p.returncode, seconds, flush=True)
    if p.returncode:
        lines=log.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-45:]: print(line[-650:])
        raise RuntimeError(label + " failed")
    return seconds

def install_wrapper(profile):
    ROOT.mkdir(parents=True,exist_ok=True)
    env=env_for(SOURCE,profile)
    npm=shutil.which("npm.cmd" if WIN else "npm")
    secs=run("npm",[npm,"install","--prefix",ROOT/"packages","--no-audit","--no-fund","pinokionet@"+REQUESTED],env)
    wrapper=json.loads((ENGINE.parent/"pinokionet/package.json").read_text())
    version=json.loads((ENGINE/"package.json").read_text())["version"]
    assert wrapper["version"]==REQUESTED and version==wrapper["dependencies"]["pinokiod"]
    print("ENGINE",version,"HOST",platform.system(),platform.release(),platform.machine(),flush=True)
    return secs

def seed():
    profile=ROOT/"source-profile"
    SOURCE.mkdir(parents=True, exist_ok=True)
    if (SOURCE/"bin"/"miniforge").exists(): raise ValueError("Expected a fresh seed")
    secs=install_wrapper(profile)
    env=env_for(SOURCE,profile)
    node=shutil.which("node")
    secs0 = run("scratch", [node, ENGINE/"script/install-mode.js"], env)
    print((ROOT/"scratch.log").read_text(encoding="utf-8",errors="replace").splitlines()[-2:],flush=True)
    (ROOT/"baseline.json").write_text(json.dumps(dict(npmSeconds=secs,scratchSeconds=secs0,platform=platform.platform(),source=str(SOURCE))))
    inventory()

def inventory():
    trees = collections.Counter()
    cases = collections.defaultdict(list)
    hard = 0
    roots=(str(SOURCE), str(ROOT/"source-profile"), str(ENGINE))
    forms = set()
    for root in roots:
        for value in (root, root.replace("\\","/"), json.dumps(root)[1:-1], Path(root).as_uri()):
            forms.add(value.encode("utf-8"))
            if WIN: forms.add(value.encode("utf-16-le"))
    for base, dirs, files in os.walk(SOURCE):
        for name in list(dirs):
            item=Path(base,name)
            if item.is_symlink() or (WIN and item.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                dirs.remove(name)
        for name in files:
            p=Path(base,name)
            if p.is_symlink() or not p.is_file(): continue
            st=p.stat()
            if st.st_nlink>1: hard+=1
            rel=p.relative_to(SOURCE).as_posix()
            data=p.read_bytes()
            if not any(form in data for form in forms): continue
            basekey="/".join(rel.split("/")[:2])
            ext="pyc" if name.endswith(".pyc") else ("binary" if b"\x00" in data else "text")
            key=basekey+" "+ext
            trees[key]+=1
            if len(cases[key])<6: cases[key].append(rel)
    print("SOURCE PATH INVENTORY",json.dumps(trees),flush=True)
    for key, names in sorted(cases.items()): print(key,json.dumps(names),flush=True)
    print("files with multiple hardlinks",hard,flush=True)
    (ROOT/"inventory.json").write_text(json.dumps(dict(counts=trees,examples=cases,hardlinkFiles=hard),indent=2))

if __name__=="__main__":
    {"seed":seed,"inventory":inventory,"receiver":lambda:install_wrapper(ROOT/"receiver-profile")}[sys.argv[1]]()
