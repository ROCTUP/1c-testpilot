"""Recognition of the running 1C client, including emulated launchers.

The client binary is ``1cv8``/``1cv8c`` (``.exe`` on Windows). On a foreign
architecture it is started through a user-mode emulator: qemu-user on ARM
(``qemu-x86_64 ./1cv8c ...``), box64/box86 on ARM, wine on non-Windows hosts.
The kernel then reports the process under the launcher name, so a check that
compares only the executable name misses a perfectly healthy client.
"""
import re
import sys

NATIVE_NAMES = ('1cv8.exe', '1cv8c.exe') if sys.platform == 'win32' else ('1cv8', '1cv8c')
LAUNCHER_PREFIXES = ('qemu-', 'box64', 'box86', 'wine')
CLIENT_ARGUMENT = re.compile(r'(?:^|[\\/])1cv8c?(?:\.exe)?$', re.IGNORECASE)


def is_client_name(name, cmdline=()):
    """True when this process name (plus command line) is a 1C client."""
    name = (name or '').lower()
    if name in NATIVE_NAMES:
        return True
    if not name.startswith(LAUNCHER_PREFIXES):
        return False
    return any(CLIENT_ARGUMENT.search(part or '') for part in cmdline or ())


def is_client_process(process):
    """``is_client_name`` for a psutil.Process; False when it cannot be inspected."""
    try:
        return is_client_name(process.name(), process.cmdline())
    except Exception:
        return False
