import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess

source = Path(__file__).resolve()
runner = runpy.run_path(str(source.with_name("probe-bundle.py")))
root, artifact, engine = (runner[k] for k in ("ROOT", "ART", "ENGINE"))
assert json.loads((engine / "package.json").read_bytes())["version"] == "8.4.7"
assert runner["sums"]() == json.loads((artifact / "digests.json").read_bytes())
node = shutil.which("node")
failed = False
for mode, folder in (("live", "direct"), ("scratch", "scratch"), ("live", "with spaces")):
    home = root / folder
    home.mkdir()
    env = runner["env_at"](home, root / ("profile-" + folder.replace(" ", "-")))
    env.pop("TMPDIR", None)
    env.update(ProgramFiles=env["USERPROFILE"], **{"ProgramFiles(x86)": env["USERPROFILE"]})
    if mode == "live":
        env.update(CONDA_OFFLINE="true", PIP_NO_INDEX="1", HF_HUB_OFFLINE="1")
    label = "benchmark-" + folder.replace(" ", "-")
    try:
        runner["run"](label, [node, source.with_name("probe-check.cjs"), mode, artifact], env, timeout=900)
    except (RuntimeError, subprocess.TimeoutExpired):
        failed = True
    for line in (root / (label + ".log")).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith(("BENCHMARK ", "NATIVE_RESTORE_OK ", "CONDA_PACKAGES ")):
            print(line, flush=True)
raise SystemExit(int(failed))
