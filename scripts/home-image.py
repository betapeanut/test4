"""Build and restore the complete managed Pinokio home at its selected location."""
import base64
import ctypes
import gzip
import hashlib
import io
import json
import marshal
import platform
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


# Darwin exposes extended attributes through these libc calls, including on links.
MAC = sys.platform == 'darwin'
WIN = os.name == 'nt'
libc = ctypes.CDLL(None, use_errno=True) if MAC else None

def target_name():
    arch = {'x86_64': 'x64', 'amd64': 'x64', 'arm64': 'arm64', 'aarch64': 'arm64'}[platform.machine().lower()]
    return sys.platform + '-' + arch

def junction(st):
    return WIN and getattr(st, 'st_reparse_tag', 0) == 0xA0000003

def path_forms(mapping):
    result = dict(mapping)
    for old, new in mapping.items():
        if WIN:
            result[old.replace(chr(92), '/')] = new.replace(chr(92), '/')
            result[json.dumps(old)[1:-1]] = json.dumps(new, ensure_ascii=False)[1:-1]
        if os.path.isabs(old):
            result[Path(old).as_uri()] = Path(new).as_uri()
    return result

def package_files(root):
    files = {}
    for meta in (root / PREFIX / 'conda-meta').glob('*.json'):
        pkg = json.loads(meta.read_bytes())
        for row in pkg.get('paths_data', {}).get('paths', []):
            files[PREFIX + row['_path'].replace(chr(92), '/')] = (pkg.get('sha256'), row)
    return files

NOFOLLOW = 1


def attributes(file):
    if WIN:
        return {}, False
    if not MAC:
        return {key: base64.b64encode(os.getxattr(file, key, follow_symlinks=False)).decode('ascii')
                for key in os.listxattr(file, follow_symlinks=False)}, False
    path = os.fsencode(file)
    size = libc.listxattr(path, None, 0, NOFOLLOW)
    if size < 0:
        raise OSError(ctypes.get_errno(), str(file))
    buf = ctypes.create_string_buffer(size)
    if libc.listxattr(path, buf, size, NOFOLLOW) != size:
        raise OSError(f'Could not read attributes: {file}')
    result = {}
    signed = False
    for key in filter(None, buf.raw.split(b'\0')):
        if key == b'com.apple.provenance':
            continue  # Assigned by macOS on the receiving machine.
        if key.startswith(b'com.apple.cs.'):
            signed = True  # The signed bytes can change when a prefix is linked.
            continue
        length = libc.getxattr(path, key, None, 0, 0, NOFOLLOW)
        if length < 0:
            raise OSError(ctypes.get_errno(), str(file))
        value = ctypes.create_string_buffer(length)
        if libc.getxattr(path, key, value, length, 0, NOFOLLOW) != length:
            raise OSError(f'Could not read {key!r}: {file}')
        result[os.fsdecode(key)] = base64.b64encode(value.raw).decode('ascii')
    return result, signed


def digest(data):
    return hashlib.sha256(data).hexdigest()


def tree(root):
    for folder, dirs, files in os.walk(root):
        names = sorted(dirs + files)
        dirs[:] = sorted(n for n in dirs if not junction(Path(folder, n).lstat()))
        for name in names:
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
    if WIN:
        mapping = path_forms(mapping)
    if kind == 'utf16':
        return replace(data.decode('utf-16-le'), mapping).encode('utf-16-le')
    if kind == 'launcher':
        from conda.core.portability import replace_pyzzer_entry_point_shebang
        for old, new in mapping.items():
            data = replace_pyzzer_entry_point_shebang(data, old.encode(), new)
        return data
    if kind == 'pyc':
        code = marshal.loads(data[16:])
        return data[:16] + marshal.dumps(transform(code, mapping))
    if kind == 'msgpack':
        import msgpack
        value = msgpack.unpackb(data, raw=False, strict_map_key=False)
        return msgpack.packb(transform(value, mapping), use_bin_type=True)
    if WIN:
        return replace(data, mapping)
    uris = {Path(old).as_uri(): Path(new).as_uri() for old, new in mapping.items()}
    if kind == 'json':
        mapping = {json.dumps(old)[1:-1]: json.dumps(new, ensure_ascii=False)[1:-1] for old, new in mapping.items()}
    rewritten = replace(data, {**mapping, **uris})
    # Re-link long wheel entry points the same way pip creates them on POSIX.
    # Kernel shebang parsing has a shorter limit than Conda binary prefix slots.
    if sys.platform == 'linux' and kind == 'text' and rewritten.startswith(b'#!'):
        first, sep, body = rewritten.partition(b'\n')
        interp = re.fullmatch(rb'#!(/[^\s]+/python(?:[0-9]+(?:\.[0-9]+)*)?)([^\r\n]*)', first)
        if interp and len(first) + len(sep) > 127:
            import shlex
            from pip._vendor.distlib.scripts import ScriptMaker
            executable = os.fsencode(shlex.quote(os.fsdecode(interp[1])))
            rewritten = ScriptMaker(None, None)._build_shebang(executable, interp[2]) + body
    return rewritten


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


