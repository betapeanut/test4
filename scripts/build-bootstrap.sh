#!/usr/bin/env bash
set -euo pipefail

: "${PILOT_DIR:?}" "${PINOKIOD_ROOT:?}" "${PINOKIONET_VERSION:?}" "${CONSTRUCTOR_EXE:?}"
[[ $(uname -s) == Darwin ]] || { echo 'Run on a native macOS runner.' >&2; exit 1; }
artifact="$PILOT_DIR/artifact"
source_home="$PILOT_DIR/source-home"
profile="$PILOT_DIR/source-profile"
recipe="$PILOT_DIR/recipe"
prefix="$source_home/bin/miniforge"
mkdir -p "$artifact"
mkdir "$source_home" "$profile" "$recipe" "$profile/brew-tmp" "$PILOT_DIR/source-tmp"

# Keep the runner's Pinokio settings, credentials and Conda environment out of setup.
# The same check used by the Brew module avoids opening a GUI installer in CI.
node - "$PINOKIOD_ROOT" <<'JS'
const { detectCommandLineTools } = require(`${process.argv[2]}/kernel/bin/xcode-tools.js`)
detectCommandLineTools().then(status => {
  if (!status.valid) throw new Error(`Runner needs Apple Command Line Tools: ${status.reason}`)
})
JS
start=$SECONDS
seed_env() {
  env -i HOME="$profile" PATH="$PATH" SHELL=/bin/bash USER="$(id -un)" LANG=en_US.UTF-8 \
    NODE_DISABLE_COMPILE_CACHE=1 HOMEBREW_NO_BOOTSNAP=1 TMPDIR="$PILOT_DIR/source-tmp" HOMEBREW_TEMP="$profile/brew-tmp" CI=true PINOKIO_HOME="$source_home" PINOKIO_SETUP_MODE=dev "$@"
}
seed_env node "$PINOKIOD_ROOT/script/install-mode.js" > "$PILOT_DIR/scratch-install.log" 2>&1 || {
    tail -n 100 "$PILOT_DIR/scratch-install.log" >&2
    exit 1
  }
if [[ $(uname -m) == x86_64 && ! -x "$source_home/bin/homebrew/opt/gettext/bin/gettext" ]]; then
  # The current formula no longer lists Intel bottles. Install Homebrew's
  # published Sonoma bottles with the checksums from homebrew-core@21f6c4fc2bf9.
  mkdir "$profile/bottles"
  bottles=()
  while read -r formula filename sha; do
    bottle="$profile/bottles/$filename"
    token=$(curl -fsSL --retry 3 "https://ghcr.io/token?service=ghcr.io&scope=repository:homebrew/core/$formula:pull" | jq -er .token)
    curl -fsSL --retry 3 -H "Authorization: Bearer $token" "https://ghcr.io/v2/homebrew/core/$formula/blobs/sha256:$sha" -o "$bottle"
    echo "$sha  $bottle" | shasum -a 256 -c -
    bottles+=("$bottle")
  done <<'BOTTLES'
json-c json-c--0.19.sonoma.bottle.tar.gz 616cd6df4b887c15fbe14f1b8e15a1832d0e7790152bd5ae5c6469c896d96fae
libunistring libunistring--1.4.2.sonoma.bottle.tar.gz fbb3a7908a19f306823dbd51b417705c73f710a9a1fb1e34ba7aa67a3c966094
gettext gettext--1.0.sonoma.bottle.1.tar.gz e0072004be0db53c5f501d6ab2b78b9219067243f8989c40604720751dd6bdc4
BOTTLES
  seed_env HOMEBREW_NO_RELOCATE_BUILD_PREFIX=1 "$source_home/bin/homebrew/bin/brew" install "${bottles[@]}"
fi
"$source_home/bin/homebrew/opt/gettext/bin/gettext" --version
echo "$((SECONDS - start))" > "$artifact/scratch-seconds.txt"

