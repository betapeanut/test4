"""Build and restore a complete macOS Pinokio home relative to its selected location."""
import gzip
import hashlib
import io
import json
import marshal
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import types
from pathlib import Path

PREFIX = 'bin/miniforge/'
MANIFEST = 'home.json.gz'
OVERLAY = 'home.tar.gz'
MACH = (b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe')
KINDS = {stat.S_IFREG: 'file', stat.S_IFDIR: 'dir', stat.S_IFLNK: 'link'}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def tree(root):
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(dirs + files):
            p = Path(folder, name)
            yield p.relative_to(root).as_posix(), p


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


def native_fingerprint(file, data, home):
    # Native prefix slots retain their byte width. Normalize each C string and
    # its padding, leaving the rest of the file byte-for-byte comparable to seed.
    if data[:4] in MACH:
        subprocess.run(['/usr/bin/codesign', '--verify', file], check=True, stderr=subprocess.PIPE)
        with tempfile.TemporaryDirectory() as scratch:
            unsigned = Path(scratch, 'binary')
            unsigned.write_bytes(data)
            # Both linkers produce valid signatures. Re-sign a temporary copy with
            # the same identifier to normalize __LINKEDIT's page-aligned reservation.
            for args in (['--remove-signature'], ['-s', '-', '-i', 'pinokio.bootstrap', '--timestamp=none'],
                         ['--remove-signature']):
                subprocess.run(['/usr/bin/codesign', *args, unsigned], check=True, stderr=subprocess.PIPE)
            data = unsigned.read_bytes()
    prefix = os.fsencode(home)
    def normalize(match):
        raw = match[0].rstrip(b'\0').replace(prefix, b'@')
        return raw.ljust(len(match[0]), b'\0')
    return digest(re.sub(re.escape(prefix) + b'[^\0]*\0+', normalize, data))


def prefix_hashes(root):
    result = {}
    for record in (root / PREFIX / 'conda-meta').glob('*.json'):
        for entry in json.loads(record.read_bytes()).get('paths_data', {}).get('paths', []):
            if entry.get('sha256_in_prefix'):
                result[PREFIX + entry['_path']] = entry['sha256_in_prefix']
    return result


def capture(home, calibration, artifact, roots):
    if json.loads((home / 'key.json').read_bytes()) != {} or any((home / 'api').iterdir()):
        raise ValueError('Expected an isolated, unused seed home')
    byte_roots = [os.fsencode(p) for p in roots.values()]
    records, inodes, blobs = {}, {}, set()
    native = prefix_hashes(home)
    with tarfile.open(artifact / OVERLAY, 'w:gz', compresslevel=3) as archive:
        for name, p in tree(home):
            st = p.lstat()
            kind = KINDS[stat.S_IFMT(st.st_mode)]
            entry = records[name] = {'type': kind, 'mode': stat.S_IMODE(st.st_mode),
                                     'mtime': st.st_mtime_ns}
            if kind == 'link':
                entry['to'] = os.readlink(p)
            if kind != 'file':
                continue
            key = st.st_dev, st.st_ino
            if st.st_nlink > 1 and key in inodes:
                entry.update(type='hardlink', to=inodes[key])
                continue
            if st.st_nlink > 1:
                inodes[key] = name
            data = p.read_bytes()
            sha = entry['sha'] = digest(data)
            has_paths = any(root in data for root in byte_roots)
            baseline = calibration / name
            if name.startswith(PREFIX) and not name.endswith('.pyc') and not baseline.is_symlink() and baseline.is_file():
                calibrated = baseline.read_bytes()
                # Conda and micromamba use different ad-hoc signatures for the same
                # linked Mach-O. Accept this only for an unmodified, recorded package file.
                if not has_paths and calibrated == data:
                    entry['content'] = 'native'
                    continue
                if b'\0' in data and has_paths and (calibrated == data or
                        (data[:4] in MACH and native.get(name) == sha and os.fsencode(home) in calibrated)):
                    entry['content'] = 'native-prefix'
                    entry['fingerprint'] = native_fingerprint(p, data, home)
                    continue
            content = 'blob'
            if has_paths:
                if name.endswith('.pyc'):
                    content = 'pyc'
                elif name.endswith('.msgpack'):
                    content = 'msgpack'
                elif data[:4] in MACH:
                    content = 'macho'
                elif b'\x00' not in data or name.startswith('bin/homebrew/cache/tool-selection/'):
                    content = 'text'
                else:
                    raise ValueError(f'Unrecognized binary containing a build path: {name}')
            entry['content'] = content
            if sha not in blobs:
                info = tarfile.TarInfo(sha)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
                blobs.add(sha)
    manifest = {'format': 1, 'platform': 'darwin-arm64', 'roots': roots,
                'engine': json.loads((Path(roots['engine']) / 'package.json').read_bytes())['version'],
                'release': os.environ['PINOKIONET_VERSION'], 'entries': records}
    with gzip.open(artifact / MANIFEST, 'wt') as out:
        json.dump(manifest, out, separators=(',', ':'))
    print(f'Captured {len(records)} entries from {home}', flush=True)


def remove(p):
    if p.is_symlink() or not p.is_dir():
        p.unlink(missing_ok=True)
    else:
        shutil.rmtree(p)


def manifest_at(artifact):
    with gzip.open(artifact / MANIFEST, 'rt') as src:
        return json.load(src)


def assemble(stage, final, artifact, work):
    manifest = manifest_at(artifact)
    if manifest['format'] != 1 or manifest['platform'] != 'darwin-arm64':
        raise ValueError('Unsupported home image')
    dest = {'home': str(final), 'profile': str(Path.home()), 'engine': os.environ['PINOKIOD_ROOT'],
            'temp': os.environ.get('TMPDIR', '/tmp').rstrip('/')}
    mapping = {old: dest[key] for key, old in manifest['roots'].items()}
    stale = [os.fsencode(p) for p, new in mapping.items() if p != new and not any(p in v for v in dest.values())]
    records = manifest['entries']
    blobs = work / 'blobs'
    blobs.mkdir()
    with tarfile.open(artifact / OVERLAY, 'r|gz') as archive:
        for item in archive:
            if not item.isfile() or not re.fullmatch('[a-f0-9]{64}', item.name):
                raise ValueError('Invalid overlay entry')
            with (blobs / item.name).open('xb') as out:
                shutil.copyfileobj(archive.extractfile(item), out)
    # Remove Constructor-only files and materialize precisely the captured home.
    for name, p in reversed(list(tree(stage))):
        if name not in records:
            remove(p)
    hashes = {}
    for name, entry in records.items():
        p = stage / name
        kind = entry['type']
        if kind == 'dir':
            if p.is_symlink() or (p.exists() and not p.is_dir()):
                remove(p)
            p.mkdir(exist_ok=True)
        elif kind == 'link':
            remove(p)
            p.symlink_to(replace(entry['to'], mapping))
        elif kind == 'hardlink':
            remove(p)
            os.link(stage / entry['to'], p)
        else:
            content = entry['content']
            if content in ('native', 'native-prefix'):
                if p.is_symlink() or not p.is_file():
                    raise ValueError(f'Missing Constructor file: {name}')
                data = p.read_bytes()
                if content == 'native' and digest(data) != entry['sha']:
                    raise ValueError(f'Constructor content mismatch: {name}')
                if content == 'native-prefix' and (os.fsencode(final) not in data or
                        native_fingerprint(p, data, final) != entry['fingerprint']):
                    raise ValueError(f'Linked bytes differ from the captured package: {name}')
            else:
                data = (blobs / entry['sha']).read_bytes()
                if digest(data) != entry['sha']:
                    raise ValueError(f'Overlay checksum mismatch: {name}')
                remove(p)
                if content in ('text', 'pyc', 'msgpack'):
                    data = rewrite(data, content, mapping)
                p.write_bytes(data)
                if content == 'macho':
                    relocate_macho(p, mapping)
                    data = p.read_bytes()
            if any(root in data for root in stale):
                raise ValueError(f'Build path remains in {name}')
            hashes[name] = digest(data)
    # A package record's installed-file hash refers to bytes at the destination.
    for p in (stage / PREFIX / 'conda-meta').glob('*.json'):
        record = json.loads(p.read_bytes())
        changed = False
        for row in record.get('paths_data', {}).get('paths', []):
            name = PREFIX + row['_path']
            entry = records.get(name, {})
            if entry.get('type') == 'hardlink':
                name = entry['to']
                entry = records[name]
            if row.get('sha256_in_prefix') == entry.get('sha') and name in hashes and row['sha256_in_prefix'] != hashes[name]:
                row['sha256_in_prefix'] = hashes[name]
                changed = True
        if changed:
            p.write_text(json.dumps(record, indent=2) + '\n')
            hashes[p.relative_to(stage).as_posix()] = digest(p.read_bytes())
    for name, entry in reversed(list(records.items())):
        p = stage / name
        os.chmod(p, entry['mode'], follow_symlinks=False)
        os.utime(p, ns=(entry['mtime'], entry['mtime']), follow_symlinks=False)
    # Reopen the finished filesystem independently of the write operations.
    seen = set()
    for name, p in tree(stage):
        entry = records[name]
        seen.add(name)
        st = p.lstat()
        kind = entry['type']
        if KINDS[stat.S_IFMT(st.st_mode)] != ('file' if kind == 'hardlink' else kind) or stat.S_IMODE(st.st_mode) != entry['mode']:
            raise ValueError(f'Wrong file type or permissions: {name}')
        if kind == 'link' and os.readlink(p) != replace(entry['to'], mapping):
            raise ValueError(f'Wrong link: {name}')
        if kind == 'hardlink' and not p.samefile(stage / entry['to']):
            raise ValueError(f'Wrong hard link: {name}')
        if kind == 'file' and digest(p.read_bytes()) != hashes[name]:
            raise ValueError(f'File changed during restore: {name}')
    if seen != records.keys():
        raise ValueError(f'Missing entries: {list(records.keys() - seen)[:10]}')
    print(f'Verified all {len(seen)} home entries', flush=True)


if __name__ == '__main__':
    action, *args = sys.argv[1:]
    if action == 'capture':
        home, calibration, artifact, profile, temp = map(Path, args)
        capture(home, calibration, artifact, {'home': str(home), 'profile': str(profile),
                'engine': os.environ['PINOKIOD_ROOT'], 'temp': str(temp)})
    elif action == 'assemble':
        assemble(*map(Path, args))
    else:
        raise SystemExit('Unknown home image operation')
