"""Keep an isolated failing CI seed available to repeat packaging without reinstalling it."""
import io
import json
import os
from pathlib import Path
import stat
import sys
import tarfile

root = Path(os.environ['NATIVE_PROBE_ROOT'])
home = root / 'factory/home'
archive = root / 'seed-fixture.tar.gz'

def save():
    global home
    if not home.exists(): home = root/'factory/factory-unavailable'
    if json.loads((home/'key.json').read_text()) != {} or any((home/'api').iterdir()):
        raise ValueError('Only a fresh CI-managed home may be retained')
    manifest = []
    seen = {}
    with tarfile.open(archive, 'w:gz', compresslevel=1) as tar:
        def capture(folder):
            for p in sorted(folder.iterdir()):
                name = p.relative_to(home).as_posix()
                st = p.lstat()
                kind = st.st_mode
                dest = ''
                if getattr(st,'st_reparse_tag',0) == 0xA0000003:
                    which, dest = 'junction', os.readlink(p)
                elif stat.S_ISLNK(kind):
                    which, dest = 'symlink', os.readlink(p)
                elif p.is_dir():
                    which = 'dir'
                elif st.st_nlink > 1 and (st.st_dev,st.st_ino) in seen:
                    which, dest = 'hardlink', seen[(st.st_dev,st.st_ino)]
                else:
                    which='file'
                    if st.st_nlink > 1: seen[(st.st_dev,st.st_ino)] = name
                    member=tarfile.TarInfo(name)
                    member.size=st.st_size
                    with p.open('rb') as f: tar.addfile(member,f)
                manifest.append((name,which,dest,st.st_mode,st.st_mtime_ns,st.st_file_attributes))
                if which=='dir': capture(p)
        capture(home)
        encoded=json.dumps([str(root/'factory/home'),manifest]).encode()
        m=tarfile.TarInfo('fixture.json');m.size=len(encoded)
        tar.addfile(m,io.BytesIO(encoded))
    print('Retained Windows seed',len(manifest),'entries',archive.stat().st_size,'bytes',flush=True)

def load():
    import _winapi
    home.mkdir(parents=True,exist_ok=False)
    with tarfile.open(archive,'r|gz') as tar:
        for f in tar:
            p=home/f.name
            if f.name=='fixture.json':
                source,manifest=json.load(tar.extractfile(f))
                assert Path(source)==home
            else:
                assert not Path(f.name).is_absolute() and '..' not in Path(f.name).parts
                p.parent.mkdir(parents=True,exist_ok=True)
                import shutil
                with p.open('xb') as dst: shutil.copyfileobj(tar.extractfile(f),dst)
    for name,which,dest,mode,mtime,attrs in manifest:
        p=home/name
        if which=='dir': p.mkdir(exist_ok=True)
        elif which=='hardlink': os.link(home/dest,p)
        elif which=='junction': _winapi.CreateJunction(os.path.normpath(dest.removeprefix(chr(92)*2+'?'+chr(92))),str(p))
        elif which=='symlink': p.symlink_to(dest,target_is_directory=bool(attrs & stat.FILE_ATTRIBUTE_DIRECTORY))
    for name,which,dest,mode,mtime,attrs in reversed(manifest):
        p=home/name
        if which not in ('junction','symlink'): os.chmod(p,mode)
        os.utime(p,ns=(mtime,mtime),follow_symlinks=False)
    print('Restored Windows CI seed',len(manifest),'entries',flush=True)

if __name__=='__main__': {'save':save,'load':load}[sys.argv[1]]()
