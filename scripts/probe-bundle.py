"""Build an offline native home from the published server and test a clean restore."""
import hashlib
import json
import os
from pathlib import Path
import re
import platform
import runpy
import shutil
import subprocess
import sys
import tempfile

base = runpy.run_path(str(Path(__file__).with_name("probe-native.py")))
ROOT, SOURCE, ENGINE, PREFIX = (base[k] for k in ("ROOT","SOURCE","ENGINE","PREFIX"))
WIN, env_for, run = (base[k] for k in ("WIN","env_for","run"))
SCRIPTS=Path(__file__).resolve().parent
ART=ROOT/"asset"
MAC = sys.platform == "darwin"
INSTALLER = ART / {"darwin":"bootstrap.sh", "win32":"runtime.exe", "linux":"runtime.sh"}[sys.platform]

def python_at(prefix):
    return prefix/("python.exe" if WIN else "bin/python")

def env_at(home,profile,offline=False):
    env=env_for(home,profile,offline)
    pre=home/"bin/miniforge"
    dirs=[pre,pre/"Library/bin",pre/"Scripts",pre/"condabin"] if WIN else [pre/"bin"]
    env["PATH"]=os.pathsep.join([*(str(d) for d in dirs),env["PATH"]])
    env.update(PINOKIONET_VERSION=base["REQUESTED"],PINOKIOD_VERSION=json.loads((ENGINE/"package.json").read_bytes())["version"],PYTHONDONTWRITEBYTECODE="1")
    return env

def sums():
    names=["home.json.gz","home.tar.gz",INSTALLER.name,"home-image.py","restore.cjs","explicit.txt","stock.json"]
    return {n: hashlib.file_digest((ART/n).open("rb"),"sha256").hexdigest() for n in names}

def build_runtime(lock, env):
    recipe = ROOT / "recipe"
    recipe.mkdir(exist_ok=True)
    requested=json.loads(subprocess.check_output([str(python_at(PREFIX)),"-I","-B","-c","from conda.history import History;import sys,json;print(json.dumps(sorted(map(str,History(sys.prefix).get_requested_specs_map().values()))))"],env=env,text=True))
    assert requested
    shutil.copy2(PREFIX/"conda-meta/pinned",recipe/"pinned")
    conf=dict(name="Bootstrap",version=base["REQUESTED"],installer_type="exe" if WIN else "sh",installer_filename=INSTALLER.name,
              channels=["conda-forge"],condarc={"channels":["conda-forge"]},environment_file=str(lock),
              user_requested_specs=requested,extra_files=[{"pinned":"conda-meta/pinned"}],initialize_conda=False,register_envs=False)
    if WIN:
        conf.update(register_python=False, keep_pkgs=True, menu_packages=[], check_path_spaces=False)
    elif not MAC:
        requirements=[]
        capacities=[]
        for record in (PREFIX/"conda-meta").glob("*.json"):
            pkg=json.loads(record.read_bytes())
            capacities.extend(len(os.fsencode(row["prefix_placeholder"])) for row in pkg.get("paths_data",{}).get("paths",[])
                              if row.get("file_mode")=="binary" and row.get("prefix_placeholder"))
            for dep in pkg.get("depends",[]):
                if dep.startswith("__glibc"):
                    match=re.search(r">=\s*([0-9.]+)",dep)
                    if match: requirements.append(tuple(map(int,match[1].split("."))))
        if not capacities or min(capacities)<255:
            raise RuntimeError("These packages cannot satisfy the published Linux prefix limit")
        if requirements and max(requirements)>(2,28):
            raise RuntimeError("These packages require a newer glibc than the Linux bootstrap supports")
        if requirements: conf["virtual_specs"]=["__glibc>="+".".join(map(str,max(requirements)))]
    builder = Path(os.environ["NATIVE_BUILDER"])
    if WIN:
        (recipe/"construct.yaml").write_text(json.dumps(conf))
        buildenv = dict(env, CONDA_EXE=str(PREFIX/"Scripts/conda.exe"))
        buildenv["PATH"] = os.pathsep.join([str(builder/"Library/bin"), str(builder/"Scripts"), str(builder), env["PATH"]])
        run("constructor", [builder/"Scripts/constructor.exe", "--output-dir", ART, recipe], buildenv)
        return
    ctor, micro = builder/"bin/constructor", builder/"bin/micromamba"
    record, = (builder/"conda-meta").glob("micromamba-[0-9]*.json")
    notices = Path(json.loads(record.read_bytes())["link"]["source"])/"info/licenses"
    if not (notices/"mamba/LICENSE").is_file():
        raise RuntimeError("Missing the embedded micromamba distribution's notices")
    for f in sorted(notices.rglob("*")):
        if f.is_file():
            conf["extra_files"].append({str(f):"share/licenses/bootstrap-extractor/"+f.relative_to(notices).as_posix()})
    (recipe/"construct.yaml").write_text(json.dumps(conf))
    buildenv=dict(env,CONDA_EXE=str(PREFIX/"bin/conda"))
    buildenv["PATH"]=str(builder/"bin")+os.pathsep+os.environ["PATH"]
    run("constructor",[ctor,"--conda-exe",micro,"--output-dir",ART,recipe],buildenv)