def relocate_uv_launcher(file, mapping):
    # uv 0.13 stores its interpreter and zipped entry point as named Windows resources.
    import zipfile
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    handle, wide, word, dword = ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_ushort, ctypes.c_uint32
    def api(name, result, *args):
        fn = getattr(k, name)
        fn.restype, fn.argtypes = result, args
        return fn
    def need(value):
        if not value: raise ctypes.WinError(ctypes.get_last_error())
        return value
    mod = need(api('LoadLibraryExW', handle, wide, handle, dword)(str(file), None, 2))
    changes = {}
    originals = {}
    forms = path_forms(mapping)
    try:
        for field in ('UV_PYTHON_PATH', 'UV_SCRIPT_DATA'):
            res = api('FindResourceW', handle, handle, wide, handle)(mod, field, 10)
            if not res and field == 'UV_SCRIPT_DATA': continue
            need(res)
            size = api('SizeofResource', dword, handle, handle)(mod, res)
            data = need(api('LoadResource', handle, handle, handle)(mod, res))
            value = ctypes.string_at(need(api('LockResource', handle, handle)(data)), size)
            originals[field] = value
            if field == 'UV_PYTHON_PATH':
                changes[field] = replace(value.decode('utf8'), forms).encode('utf8')
            else:
                result = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(value)) as src, zipfile.ZipFile(result, 'w') as dst:
                    for item in src.infolist():
                        entry = src.read(item)
                        if item.filename == '__main__.py':
                            entry = replace(entry.decode('utf8'), forms).encode('utf8')
                        dst.writestr(item, entry)
                changes[field] = result.getvalue()
    finally:
        need(api('FreeLibrary', ctypes.c_int, handle)(mod))
    # uv's producer puts these resources in a separate .pedata section.
    # Windows can move its resource directory while retaining the old section.
    # Clear the two old values first, including the ZIP that Python might open
    # by scanning from the end of the executable. Keep every other resource.
    image = file.read_bytes()
    for value in sorted(originals.values(), key=len, reverse=True):
        if not value or image.count(value) != 1:
            raise ValueError(f'Cannot identify the uv resource in {file}')
        image = image.replace(value, bytes(len(value)), 1)
    file.write_bytes(image)
    h = need(api('BeginUpdateResourceW', handle, wide, ctypes.c_int)(str(file), 0))
    end = api('EndUpdateResourceW', ctypes.c_int, handle, ctypes.c_int)
    try:
        for field, value in changes.items():
            buf = ctypes.create_string_buffer(value)
            need(api('UpdateResourceW', ctypes.c_int, handle, handle, wide, word, handle, dword)(h, 10, field, 0, buf, len(value)))
    except BaseException:
        end(h, 1)
        raise
    need(end(h, 0))
    if 'UV_SCRIPT_DATA' in changes:
        with zipfile.ZipFile(file) as launcher, zipfile.ZipFile(io.BytesIO(changes['UV_SCRIPT_DATA'])) as expected:
            if launcher.read('__main__.py') != expected.read('__main__.py'):
                raise ValueError(f'Python cannot read the relocated uv script in {file}')


