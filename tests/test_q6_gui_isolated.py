"""Formal GUI lifecycle lock under a separately isolated X11 and D-Bus session.

Run only inside a filesystem/PID/network namespace with a temporary HOME, XDG
and runtime directory, and a private X server and D-Bus session.
"""
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest

from tests.test_release_payload import builder


class ClientData(ctypes.Union):
    _fields_ = [('b', ctypes.c_char * 20), ('s', ctypes.c_short * 10), ('l', ctypes.c_long * 5)]


class ClientMessage(ctypes.Structure):
    _fields_ = [('type', ctypes.c_int), ('serial', ctypes.c_ulong), ('send_event', ctypes.c_int),
                ('display', ctypes.c_void_p), ('window', ctypes.c_ulong), ('message_type', ctypes.c_ulong),
                ('format', ctypes.c_int), ('data', ClientData)]


class XEvent(ctypes.Union):
    _fields_ = [('message', ClientMessage), ('pad', ctypes.c_long * 24)]


def close_window(window):
    x = ctypes.CDLL('libX11.so.6')
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    x.XInternAtom.restype = ctypes.c_ulong
    x.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.POINTER(XEvent)]
    x.XFlush.argtypes = [ctypes.c_void_p]
    x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    handler_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    x.XSetErrorHandler.argtypes = [ctypes.c_void_p]
    x.XSetErrorHandler.restype = ctypes.c_void_p
    errors = []
    @handler_type
    def handle_error(_display, _event):
        errors.append(True)
        return 0
    previous_handler = x.XSetErrorHandler(ctypes.cast(handle_error, ctypes.c_void_p))
    display = x.XOpenDisplay(None)
    if not display:
        x.XSetErrorHandler(previous_handler)
        raise RuntimeError('isolated X11 display is unavailable')
    try:
        event = XEvent()
        event.message.type = 33
        event.message.display = display
        event.message.window = window
        event.message.message_type = x.XInternAtom(display, b'WM_PROTOCOLS', 0)
        event.message.format = 32
        event.message.data.l[0] = x.XInternAtom(display, b'WM_DELETE_WINDOW', 0)
        event.message.data.l[1] = 0
        if not x.XSendEvent(display, window, 0, 0, ctypes.byref(event)):
            raise RuntimeError('WM_DELETE_WINDOW could not be sent')
        x.XFlush(display)
        x.XSync(display, 0)
        return not errors
    finally:
        x.XCloseDisplay(display)
        x.XSetErrorHandler(previous_handler)