def build():
    ART.mkdir(exist_ok=True)
    env=env_at(SOURCE,ROOT/"source-profile")
    cmd=[str(python_at(PREFIX)),"-I","-B","-m","conda","list","--prefix",str(PREFIX),"--no-pip","--explicit","--sha256"]
    raw=subprocess.check_output(cmd,env=env,text=True).strip().splitlines()
    first=raw.index("@EXPLICIT")
    rows=[r.strip() for r in raw[first+1:] if r.strip() and not r.startswith("#")]
    rows=[r.replace("#sha256:","#") for r in rows]
    subdir = {
        ("linux", "x86_64"): "linux-64", ("linux", "aarch64"): "linux-aarch64",
        ("darwin", "arm64"): "osx-arm64", ("darwin", "x86_64"): "osx-64",
        ("win32", "amd64"): "win-64",
    }[sys.platform, platform.machine().lower()]
    package_url = rf"https://conda\.anaconda\.org/conda-forge/(?:{subdir}|noarch)/[\w+.!-]+\.(?:conda|tar\.bz2)#[0-9a-f]{{64}}"
    if not rows or not all(re.fullmatch(package_url,row) for row in rows):
        raise RuntimeError(f"Expected hashed conda-forge packages for {subdir}")
    lock=ART/"explicit.txt"
    lock.write_text("@EXPLICIT\n"+"\n".join(rows)+"\n")
    print("LOCK",len(rows),"packages",flush=True)
    stock = {"scratchSeconds":json.loads((ROOT/"baseline.json").read_bytes())["scratchSeconds"]}
    if MAC:
        # Compare the restore with this architecture's actual stock installation.
        gettext = SOURCE/"bin/homebrew/opt/gettext/bin/gettext"
        stock["gettext"] = subprocess.check_output([gettext, "--version"],env=env,text=True).splitlines()[0] if gettext.exists() else None
        seed = json.loads((ENGINE/"system/pip_seed.json").read_bytes())
        if hashlib.sha256((PREFIX.parent/seed["filename"]).read_bytes()).hexdigest() != seed["sha256"]:
            raise RuntimeError("Cached pip seed differs from the published engine")
    (ART/"stock.json").write_text(json.dumps(stock))
    build_runtime(lock,env)
    shutil.copy2(SCRIPTS/"home-image.py",ART/"home-image.py")
    run("capture",[python_at(PREFIX),"-I","-B",ART/"home-image.py","capture",SOURCE,ART,ROOT/"source-profile",ROOT/"source-profile/tmp"],env)
    shutil.copy2(SCRIPTS/"restore.cjs",ART/"restore.cjs")
    hashes=sums()
    (ART/"digests.json").write_text(json.dumps(hashes,indent=2))
    print("ASSET",sum((ART/k).stat().st_size for k in hashes),"bytes",flush=True)

def offline_node(node):
    if MAC:
        return ["/usr/bin/sandbox-exec","-p","(version 1)(allow default)(deny network-outbound)",node]
    return [node]

def check(home,profile):
    env=env_at(home,profile,True)
    node=os.environ.get("PROBE_NODE") or shutil.which("node")
    seconds=run("check-"+home.name,[*offline_node(node),SCRIPTS/"probe-check.cjs","check",ART],env,timeout=330)
    for ln in (ROOT/("check-"+home.name+".log")).read_text(encoding="utf-8",errors="replace").splitlines():
        if ln.startswith(("TOOL ","NATIVE_RESTORE_OK")): print(ln,flush=True)
    return seconds