def capture(home, artifact, roots):
    if json.loads((home / 'key.json').read_bytes()) != {} or any((home / 'api').iterdir()):
        raise ValueError('Expected an isolated, unused seed home')
    forms = path_forms({v: v for v in roots.values()})
    byte_roots = [os.fsencode(p) for p in forms]
    wide_roots = [p.encode('utf-16-le') for p in forms] if WIN else []
    packages = package_files(home)
    records, inodes, blobs = {}, {}, set()
    with tarfile.open(artifact / OVERLAY, 'w:gz', compresslevel=3) as archive:
        for name, p in tree(home):
            st = p.lstat()
            kind = 'junction' if junction(st) else KINDS[stat.S_IFMT(st.st_mode)]
            entry = records[name] = {'type': kind, 'mode': stat.S_IMODE(st.st_mode),
                                     'mtime': st.st_mtime_ns}
            attrs, signed = attributes(p)
            if attrs:
                if any(root in base64.b64decode(v) for v in attrs.values() for root in byte_roots):
                    raise ValueError(f'Build path in extended attribute: {name}')
                entry['attributes'] = attrs
            if signed: entry['signed'] = True
            if kind in ('link', 'junction'):
                entry['to'] = os.readlink(p)
                if WIN: entry['directory'] = bool(st.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY)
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
            has_wide = any(root in data for root in wide_roots)
            has_paths = has_wide or any(root in data for root in byte_roots)
            origin, row = packages.get(name, (None, {}))
            if WIN and name == PREFIX + 'Library/etc/pki/ca-trust/extracted/java/cacerts':
                # The installer regenerates this store. Keep the copy from the stock seed.
                origin = None
            # The Windows Constructor backend installs at the staging path.
            # Keep prefix-dependent files in the overlay so they use the final path.
            if origin and not (WIN and has_paths) and not name.endswith('.pyc') and sha in (row.get('sha256'), row.get('sha256_in_prefix')):
                entry['content'] = 'package'
                entry['package'] = origin
                entry['file_hash'] = row.get('sha256')
                continue
            content = 'blob'
            if has_paths:
                if name.endswith('.pyc'):
                    content = 'pyc'
                elif name.endswith('.msgpack'):
                    content = 'msgpack'
                elif MAC and data[:4] in MACH:
                    content = 'macho'
                elif WIN and data.startswith(b'MZ') and 'UV_PYTHON_PATH'.encode('utf-16-le') in data:
                    content = 'uv-launcher'
                elif WIN and data.startswith(b'MZ') and b'PK\x05\x06' in data and b'#!' in data:
                    content = 'launcher'
                elif has_wide and data.startswith((b'\xff\xfe', b'\xfe\xff')):
                    content = 'utf16'
                elif b'\x00' not in data or name.startswith('bin/homebrew/cache/tool-selection/'):
                    content = 'json' if name.endswith('.json') else 'text'
                else:
                    raise ValueError(f'Unrecognized binary containing a build path: {name}')
            entry['content'] = content
            if sha not in blobs:
                info = tarfile.TarInfo(sha)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
                blobs.add(sha)
    manifest = {'format': 2, 'platform': target_name(), 'roots': roots,
                'engine': json.loads((Path(roots['engine']) / 'package.json').read_bytes())['version'],
                'release': os.environ['PINOKIONET_VERSION'], 'entries': records}
    with gzip.open(artifact / MANIFEST, 'wt') as out:
        json.dump(manifest, out, separators=(',', ':'))
    print(f'Captured {len(records)} entries from {home}', flush=True)


def remove(p):
    try:
        st = p.lstat()
    except FileNotFoundError:
        return
    mode = st.st_mode
    if junction(st):
        os.rmdir(p)
    elif stat.S_ISDIR(mode):
        shutil.rmtree(p)
    else:
        if WIN and stat.S_ISREG(mode) and not mode & stat.S_IWRITE:
            p.chmod(mode | stat.S_IWRITE)
        p.unlink()


