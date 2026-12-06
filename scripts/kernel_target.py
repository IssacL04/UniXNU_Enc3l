"""Target of objects linked into the kernel: architecture and iOS deployment of the kernel build.

The kernel build exports UNIXNU_XNU_ARCH and UNIXNU_IOS_VERSION from the selected profiles. Without them
the arm64 iOS 17.0 target is used.
"""
import os
import struct

ARCH = os.environ.get('UNIXNU_XNU_ARCH', 'arm64')
IOS_VERSION = os.environ.get('UNIXNU_IOS_VERSION', '17.0')
KERNEL_CONFIG = os.environ.get('XNU_KERNEL_CONFIG', 'DEVELOPMENT')
KERNEL_CONFIG_LOWER = KERNEL_CONFIG.lower()
OBJ_SUBDIR = f'{KERNEL_CONFIG}_ARM64_BCM2837'
TRIPLE = f'{ARCH}-apple-ios{IOS_VERSION}'
_major, _minor = (IOS_VERSION.split('.') + ['0'])[:2]
DEPLOYMENT = (2, int(_major) << 16 | int(_minor) << 8)
_SUBTYPES = {'arm64': 0, 'arm64e': 2}
if ARCH not in _SUBTYPES:
    raise SystemExit(f'Unsupported kernel architecture {ARCH}')
SUBTYPE = _SUBTYPES[ARCH]


def validate_object(data):
    """Validate the Mach-O ABI and deployment of an object to be linked into XNU."""
    if len(data) < 32:
        raise ValueError('truncated Mach-O header')
    magic, cpu, subtype, kind, count, size = struct.unpack_from('<6I', data)
    if (magic, cpu, subtype & 0x00ffffff, kind) != (0xfeedfacf, 0x100000c, SUBTYPE, 1):
        raise ValueError(f'not an {ARCH} object')
    if ARCH == 'arm64e' and _major == '18' and subtype != 0xc0000002:
        raise ValueError(f'arm64e subtype {subtype:#010x}, expected kernel ABI version 0 (0xc0000002)')
    offset, deployment = 32, None
    end = offset + size
    if end > len(data):
        raise ValueError('truncated Mach-O load commands')
    for _ in range(count):
        if offset + 8 > end:
            raise ValueError('truncated Mach-O load command header')
        command, length = struct.unpack_from('<II', data, offset)
        if length < 8 or length % 8 or offset + length > end:
            raise ValueError('invalid Mach-O load command size')
        if command == 0x32:
            if length < 24:
                raise ValueError('truncated LC_BUILD_VERSION')
            deployment = struct.unpack_from('<II', data, offset + 8)
        offset += length
    if offset != end:
        raise ValueError('Mach-O load command size mismatch')
    if deployment != DEPLOYMENT:
        raise ValueError(f'deployment {deployment}, expected {DEPLOYMENT}')


def check_object(data, what):
    try:
        validate_object(data)
    except ValueError as error:
        raise SystemExit(f'{what}: {error}') from error