def restore(home,profile,scratch_seconds=None):
    if home.exists(): raise RuntimeError("Expected unused test prefix: "+str(home))
    home.mkdir(parents=True)
    env=env_at(home,profile,True)
    node=os.environ.get("PROBE_NODE") or shutil.which("node")
    # Exercise the same running server that owns the user's selected folder.
    if WIN:
        # Windows needs localhost for its live shell, even while package tools are offline.
        env=env_at(home,profile)
        env.pop("TMPDIR",None)
        env.update(CONDA_OFFLINE="true", PIP_NO_INDEX="1", HF_HUB_OFFLINE="1")
    label="live-"+home.name
    run(label,[*offline_node(node),SCRIPTS/"probe-check.cjs","live",ART],env,timeout=1080)
    for line in (ROOT/(label+".log")).read_text(encoding="utf8",errors="replace").splitlines():
        if line.startswith(("NATIVE_STAGE","NATIVE_RESTORE_OK","MEASURE","TOOL ","Verified all",
                            "Installing the bundled", "Preparing the installed", "Applying the selected",
                            "Restoring file links", "Verifying ")):
            print(line,flush=True)
        if line.startswith("MEASURE "):
            measurement = json.loads(line.removeprefix("MEASURE "))
            with (ROOT/"timings.md").open("a") as out:
                baseline = measurement['scratchSeconds'] if scratch_seconds is None else scratch_seconds
                out.write(f"| {home.name} | {measurement['restoreAndDevSeconds']:.1f} | {baseline:.1f} |\n")

def verify():
    (ROOT/"timings.md").write_text("| Home | Restore and dev check (s) | Fresh setup (s) |\n| --- | ---: | ---: |\n")
    assert sums()==json.loads((ART/"digests.json").read_text())
    # Once factory and its profile are unavailable, no app can silently use the builder's interpreter.
    old=SOURCE.with_name("factory-unavailable")
    if SOURCE.exists(): SOURCE.rename(old)
    origin_profile=ROOT/"source-profile"
    if origin_profile.exists(): origin_profile.rename(ROOT/"factory-profile-unavailable")
    target1=ROOT/"receiver-one"/"short"
    scratch_seconds = None
    if WIN:
        parent=Path(os.environ["SystemDrive"]+os.sep)/"Users"/"Public"
        parent=Path(os.environ.get("NATIVE_SECOND_DRIVE_ROOT",parent))
        loc=Path(tempfile.mkdtemp(prefix="pinokio-verify-",dir=parent))
        target2=loc/"deeper"/"independent"/"on second drive"
        assert target1.drive.lower()!=target2.drive.lower(), (target1,target2)
    else:
        # On macOS /tmp aliases /private/tmp and its folders inherit the wheel group.
        loc=Path(tempfile.mkdtemp(prefix="pinokio-verify-", dir="/tmp" if MAC else None))
        target2=loc/"longer"/"independent"/"custom-folder"
    for target in (target1,target2):
        profile=ROOT/"profiles"/target.name
        restore(target,profile,scratch_seconds)
        if target == target1:
            first_place=(target1/".pinokio-place").read_bytes()
    assert (target1/".pinokio-place").read_bytes()==first_place
    assert (target2/".pinokio-place").read_bytes()!=first_place
    first_prefix=target1/"bin/miniforge"
    reported=subprocess.check_output([python_at(first_prefix),"-I","-c","import sys; print(sys.prefix)"],
                                     env=env_at(target1,ROOT/"profiles"/target1.name),text=True).strip()
    assert Path(reported).samefile(first_prefix)

def benchmark():
    assert WIN and sums() == json.loads((ART / "digests.json").read_text())
    node = shutil.which("node")
    measurements = {}
    for method in ("constructor", "scratch"):
        home = ROOT / ("prebuilt" if method == "constructor" else "scratch")
        home.mkdir()
        env = env_at(home, ROOT / "profiles" / method)
        env.pop("TMPDIR", None)
        if method == "constructor":
            env.update(CONDA_OFFLINE="true", PIP_NO_INDEX="1", HF_HUB_OFFLINE="1")
        label = "live-" + method
        run(label, [node, SCRIPTS / "probe-check.cjs", method, ART], env, timeout=1080)
        for line in (ROOT / (label + ".log")).read_text(encoding="utf8", errors="replace").splitlines():
            if line.startswith(("NATIVE_STAGE", "NATIVE_RESTORE_OK", "CONDA_PACKAGES", "BENCHMARK ", "TOOL ", "Verified all")):
                print(line, flush=True)
            if line.startswith("BENCHMARK "):
                measurements[method] = json.loads(line.removeprefix("BENCHMARK "))["setupSeconds"]
    report = f"| Method | Install and readiness check (s) |\n| --- | ---: |\n| Constructor | {measurements['constructor']:.2f} |\n| Scratch | {measurements['scratch']:.2f} |\n"
    (ROOT / "timings.md").write_text(report)


if __name__=="__main__":
    if sys.argv[1]=="build": build()
    elif sys.argv[1]=="verify": verify()
    elif sys.argv[1]=="benchmark": benchmark()
    elif sys.argv[1]=="check": check(Path(sys.argv[2]),Path(sys.argv[3]))
    else: raise SystemExit("unknown probe mode")