def windows_link_time(file, ns):
    # Python 3.10 on Windows cannot use os.utime(..., follow_symlinks=False).
    # Open the junction itself; its final target is intentionally still absent.
    from ctypes import wintypes as w
    dll = ctypes.WinDLL('kernel32', use_last_error=True)
    dll.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    dll.CreateFileW.restype = w.HANDLE
    dll.SetFileTime.argtypes = (w.HANDLE,) + (ctypes.POINTER(w.FILETIME),) * 3
    dll.CloseHandle.argtypes = (w.HANDLE,)
    handle = dll.CreateFileW(str(file), 0x100, 7, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    ticks = ns // 100 + 116444736000000000
    stamp = ctypes.byref(w.FILETIME(ticks & 0xffffffff, ticks >> 32))
    try:
        if not dll.SetFileTime(handle, None, stamp, stamp):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        dll.CloseHandle(handle)


def manifest_at(artifact):
    with gzip.open(artifact / MANIFEST, 'rt') as src:
        return json.load(src)


def assemble(stage, final, artifact):
    manifest = manifest_at(artifact)
    if manifest['format'] != 2 or manifest['platform'] != target_name():
        raise ValueError('Unsupported home image')
    # Node can read Electron's app.asar. An external Python process cannot.
    if os.environ['PINOKIOD_VERSION'] != manifest['engine']:
        raise ValueError('This home was built for a different pinokiod version')
    dest = {'home': str(final), 'profile': str(Path.home()), 'engine': os.environ['PINOKIOD_ROOT'],
            'temp': os.path.normpath(os.environ.get('TMPDIR') or tempfile.gettempdir())}
    mapping = {old: dest[key] for key, old in manifest['roots'].items()}
    forms = path_forms(mapping)
    old_roots = [p for p, new in forms.items() if p != new and not any(p in v for v in forms.values())]
    if stage != final:
        old_roots.extend(path_forms({str(stage):str(final)}))
    stale = [os.fsencode(p) for p in old_roots] + ([p.encode('utf-16-le') for p in old_roots] if WIN else [])
    if WIN:
        # The temporary directory makes paths longer than the user's final
        # installation. Use extended Win32 paths for private filesystem I/O,
        # even when the machine's long-path policy is off.
        namespace = "\\\\?\\"
        name = str(stage)
        if not name.startswith(namespace):
            if name.startswith("\\\\"):
                name = "UNC\\" + name[2:]
            stage = Path(namespace + name)
    installed = {} if WIN else package_files(stage)
    records = manifest['entries']
    if WIN:
        print('Preparing the installed files…', flush=True)
    # Assemble authenticated overlay bytes straight into the staging tree. A
    # separate blob directory would write and reopen tens of thousands of files.
    for name, p in reversed(list(tree(stage))):
        if name not in records:
            remove(p)
    overlays = {}
    hashes = {}
    for name, entry in records.items():
        p = stage / name
        if entry['type'] == 'dir':
            if p.is_symlink() or (p.exists() and not p.is_dir()):
                remove(p)
            p.mkdir(exist_ok=True)
        elif entry['type'] == 'file':
            if entry['content'] != 'package':
                overlays.setdefault(entry['sha'], []).append(name)
                continue
            if WIN:
                # Constructor can record a different owner for a shared Windows
                # file. These files must match the stock bytes in the final walk.
                hashes[name] = entry['sha']
                continue
            origin, row = installed.get(name, (None, {}))
            if origin != entry['package'] or row.get('sha256') != entry['file_hash']:
                raise ValueError(f'Different upstream package or file for {name}')
            if p.is_symlink() or not p.is_file():
                raise ValueError(f'Missing Constructor file: {name}')
            data = p.read_bytes()
            hashes[name] = digest(data)
            if hashes[name] not in (entry['sha'], row.get('sha256_in_prefix')):
                raise ValueError(f'Installed package hash mismatch: {name}')
            if any(root in data for root in stale):
                raise ValueError(f'Build path remains in {name}')
    if WIN:
        print('Applying the selected folder paths…', flush=True)
    with tarfile.open(artifact / OVERLAY, 'r|gz') as archive:
        for item in archive:
            if not item.isfile() or item.name not in overlays:
                raise ValueError('Unexpected overlay entry')
            source = archive.extractfile(item).read()
            if digest(source) != item.name:
                raise ValueError(f'Overlay checksum mismatch: {item.name}')
            for name in overlays.pop(item.name):
                p = stage / name
                entry = records[name]
                kind = entry['content']
                data = rewrite(source, kind, mapping) if kind in ('text', 'json', 'pyc', 'msgpack', 'launcher', 'utf16') else source
                try:
                    remove(p)
                except PermissionError:
                    # A DLL loaded by the staged interpreter cannot be unlinked.
                    # It can be kept if it already contains the expected bytes.
                    if not WIN or kind != 'blob' or p.is_symlink() or p.read_bytes() != data:
                        raise
                else:
                    p.write_bytes(data)
                if kind == 'uv-launcher':
                    relocate_uv_launcher(p, mapping)
                    data = p.read_bytes()
                if kind == 'macho':
                    relocate_macho(p, mapping)
                    data = p.read_bytes()
                if any(root in data for root in stale):
                    raise ValueError(f'Build path remains in {name}')
                hashes[name] = item.name if kind == 'blob' else digest(data)
    if overlays:
        raise ValueError('Incomplete home overlay')
    if WIN:
        print('Restoring file links and metadata…', flush=True)
    deferred_links = {}
    for name, entry in records.items():
        p = stage / name
        if entry['type'] in ('link', 'junction'):
            remove(p)
            target = replace(entry['to'], path_forms(mapping) if WIN else mapping)
            if entry['type'] == 'junction':
                # Pinokio makes this link with Node. Its final target becomes
                # visible only at commit time, after the staged bin is renamed.
                node = stage / PREFIX / 'node.exe'
                create = "require('node:fs').symlinkSync(process.argv[1], process.argv[2], 'junction')"
                subprocess.run([node, '-e', create, '--', target, str(p)], check=True)
            else:
                p.symlink_to(target, target_is_directory=entry.get('directory', False))
        elif entry['type'] == 'hardlink':
            original = stage / entry['to']
            # Reuse package-cache hard links, including DLLs loaded by Python.
            if not p.is_symlink() and p.is_file() and p.samefile(original):
                continue
            try:
                remove(p)
            except PermissionError:
                if not WIN or p.is_symlink() or not p.is_file():
                    raise
                deferred_links[name] = entry['to']
                continue
            os.link(original, p)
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
        if entry['type'] == 'hardlink':
            continue  # Its canonical entry shares the same mode, timestamps and attributes.
        for key, encoded in entry.get('attributes', {}).items():
            data = base64.b64decode(encoded)
            if not MAC:
                os.setxattr(p, key, data, follow_symlinks=False)
            elif libc.setxattr(os.fsencode(p), os.fsencode(key), data, len(data), 0, NOFOLLOW) != 0:
                raise OSError(ctypes.get_errno(), str(p))
        if entry.get('signed'):
            check = ['/usr/bin/codesign', '--verify', p]
            if subprocess.run(check, stderr=subprocess.DEVNULL).returncode:
                subprocess.run(['/usr/bin/codesign', '-s', '-', '-f', p], check=True, stderr=subprocess.PIPE)
                subprocess.run(check, check=True, stderr=subprocess.PIPE)
        timestamps = (entry['mtime'], entry['mtime'])
        if MAC:
            if entry['type'] == 'dir' and entry['mode'] & stat.S_ISGID and p.lstat().st_gid not in {*os.getgroups(), os.getegid()}:
                os.chown(p, -1, os.getegid(), follow_symlinks=False)
            # macOS sandbox-exec masks setgid on chmod(), even for our own
            # group. lchmod preserves the Conda cache mode inside the sandbox.
            os.chmod(p, entry['mode'], follow_symlinks=False)
            os.utime(p, ns=timestamps, follow_symlinks=False)
        elif entry['type'] not in ('link', 'junction'):
            os.utime(p, ns=timestamps)
            os.chmod(p, entry['mode'])
        elif WIN:
            windows_link_time(p, entry['mtime'])
        else:
            # On Linux link permissions are ordinarily fixed at 0777.
            if stat.S_IMODE(p.lstat().st_mode) != entry['mode']:
                os.chmod(p, entry['mode'], follow_symlinks=False)
            os.utime(p, ns=timestamps, follow_symlinks=False)
    # Reopen the finished filesystem independently of the write operations.
    if WIN:
        print(f'Verifying {len(records)} installed entries…', flush=True)
    seen = set()
    file_inodes = set()
    for name, p in tree(stage):
        entry = records[name]
        seen.add(name)
        st = p.lstat()
        kind = entry['type']
        actual = 'junction' if junction(st) else KINDS[stat.S_IFMT(st.st_mode)]
        if actual != ('file' if kind == 'hardlink' else kind) or (name not in deferred_links and stat.S_IMODE(st.st_mode) != entry['mode']):
            raise ValueError(f'{name}: expected {kind} mode {entry["mode"]:o}, found {actual} mode {stat.S_IMODE(st.st_mode):o}')
        if kind == 'file' and st.st_nlink > 1:
            inode = (st.st_dev, st.st_ino)
            if inode in file_inodes:
                raise ValueError(f'Unexpected hard link: {name}')
            file_inodes.add(inode)
        if entry.get('attributes') and attributes(p)[0] != entry['attributes']:
            raise ValueError(f'Wrong extended attributes: {name}')
        if kind in ('link','junction') and os.path.normcase(os.readlink(p)) != os.path.normcase(replace(entry['to'], path_forms(mapping) if WIN else mapping)):
            raise ValueError(f'Wrong link: {name}')
        if kind == 'hardlink' and name not in deferred_links and not p.samefile(stage / entry['to']):
            raise ValueError(f'Wrong hard link: {name}')
        if kind == 'file' and digest(p.read_bytes()) != hashes[name]:
            raise ValueError(f'File changed during restore: {name}')
    if seen != records.keys():
        raise ValueError(f'Missing entries: {list(records.keys() - seen)[:10]}')
    if deferred_links:
        (stage.parent / 'deferred-links.json').write_text(json.dumps(deferred_links))
        print(f'Checked {len(seen)} home entries. Finishing {len(deferred_links)} links after Python exits.', flush=True)
    else:
        print(f'Verified all {len(seen)} home entries', flush=True)


if __name__ == '__main__':
    action, *args = sys.argv[1:]
    if action == 'capture':
        home, artifact, profile, temp = map(Path, args)
        capture(home, artifact, {'home': str(home), 'profile': str(profile),
                'engine': os.environ['PINOKIOD_ROOT'], 'temp': str(temp)})
    elif action == 'assemble':
        assemble(*map(Path, args))
    else:
        raise SystemExit('Unknown home image operation')
