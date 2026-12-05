"""Locate build paths in the bundled Homebrew files and update them at installation."""
import json
import marshal
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import types

MACH = (b'\xcf\xfa\xed\xfe', b'\xce\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf')


def replace(value, mapping):
    # Use a single pass: a user's chosen folder may itself contain a source string.
    if isinstance(value, bytes):
        mapping = {os.fsencode(k): os.fsencode(v) for k, v in mapping.items()}
    pattern = '|' if isinstance(value, str) else b'|'
    return re.sub(pattern.join(re.escape(k) for k in sorted(mapping, key=len, reverse=True)),
                  lambda match: mapping[match.group()], value)


def transform(value, mapping):
    if isinstance(value, types.CodeType):
        return value.replace(co_filename=replace(value.co_filename, mapping),
                             co_consts=transform(value.co_consts, mapping))
    if isinstance(value, (bytes, str)):
        return replace(value, mapping)
    if isinstance(value, (tuple, list, frozenset)):
        return type(value)(transform(v, mapping) for v in value)
    if isinstance(value, dict):
        return {transform(k, mapping): transform(v, mapping) for k, v in value.items()}
    return value


def rewrite(data, kind, mapping):
    if kind == 'pyc':
        code = marshal.loads(data[16:])
        return data[:16] + marshal.dumps(transform(code, mapping))
    if kind == 'msgpack':
        import msgpack
        value = msgpack.unpackb(data, raw=False, strict_map_key=False)
        return msgpack.packb(transform(value, mapping), use_bin_type=True)
    uris = {Path(old).as_uri(): Path(new).as_uri() for old, new in mapping.items()}
    if kind == 'json':
        mapping = {json.dumps(old)[1:-1]: json.dumps(new, ensure_ascii=False)[1:-1] for old, new in mapping.items()}
    return replace(data, {**mapping, **uris})


def relocate_macho(file, mapping):
    commands = subprocess.check_output(['/usr/bin/otool', '-l', file], text=True)
    args = []
    for block in commands.split('Load command '):
        cmd = re.search(r'^\s*cmd (LC_\S+)$', block, re.M)
        name = re.search(r'^\s*(?:name|path) (.*) \(offset \d+\)$', block, re.M)
        if not cmd or not name:
            continue
        old = name[1]
        new = replace(old, mapping)
        if old != new:
            if cmd[1] == 'LC_ID_DYLIB':
                args.extend(['-id', new])
            elif cmd[1] == 'LC_RPATH':
                args.extend(['-rpath', old, new])
            elif 'DYLIB' in cmd[1]:
                args.extend(['-change', old, new])
            else:
                raise ValueError(f'Unknown path-bearing load command {cmd[1]} in {file}')
    if not args:
        raise ValueError(f'Unrecognized Mach-O path in {file}')
    subprocess.run(['/usr/bin/install_name_tool', *args, file], check=True, stderr=subprocess.PIPE)
    subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', file], check=True, stderr=subprocess.PIPE)
    subprocess.run(['/usr/bin/codesign', '--verify', file], check=True, stderr=subprocess.PIPE)


def roots(home):
    return {'home': str(home), 'profile': str(Path.home()), 'engine': os.environ['PINOKIOD_ROOT'],
            'temp': os.path.normpath(os.environ.get('TMPDIR') or tempfile.gettempdir())}


def capture(brew, source, manifest):
    needles = [os.fsencode(value) for root in source.values() for value in (root, Path(root).as_uri())]
    changes = {}
    for folder, dirs, files in os.walk(brew):
        for name in sorted(dirs + files):
            file = Path(folder, name)
            if file.is_symlink():
                data = os.fsencode(os.readlink(file))
                kind = 'link'
            elif file.is_file():
                data = file.read_bytes()
                if not any(root in data for root in needles):
                    continue
                if data[:4] in MACH:
                    kind = 'macho'
                elif file.suffix in ('.pyc', '.msgpack', '.json'):
                    kind = file.suffix[1:]
                elif b'\0' not in data or file.is_relative_to(brew/'cache/tool-selection'):
                    kind = 'text'
                else:
                    raise ValueError(f'Unknown binary containing a build path: {file}')
            else:
                continue
            if kind != 'link' or any(root in data for root in needles):
                changes[file.relative_to(brew).as_posix()] = kind
    manifest.write_text(json.dumps({'roots': source, 'changes': changes}))


def restore(brew, dest, manifest):
    records = json.loads(manifest.read_bytes())
    mapping = {old: dest[key] for key, old in records['roots'].items()}
    for name, kind in records['changes'].items():
        file = brew/name
        if kind == 'link':
            target = replace(os.readlink(file), mapping)
            file.unlink()
            file.symlink_to(target)
            continue
        mode = stat.S_IMODE(file.stat().st_mode)
        file.chmod(mode | stat.S_IWUSR)
        try:
            if kind == 'macho':
                relocate_macho(file, mapping)
            else:
                file.write_bytes(rewrite(file.read_bytes(), kind, mapping))
        finally:
            file.chmod(mode)


if __name__ == '__main__':
    action, location, index = sys.argv[1:]
    home = Path(location).resolve()
    operation = {'capture': capture, 'restore': restore}[action]
    operation(home/'bin/homebrew', roots(home), Path(index))
