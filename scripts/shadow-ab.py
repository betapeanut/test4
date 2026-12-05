"""Build the extras for an existing verified 8.4.7 Constructor EXE and compare fresh installs."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import time
import zipfile


def main():
    if sys.platform != "win32":
        raise ValueError("Run this comparison on Windows")
    root = Path(r"C:\pkab")
    factory = root / "scratch"
    trial = root / "direct-check"
    trial.mkdir()
    engine = root / "packages/node_modules/pinokiod"
    assert json.loads((engine / "package.json").read_bytes())["version"] == "8.4.7"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 43217))

    scripts = Path(__file__).resolve().parent
    os.environ.update(NATIVE_PROBE_ROOT=str(root), NATIVE_PROBE_HOME=str(factory),
                      PINOKIONET_VERSION="0.1.3", PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    bundle = trial / "bundle"
    bundle.mkdir()
    for name in ("runtime.exe", "explicit.txt"):
        source = root / "asset" / name
        expected = json.loads((root / "asset/digests.json").read_bytes())[name]
        with source.open("rb") as f:
            assert hashlib.file_digest(f, "sha256").hexdigest() == expected, name
        shutil.copyfile(source, bundle / name)
    (bundle / "stock.json").write_text(json.dumps({"engine":"8.4.7", "scratchSeconds":410.787782}))
    shutil.copyfile(scripts / "restore.cjs", bundle / "restore.cjs")

    runner = runpy.run_path(str(scripts / "probe-bundle.py"))
    runner["package_windows_tools"].__globals__["ART"] = bundle
    runner["package_windows_tools"](runner["env_at"](factory, trial / "package-profile"))
    (bundle / "digests.json").write_text(json.dumps(runner["sums"]()))
    archive = trial / "windows-direct.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        for file in sorted(bundle.rglob("*")):
            if file.is_file():
                zipped.write(file, file.relative_to(bundle))
    print("WINDOWS_ZIP_BYTES", archive.stat().st_size, flush=True)
    received = trial / "receiver"
    start = time.monotonic()
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(received)
    print("ZIP_EXTRACTION_SECONDS", round(time.monotonic()-start, 3), flush=True)
    runner["package_windows_tools"].__globals__["ART"] = received
    assert runner["sums"]() == json.loads((received / "digests.json").read_bytes())

    # Only the test server should listen on localhost. Pinokiod's source is untouched.
    probe = trial / "probe-check.cjs"
    code = (scripts / "probe-check.cjs").read_text(encoding="utf-8")
    marker = "  server.port=43217"
    assert code.count(marker) == 1
    code = code.replace(marker, marker + """
  const NetworkServer = require('node:net').Server
  const listen = NetworkServer.prototype.listen
  NetworkServer.prototype.listen = function (...args) {
    if (args[0] === 43217) args.splice(1, 0, '127.0.0.1')
    return listen.apply(this, args)
  }
""")
    probe.write_text(code, encoding="utf-8")
    node = shutil.which("node")
    results = {}
    for method, subdir in (("live", "direct"), ("scratch", "fresh1")):
        home = root / subdir
        home.mkdir()
        env = runner["env_at"](home, trial / "profiles" / subdir)
        env.pop("TMPDIR", None)
        if method == "live":
            env.update(CONDA_OFFLINE="true", PIP_NO_INDEX="1", HF_HUB_OFFLINE="1")
        label = "directcheck-" + subdir
        try:
            runner["run"](label, [node, probe, method, received], env, timeout=1080)
        except (RuntimeError, subprocess.TimeoutExpired) as err:
            results[method] = {"error": str(err)}
        lines = (root / (label + ".log")).read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines:
            if line.startswith(("NATIVE_STAGE ", "NATIVE_RESTORE_OK ", "CONDA_PACKAGES ", "BENCHMARK ")):
                print(line, flush=True)
            if line.startswith("BENCHMARK "):
                results[method] = json.loads(line.removeprefix("BENCHMARK "))
        (trial / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(json.dumps(results, indent=2), flush=True)
    return int(any("error" in results[method] for method in ("live","scratch")))


if __name__ == "__main__":
    sys.exit(main())
