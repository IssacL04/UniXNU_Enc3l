#!/usr/bin/env python3
"""Build read-only UFS and its existing root-binding helper with the kernel ABI."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import uuid
from kernel_target import KERNEL_CONFIG, OBJ_SUBDIR, TRIPLE, check_object


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root-windows', action='store_true')
    parser.add_argument('--component', choices=('NativeUfs', 'NativeVirtioBlock', 'NativeRamBlock'), default='NativeUfs')
    parser.add_argument('--donor-storage', action='store_true', help='register the native UFS window under the Darwin 24 fileset storage family')
    args = parser.parse_args()
    if args.component != 'NativeUfs' and not args.root_windows:
        parser.error('The root-binding helper requires --root-windows')
    root = Path(__file__).resolve().parents[1]
    compile_command = runpy.run_path(str(root / 'scripts/build-arm-platform.py'))['compile_command']
    recipe = root / 'build/xnu/ios-obj' / OBJ_SUBDIR / 'iokit' / KERNEL_CONFIG / 'IOPlatformExpert.cpo.json'
    record = json.loads(recipe.read_text().strip().rstrip(','))
    output = root / {'NativeUfs': 'build/native-ufs', 'NativeVirtioBlock': 'build/native-virtio-block',
                     'NativeRamBlock': 'build/native-ram-block'}[args.component]
    output.mkdir(parents=True, exist_ok=True)
    obj = output / (args.component + '.o')
    command = compile_command(record, root / 'drivers' / args.component / (args.component + '.cpp'), obj)
    if args.donor_storage:
        if args.component != 'NativeUfs' or not args.root_windows or TRIPLE != 'arm64e-apple-ios18.0':
            parser.error('--donor-storage requires Darwin 24 NativeUfs root windows')
        command += ['-DPAGANI_UFS_DONOR_STORAGE=1', '-DNATIVE_VERIFIED_POLICY_HANDOFF=1']
    # Read-only but for the diagnostic log: NATIVE_UFS_LOG_WRITES=1 lets the log window of the unixnu partition (sheng-log=1) open and
    # its WRITE(10) and SYNCHRONIZE CACHE(10) pass; every other write command, and the Data store's window, stay refused.
    log_writes = os.environ.get('XNU_NATIVE_UFS_LOG_WRITES', '1')
    if log_writes not in ('0', '1'):
        parser.error('XNU_NATIVE_UFS_LOG_WRITES must be 0 or 1')
    command += ['-DNATIVE_UFS_SM8750=1', '-DUFS_ROOT_PARTITION=\"unixnu\"', '-DNATIVE_UFS_READ_ONLY=1', f'-DNATIVE_UFS_LOG_WRITES={log_writes}',
                '-Wno-unused-function']
    if args.root_windows:
        if args.component == 'NativeUfs' and TRIPLE == 'arm64e-apple-ios18.0':
            identities = []
            for role in ('OS', 'SYSTEMOS'):
                variable = 'UNIXNU_ROOT_' + role + '_UUID'
                try:
                    identity = uuid.UUID(os.environ.get(variable, ''))
                except ValueError:
                    parser.error(f'{variable} must contain the selected volume UUID')
                identities.append(identity)
                values = ','.join(str(byte) for byte in identity.bytes)
                command.append(f'-DUFS_ROOT_{role}_UUID={{{values}}}')
            if identities[0] == identities[1]:
                parser.error('OS and SystemOS require distinct volume UUIDs')
        progress = os.environ.get('XNU_BOOT_PROGRESS', '0')
        if progress not in ('0', '1'):
            parser.error('XNU_BOOT_PROGRESS must be 0 or 1')
        command += ['-I', str(root / 'build/storage-abi/include'),
                    '-I', str(root / 'kits/PaganiVerifiedRoot/include'), '-I', str(root / 'kits'),
                    '-I', str(root / 'drivers/NativeVirtioBlock'),
                    '-DNATIVE_VERIFIED_BLOCK=1', '-DNATIVE_VERIFIED_BLOCK_MULTI_POLICY=1',
                    f'-DXNU_BOOT_PROGRESS={progress}', '-mgeneral-regs-only']
    else:
        command += ['-DNATIVE_UFS_PROBE_ONLY=1']
    subprocess.run(command, cwd=record['directory'], check=True)
    check_object(obj.read_bytes(), args.component)
    symbols = subprocess.check_output(['xcrun', 'nm', '-u', obj], text=True)
    if not args.root_windows and 'IOBlockStorageDevice' in symbols:
        raise SystemExit('Probe unexpectedly requires prelinked IOStorageFamily')
    if args.root_windows and 'IOBlockStorageDevice' not in symbols:
        raise SystemExit('Root-window build lacks the storage class')
    if args.component != 'NativeUfs':
        # Reuse the original storage imports already qualified and linked by NativeUfs.
        bindings = json.loads((root / 'build/native-ufs/bindings.json').read_text())['bindings']
        imports = subprocess.check_output(['xcrun', 'nm', '-u', '-j', obj], text=True).split()
        if any(name not in bindings for name in imports if 'IOBlockStorageDevice' in name):
            raise SystemExit('Root-binding helper has unqualified original storage imports')
        defined = subprocess.check_output(['xcrun', 'nm', '-U', '-j', obj], text=True).split()
        if args.component == 'NativeVirtioBlock' and ('_native_verified_block_root_authorized' not in defined or '_native_ufs_block_authenticates' not in imports):
            raise SystemExit('Root-binding helper lacks its mounted-device query or UFS callback')
        if args.component == 'NativeRamBlock' and '_native_ram_block_volume_seed' not in defined:
            raise SystemExit('RAM Data provider lacks its mounted-device query')
        (output / 'bindings.json').write_text(json.dumps({
            'compiled_object_sha256': hashlib.sha256(obj.read_bytes()).hexdigest(),
            'bindings': {name: bindings[name] for name in imports if 'IOBlockStorageDevice' in name},
        }, indent=2) + '\n')
    objects = [obj]
    if args.root_windows and args.component == 'NativeUfs' and TRIPLE == 'arm64e-apple-ios18.0':
        # Darwin 23 supplies these objects in its separate verified-root probe archive.
        kit = root / 'kits/PaganiVerifiedRoot'
        recipe = root / 'build/xnu/ios-obj' / OBJ_SUBDIR / 'bsd' / KERNEL_CONFIG / 'bsd_init.o.json'
        c_record = json.loads(recipe.read_text().strip().rstrip(','))
        for source in (kit / 'src/verified_root.c', kit / 'adapters/xnu_crypto.c'):
            verifier = output / (source.stem + '.o')
            command = compile_command(c_record, source, verifier)
            subprocess.run([*command, '-I', kit / 'include', '-mgeneral-regs-only'], cwd=c_record['directory'], check=True)
            check_object(verifier.read_bytes(), source.name)
            objects.append(verifier)
    archive = output / ('lib' + args.component + '.a')
    with tempfile.TemporaryDirectory(dir=output) as work:
        candidate = Path(work) / archive.name
        subprocess.run(['xcrun', 'ar', 'rcs', candidate, *objects], check=True)
        candidate.replace(archive)
    print(archive)


if __name__ == '__main__':
    main()