@unittest.skipUnless(os.environ.get("DPANE_Q6_ISOLATED") == "1", "isolated GUI launcher required")
class GuiLockTests(unittest.TestCase):
    def test_formal_gui_blocks_management_then_releases_lock_after_close(self):
        self.assertEqual(os.environ.get('DPANE_Q6_ISOLATED'), '1')
        self.assertFalse(Path('/home/tuyomori').exists())
        self.assertFalse(Path('/run/user').exists())
        self.assertTrue(os.environ['HOME'].startswith('/tmp/'))
        self.assertTrue(os.environ['XDG_RUNTIME_DIR'].startswith('/tmp/'))
        self.assertTrue(os.environ['DBUS_SESSION_BUS_ADDRESS'].startswith('unix:path=/tmp/'))
        for key in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME'):
            self.assertTrue(os.environ[key].startswith('/tmp/'))
        with tempfile.TemporaryDirectory(prefix='dpane-q6-gui-', dir='/tmp') as temp:
            base = Path(temp)
            archive = base / 'candidate.tar.gz'
            supplied_archive = os.environ.get('DPANE_E_ARCHIVE')
            if supplied_archive:
                shutil.copyfile(supplied_archive, archive)
            else:
                builder.build_archive_candidate(archive, version='1.0')
            with tarfile.open(archive, 'r:gz') as source:
                version = json.load(source.extractfile('dpane-candidate/runtime/candidate-requirements.json'))['version']
                source.extractall(base / 'unpacked', filter='data')
            root = base / 'unpacked'
            for directory in [root, *(p for p in root.rglob('*') if p.is_dir())]:
                directory.chmod(0o700)
            bundle = root / 'dpane-candidate'
            home, config, data, system = (base / name for name in ('home', 'config', 'data', 'system'))
            for directory in (home, config, data, system, data / 'applications'):
                directory.mkdir(mode=0o700)
            (data / 'applications/other.desktop').write_text(
                '[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
            target = config / 'mimeapps.list'
            target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
            target.chmod(0o600)
            admin = bundle / 'admin/dpane-admin'
            setup = ("import installation_paths, os\nfrom types import SimpleNamespace\n"
                     f"installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(home)!r})\n"
                     "real_stat, real_fstat = os.stat, os.fstat\n"
                     "mapped_uid = real_stat('/').st_uid\n"
                     "def normalize(info):\n"
                     "    if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:\n"
                     "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                     "    return info\n"
                     "os.stat = lambda *a, **kw: normalize(real_stat(*a, **kw))\n"
                     "os.fstat = lambda fd: normalize(real_fstat(fd))\n")
            admin.write_text(admin.read_text().replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                       XDG_CONFIG_DIRS=str(system), XDG_DATA_DIRS=str(system), XDG_CACHE_HOME=str(base / 'cache'),
                       XDG_CURRENT_DESKTOP='XFCE', GIO_USE_VFS='local', PYTHONPATH='', NO_AT_BRIDGE='1')
            def run(*args):
                return subprocess.run([str(admin), *args], cwd=base, env=env, capture_output=True, text=True, timeout=60)
            subprocess.run(['/usr/bin/update-desktop-database', str(data / 'applications')], env=env, check=True)
            for args in (('install', '--version', version), ('register-candidate',)):
                result = run(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
            entry = home / '.local/lib/dpane/entry/dpane-entry'
            bootstrap = (f'import sys, runpy\nsys.dont_write_bytecode = True\n'
                         f'sys.path.insert(0, {str(entry.parent)!r})\n' + setup
                         + f'\nrunpy.run_path({str(entry)!r}, run_name="__main__")\n')
            with tempfile.TemporaryFile(mode='w+') as error:
                gui = subprocess.Popen(['/usr/bin/python3', '-c', bootstrap], cwd=base, env=env,
                                       stdout=subprocess.DEVNULL, stderr=error, start_new_session=True)
                try:
                    deadline = time.monotonic() + 40
                    window = None
                    while time.monotonic() < deadline and gui.poll() is None:
                        result = subprocess.run(['xwininfo', '-root', '-tree'], env=env, capture_output=True, text=True, timeout=5)
                        match = re.search(r'(0x[0-9a-fA-F]+)\s+"Dpane"', result.stdout)
                        if match:
                            window = int(match.group(1), 16)
                            break
                        time.sleep(0.2)
                    error.seek(0)
                    self.assertIsNotNone(window, error.read())
                    committed = home / '.local/state/dpane-installation-records/operation.committed'
                    old = committed.read_bytes()
                    settings = target.read_bytes()
                    blocked = run('set-default-file-manager')
                    self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
                    self.assertIn('ロック', blocked.stderr)
                    self.assertEqual(committed.read_bytes(), old)
                    self.assertEqual(target.read_bytes(), settings)
                    deadline = time.monotonic() + 30
                    while gui.poll() is None and time.monotonic() < deadline:
                        result = subprocess.run(['xwininfo', '-root', '-tree'], env=env,
                                                capture_output=True, text=True, timeout=5)
                        match = re.search(r'(0x[0-9a-fA-F]+)\s+"Dpane"', result.stdout)
                        if match:
                            close_window(int(match.group(1), 16))
                        try:
                            gui.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            continue
                    self.assertIsNotNone(gui.poll(), 'GUI did not exit after WM_DELETE_WINDOW')
                    self.assertEqual(gui.returncode, 0)
                    deadline = time.monotonic() + 20
                    while True:
                        result = run('set-default-file-manager')
                        if result.returncode == 0 or time.monotonic() >= deadline:
                            break
                        time.sleep(0.2)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    for args in (('restore-default-file-manager',), ('restore-candidate-registration',), ('uninstall',)):
                        result = run(*args)
                        self.assertEqual(result.returncode, 0, result.stderr)
                finally:
                    try:
                        os.killpg(gui.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        gui.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(gui.pid, signal.SIGKILL)
                        gui.wait(timeout=5)