"$prefix/bin/conda" list --prefix "$prefix" --no-pip --explicit --sha256 > "$artifact/explicit.txt"
extractor="$(dirname "$CONSTRUCTOR_EXE")/micromamba"
"$prefix/bin/python" -I -B - "$artifact" "$recipe" "$extractor" <<'PY'
import hashlib
import json
import os
import platform
import re
import shutil
import sys
from pathlib import Path
from conda.history import History

artifact, recipe, extractor = map(Path, sys.argv[1:])
prefix = Path(sys.prefix)
explicit = artifact / 'explicit.txt'
rows = [s for s in explicit.read_text().splitlines() if s and not s.startswith('#')]
subdir = {'arm64': 'osx-arm64', 'x86_64': 'osx-64'}[platform.machine()]
package = rf'https://conda\.anaconda\.org/conda-forge/(?:{subdir}|noarch)/[\w+.!-]+\.(?:conda|tar\.bz2)#[0-9a-f]{{64}}'
if rows[:1] != ['@EXPLICIT'] or len(rows) < 2 or not all(re.fullmatch(package, s) for s in rows[1:]):
    sys.exit('Expected a hashed explicit lock for the native platform and conda-forge.')

seed = json.loads((Path(os.environ['PINOKIOD_ROOT']) / 'system/pip_seed.json').read_text())
wheel = prefix.parent / seed['filename']
if hashlib.sha256(wheel.read_bytes()).hexdigest() != seed['sha256']:
    sys.exit('The cached pip seed does not match the published engine.')

shutil.copyfile(prefix / 'conda-meta/pinned', recipe / 'pinned')

# The explicit file fixes the payload. Conda history preserves the real top-level
# requests so users can install additional packages without freezing every dependency.
requested = History(str(prefix)).get_requested_specs_map()
if not requested:
    sys.exit('No requested packages found in the source history.')
# Include the extractor's notices as shipped by its conda-forge package. Its
# static dependencies have their own notices and nested directories.
record, = (extractor.parent.parent / 'conda-meta').glob('micromamba-[0-9]*.json')
licenses = Path(json.loads(record.read_text())['link']['source']) / 'info/licenses'
if not (licenses / 'mamba/LICENSE').is_file():
    sys.exit('Missing micromamba distribution licenses.')
extras = [{'pinned': 'conda-meta/pinned'}]
for notice in sorted(licenses.rglob('*')):
    if notice.is_file():
        extras.append({str(notice): 'share/licenses/bootstrap-extractor/' + str(notice.relative_to(licenses))})
config = {
    'name': 'Bootstrap', 'version': os.environ['PINOKIONET_VERSION'],
    'installer_type': 'sh', 'installer_filename': 'bootstrap.sh',
    'channels': ['conda-forge'], 'condarc': {'channels': ['conda-forge']},
    'environment_file': str(explicit), 'user_requested_specs': sorted(map(str, requested.values())),
    'extra_files': extras,
    'initialize_conda': False, 'register_envs': False,
}
(recipe / 'construct.yaml').write_text(json.dumps(config, indent=2) + '\n')
PY

HOME="$profile" CONDA_EXE="$prefix/bin/conda" "$CONSTRUCTOR_EXE" --conda-exe "$extractor" --output-dir "$artifact" "$recipe"
# Link the same pinned package archives at the capture prefix in a separate tree.
# The inventory keeps every difference, including files modified under Miniforge.
calibration="$PILOT_DIR/calibration"
mkdir -p "$calibration/bin"
HOME="$profile" CONDA_OFFLINE=true MAMBA_RELOCATE_PREFIX="$prefix" \
  /bin/bash "$artifact/bootstrap.sh" -b -p "$calibration/bin/miniforge" > "$PILOT_DIR/calibrate.log"
"$prefix/bin/python" -I -B scripts/home-image.py capture "$source_home" "$calibration" "$artifact" "$profile" "$PILOT_DIR/source-tmp"
cp scripts/home-image.py scripts/restore.cjs "$artifact/"
(cd "$artifact" && shasum -a 256 bootstrap.sh explicit.txt scratch-seconds.txt home.json.gz home.tar.gz home-image.py restore.cjs > SHA256SUMS)
