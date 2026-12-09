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
import tarfile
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
    names=[INSTALLER.name,"restore.cjs","explicit.txt","stock.json","tools.tar.gz","helper.txt",
           *(p.relative_to(ART).as_posix() for p in sorted((ART/"wheels").glob("*.whl")))]
    if MAC:
        names += ["brew-paths.json", "brew-paths.py"]
    hashes = {}
    for name in names:
        with (ART/name).open("rb") as f:
            hashes[name] = hashlib.file_digest(f,"sha256").hexdigest()
    return hashes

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
        # Pinokio's g++ stand-ins (cc, gcc, c++, g++) belong to no conda package, so the installer
        # carries them as extra files; a restored home then needs nothing more before its first build.
        for name in ("cc","gcc","c++","g++"):
            standin=PREFIX/"bin"/name
            if not standin.is_file() or b"PINOKIO_STAND_IN" not in standin.read_bytes()[:512]:
                raise RuntimeError("The seeded home is missing Pinokio's stand-in "+name)
            conf["extra_files"].append({str(standin):"bin/"+name})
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

def package_tools(env):
    seed = json.loads((ENGINE/"system/pip_seed.json").read_bytes())
    wheel = "bin/" + seed["filename"]
    with (SOURCE/wheel).open("rb") as f:
        if hashlib.file_digest(f,"sha256").hexdigest() != seed["sha256"]:
            raise RuntimeError("Cached pip seed differs from the published engine")
    helper = SOURCE/"bin/py/env"/("Scripts/python.exe" if WIN else "bin/python")
    lock = ART/"helper.txt"
    lock.write_bytes(subprocess.check_output([helper,"-I","-m","pip","freeze"],env=env))
    run("helper-wheels",[python_at(PREFIX),"-I","-m","pip","--isolated","download","--only-binary=:all:",
        "--no-deps","-r",lock,"-d",ART/"wheels"],dict(env,PIP_CONFIG_FILE=os.devnull),timeout=180)
    names = [wheel, "bin/npm", "bin/py", "prototype"]
    if MAC:
        shutil.copy2(SCRIPTS/"brew-paths.py", ART/"brew-paths.py")
        run("brew-paths", [python_at(PREFIX), "-I", ART/"brew-paths.py", "capture", SOURCE, ART/"brew-paths.json"], env)
        # macOS tar preserves attributes and signatures on the bundled Brew files.
        run("tools", ["/usr/bin/tar", "-czf", ART/"tools.tar.gz", "--exclude", "bin/py/env",
                      "-C", SOURCE, *names, "bin/homebrew"], env)
        return
    with tarfile.open(ART/"tools.tar.gz","w:gz",compresslevel=3) as archive:
        for name in names:
            archive.add(SOURCE/name, name, filter=lambda entry: None if entry.name == "bin/py/env" else entry)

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
    stock = {"engine":env["PINOKIOD_VERSION"],
             "scratchSeconds":json.loads((ROOT/"baseline.json").read_bytes())["scratchSeconds"]}
    if MAC:
        # Compare the restore with this architecture's actual stock installation.
        gettext = SOURCE/"bin/homebrew/opt/gettext/bin/gettext"
        stock["gettext"] = subprocess.check_output([gettext, "--version"],env=env,text=True).splitlines()[0] if gettext.exists() else None
    (ART/"stock.json").write_text(json.dumps(stock))
    build_runtime(lock,env)
    package_tools(env)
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

def restore(home,profile):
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
        if line.startswith(("NATIVE_STAGE","NATIVE_RESTORE_OK","MEASURE","TOOL ","Verified all")):
            print(line,flush=True)
        if line.startswith("MEASURE "):
            measurement = json.loads(line.removeprefix("MEASURE "))
            with (ROOT/"timings.md").open("a") as out:
                out.write(f"| {home.name} | {measurement['restoreAndDevSeconds']:.1f} | {measurement['scratchSeconds']:.1f} |\n")

def verify():
    (ROOT/"timings.md").write_text("| Home | Restore and dev check (s) | Fresh setup (s) |\n| --- | ---: | ---: |\n")
    assert sums()==json.loads((ART/"digests.json").read_text())
    # Once factory and its profile are unavailable, no app can silently use the builder's interpreter.
    old=SOURCE.with_name("factory-unavailable")
    if SOURCE.exists(): SOURCE.rename(old)
    origin_profile=ROOT/"source-profile"
    if origin_profile.exists(): origin_profile.rename(ROOT/"factory-profile-unavailable")
    target1=ROOT/"receiver-one"/"short"
    if WIN:
        parent=Path(os.environ["SystemDrive"]+os.sep)/"Users"/"Public"
        parent=Path(os.environ.get("NATIVE_SECOND_DRIVE_ROOT",parent))
        # The Windows 2022 receiver deliberately has the classic path limit enabled.
        target2=Path(tempfile.mkdtemp(prefix="home-",dir=parent))/"second"
        assert target1.drive.lower()!=target2.drive.lower(), (target1,target2)
    else:
        # On macOS /tmp aliases /private/tmp and its folders inherit the wheel group.
        loc=Path(tempfile.mkdtemp(prefix="pinokio-verify-", dir="/tmp" if MAC else None))
        target2=loc/"longer"/"independent"/"custom-folder"
    for target in (target1,target2):
        profile=ROOT/"profiles"/target.name
        restore(target,profile)
        if target == target1:
            first_place=(target1/".pinokio-place").read_bytes()
    assert (target1/".pinokio-place").read_bytes()==first_place
    assert (target2/".pinokio-place").read_bytes()!=first_place
    first_prefix=target1/"bin/miniforge"
    reported=subprocess.check_output([python_at(first_prefix),"-I","-c","import sys; print(sys.prefix)"],
                                     env=env_at(target1,ROOT/"profiles"/target1.name),text=True).strip()
    assert Path(reported).samefile(first_prefix)

if __name__=="__main__":
    if sys.argv[1]=="build": build()
    elif sys.argv[1]=="verify": verify()
    elif sys.argv[1]=="check": check(Path(sys.argv[2]),Path(sys.argv[3]))
    else: raise SystemExit("unknown probe mode")
