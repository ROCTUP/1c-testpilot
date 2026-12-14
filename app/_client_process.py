"""Recognize a native or emulated 1C process in the Linux process table."""

import ntpath
import os
import posixpath

import psutil


_ELF_CLIENTS = {'1cv8', '1cv8c'}
_PE_CLIENTS = {'1cv8.exe', '1cv8c.exe'}
_BOX_LOADERS = {'box64', 'box86'}
_WINE_PRELOADERS = {'wine-preloader': 'wine', 'wine64-preloader': 'wine64'}
_WINE_LOADERS = {'wine', 'wine64'} | _WINE_PRELOADERS.keys()
_WINE_NAMES = _WINE_LOADERS | {name[:15] for name in _WINE_PRELOADERS}

_QEMU_TARGETS = (
    'aarch64', 'aarch64_be', 'alpha', 'arm', 'armeb', 'hexagon', 'hppa', 'i386',
    'loongarch64', 'm68k', 'microblaze', 'microblazeel', 'mips', 'mips64',
    'mips64el', 'mipsel', 'mipsn32', 'mipsn32el', 'nios2', 'or1k', 'ppc', 'ppc64',
    'ppc64le', 'riscv32', 'riscv64', 's390x', 'sh4', 'sh4eb', 'sparc',
    'sparc32plus', 'sparc64', 'x86_64', 'xtensa', 'xtensaeb',
)
_QEMU_LOADERS = {
    f'qemu-{target}{suffix}' for target in _QEMU_TARGETS for suffix in ('', '-static')
} | {f'{target}-binfmt-P' for target in _QEMU_TARGETS}
_QEMU_NAMES = _QEMU_LOADERS | {name[:15] for name in _QEMU_LOADERS}

# The value-taking options and flags from QEMU linux-user 8.2 and 10.0.
_QEMU_OPTIONS = {
    'g', 'L', 's', 'cpu', 'E', 'U', '0', 'r', 'B', 'R', 't', 'd', 'dfilter',
    'D', 'p', 'tb-size', 'seed', 'trace', 'plugin',
}
_QEMU_FLAGS = {'one-insn-per-tb', 'singlestep', 'strace', 'xtensa-abi-call0', 'perfmap', 'jitdump'}
_BOX_EXIT_OPTIONS = {
    'box86': {'-v', '--version', '-h', '--help', '-f', '--flags'},
    'box64': {'-v', '--version', '-h', '--help', '-k', '--kill-all', '-dl', '--dynacache-list',
              '-dc', '--dynacache-clean', '-t', '--test'},
}


def is_linux_client_candidate(name):
    """Filter by the process name before looking up sockets or launcher details."""
    return (name in _ELF_CLIENTS or name in _QEMU_NAMES or name in _BOX_LOADERS
            or name in _WINE_NAMES or (name or '').lower() in _PE_CLIENTS)


def _qemu_program(command_line):
    arguments = iter(command_line)
    next(arguments, None)  # skip the loader's argv[0], including binfmt invocations
    for argument in arguments:
        if argument == '--':
            return next(arguments, '')
        if not argument.startswith('-'):
            return argument
        option = argument.removeprefix('-').removeprefix('-')
        if option in _QEMU_OPTIONS:
            if next(arguments, None) is None:
                break
        elif option not in _QEMU_FLAGS:
            break
    return ''


def _box_program(command_line, loader):
    arguments = iter(command_line)
    first = next(arguments, '')
    if posixpath.basename(first) not in _BOX_LOADERS:
        return first  # Box rewrites argv to start with the ELF it loaded.
    for argument in arguments:
        if argument == '--':
            return next(arguments, '')
        if not argument.startswith('-'):
            return argument
        if argument in _BOX_EXIT_OPTIONS[loader]:
            break
    return ''


def _wine_program(command_line):
    arguments = iter(command_line)
    first = next(arguments, '')
    loader = posixpath.basename(first)
    if loader in _WINE_PRELOADERS:
        if posixpath.basename(next(arguments, '')) != _WINE_PRELOADERS[loader]:
            return ''
        return next(arguments, '')
    if loader in _WINE_LOADERS:
        return next(arguments, '')
    return first  # Wine can rewrite argv to start with the PE it loaded.


def is_linux_client_process(process):
    """Confirm the name and, for an emulator, the executable and loaded program."""
    name = process.name()
    if name in _ELF_CLIENTS:
        return True
    if not is_linux_client_candidate(name):
        return False
    try:
        # Unlike psutil.Process.exe(), readlink never falls back to argv[0].
        loader = posixpath.basename(os.readlink(f'/proc/{process.pid}/exe')).removesuffix(' (deleted)')
        if loader in _QEMU_LOADERS and name in _QEMU_NAMES:
            return posixpath.basename(_qemu_program(process.cmdline())) in _ELF_CLIENTS
        if loader in _BOX_LOADERS and name == loader:
            return posixpath.basename(_box_program(process.cmdline(), loader)) in _ELF_CLIENTS
        if loader in _WINE_LOADERS:
            if name.lower() in _PE_CLIENTS:
                return True
            if name in _WINE_NAMES:
                return ntpath.basename(_wine_program(process.cmdline())).lower() in _PE_CLIENTS
    except (OSError, psutil.Error):
        return False
    return False
