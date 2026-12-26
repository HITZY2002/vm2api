"""Build the isolated scoring directory from pinned offline inputs. No pip or network."""
from pathlib import Path, PurePosixPath
import hashlib
import json
import shutil
import sys
from zipfile import ZipFile

WHEEL = 'numpy-1.26.4-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl'
WHEEL_SHA = '666dbfb6ec68962c033a450943ded891bed2d54e6755e35e5835d63f4f6931d5'
SDK_SHA = '9e83d15cf4493f00154f0692df1215609c480161d689d35f5ddc680994462cbc'
FIXTURE_SHA = '25616cd32deb215bf5f59e967f8ffd79401549ee828ce0a07239d4f46c4de34c'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def stage(src, cache, out):
    here = src/'scripts/local_vm2/dubias'
    vendor = src/'web/vendor/dubias'
    sdk = sorted((here/'lmfpd').iterdir(), key=lambda p:p.name)
    wheel = cache/WHEEL
    fixture = (here/'reference.json').read_bytes()
    if (sha(wheel.read_bytes()) != WHEEL_SHA or sha(fixture) != FIXTURE_SHA or
        any(not p.is_file() or p.is_symlink() for p in sdk) or
        sha(b''.join(p.name.encode()+bytes([0])+hashlib.sha256(p.read_bytes()).digest()
                     for p in sdk)) != SDK_SHA):
        raise ValueError('Unexpected scoring input')
    out.mkdir(mode=0o755)
    (out/'lmfpd').mkdir()
    for p in sdk:
        shutil.copyfile(p, out/'lmfpd'/p.name)
    for p in (here/'worker.py', here/'LICENSE', vendor/'bank.json'):
        shutil.copyfile(p, out/p.name)
    samples = json.loads(fixture)['samples']
    (out/'selftest.json').write_bytes(json.dumps(samples, separators=(',', ':')).encode())
    with ZipFile(wheel) as z:
        for info in z.infolist():
            p = PurePosixPath(info.filename)
            if info.is_dir():
                continue
            if p.is_absolute() or '..' in p.parts or p.parts[0] not in ('numpy', 'numpy.libs', 'numpy-1.26.4.dist-info'):
                raise ValueError('Unexpected wheel member')
            if not p.name.startswith('LICENSE') and p.parts[0] != 'numpy.libs':
                if ('tests' in p.parts or p.suffix not in ('.py','.so') or
                    p.name.startswith(('_test', 'test_')) or
                    p.parts[1] in ('f2py','distutils','doc','_pyinstaller')):
                    continue
            target = out/p
            target.parent.mkdir(exist_ok=True, parents=True)
            with target.open('xb') as f:
                f.write(z.read(info))
    for p in [out, *out.rglob('*')]:
        p.chmod(0o755 if p.is_dir() else 0o644)
    files = {str(p.relative_to(out)):sha(p.read_bytes()) for p in out.rglob('*') if p.is_file()}
    print('Offline scorer:', len(files), sha(json.dumps(files,sort_keys=True).encode()))


if __name__ == '__main__':
    stage(Path.cwd(), Path(sys.argv[1]), Path(sys.argv[2]))
