"""Exercise the published dev preset in a disposable runner or Colab VM."""
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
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
            "USER", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "PUBLIC", "ALLUSERSPROFILE", "PSModulePath", "OS", "LOGNAME", "LANG", "LC_ALL", "SHELL", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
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
    if sys.platform == "darwin":
        env.update(HOMEBREW_NO_BOOTSNAP="1", HOMEBREW_TEMP=str(tmp))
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
    try:
        with log.open("wb") as f:
            p = subprocess.run(list(map(str, cmd)), cwd=cwd or ROOT, env=env,
                               stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired:
        print("TIMEOUT", label, timeout, flush=True)
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-45:]:
            print(ascii(line[-650:]))
        raise
    seconds = round(time.monotonic()-start, 2)
    print("FINISH", label, p.returncode, seconds, flush=True)
    if p.returncode:
        lines=log.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-45:]: print(ascii(line[-650:]))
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
    if sys.platform == "darwin":
        arch = subprocess.check_output(["node","-p","process.arch"],env=env,text=True).strip()
        assert {"arm64":"arm64", "x86_64":"x64"}[platform.machine()]==arch==os.environ["MACOS_ARCH"]
    print("ENGINE",version,"HOST",platform.system(),platform.release(),platform.machine(),flush=True)
    return secs

def scratch(home, profile):
    home.mkdir(parents=True, exist_ok=True)
    if (home/"bin"/"miniforge").exists(): raise ValueError("Expected a fresh home")
    env=env_for(home,profile)
    if WIN:
        # The dev ZIP does not use Visual Studio. Keep the runner's installs out of setup.
        env.update({"ProgramFiles": str(profile), "ProgramFiles(x86)": str(profile)})
    node=shutil.which("node")
    if sys.platform == "darwin":
        # Stock setup opens an interactive installer if Apple's tools are missing.
        run("developer-tools", [node, "-e", "require(process.env.PINOKIOD_ROOT+'/kernel/bin/xcode-tools').detectCommandLineTools().then(s=>{if(!s.valid) throw Error(s.reason)})"], env)
    return run("scratch", [node, ENGINE/"script/install-mode.js"], env)

def seed():
    profile=ROOT/"source-profile"
    secs=install_wrapper(profile)
    secs0=scratch(SOURCE,profile)
    print((ROOT/"scratch.log").read_text(encoding="utf-8",errors="replace").splitlines()[-2:],flush=True)
    (ROOT/"baseline.json").write_text(json.dumps(dict(npmSeconds=secs,scratchSeconds=secs0,platform=platform.platform(),source=str(SOURCE))))

if __name__=="__main__":
    {"seed":seed,"receiver":lambda:install_wrapper(ROOT/"receiver-profile")}[sys.argv[1]]()
