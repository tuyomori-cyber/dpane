"""Smoke test an explicitly supplied release candidate in isolated HOME/XDG."""
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import tempfile
import unittest


@unittest.skipUnless(os.environ.get("DPANE_E_ARCHIVE"), "explicit candidate archive required")
class CandidateTests(unittest.TestCase):
    def test_actual_archive_install_register_default_restore_and_uninstall(self):
        archive_path = Path(os.environ['DPANE_E_ARCHIVE'])
        with tempfile.TemporaryDirectory(prefix='dpane-e-accept-') as temp:
            base = Path(temp)
            with tarfile.open(archive_path, 'r:gz') as archive:
                members = archive.getmembers()
                names = [m.name for m in members]
                self.assertEqual(len(names), len(set(names)))
                for member in members:
                    path = PurePosixPath(member.name)
                    self.assertFalse(path.is_absolute())
                    self.assertNotIn('..', path.parts)
                    self.assertEqual(path.parts[0], 'dpane-candidate')
                    self.assertTrue(member.isfile() or member.isdir(), member.name)
                    if member.isdir():
                        self.assertEqual(member.mode & 0o777, 0o700)
                self.assertEqual(json.load(archive.extractfile('dpane-candidate/runtime/candidate-requirements.json'))['version'], '1.0.0')
                archive.extractall(base / 'unpacked', filter='data')
            bundle = base / 'unpacked/dpane-candidate'
            home, config, data, system, sysdata = (base / name for name in ('home', 'config', 'data', 'system', 'sysdata'))
            for directory in (home, config, data, system, sysdata, data / 'applications', sysdata / 'applications'):
                directory.mkdir(mode=0o700)
            apps = sysdata / 'applications'
            (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                               'Exec=/bin/true %U\nMimeType=inode/directory;\n')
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
            env = dict(os.environ, HOME=str(home), PYTHONPATH='', XDG_CONFIG_HOME=str(config),
                       XDG_CONFIG_DIRS=str(system), XDG_DATA_HOME=str(data), XDG_DATA_DIRS=str(sysdata),
                       XDG_CACHE_HOME=str(base / 'cache'), XDG_CURRENT_DESKTOP='XFCE', GIO_USE_VFS='local',
                       DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-e')
            def run(*args):
                result = subprocess.run([str(admin), *args], cwd=base, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
            def effective():
                result = subprocess.run(['/usr/bin/python3', '-c',
                    'from gi.repository import Gio; a=Gio.AppInfo.get_default_for_type("inode/directory",False); print(a.get_id() if a else "")'],
                    cwd=base, env=env, capture_output=True, text=True, check=True, timeout=20)
                return result.stdout.strip()
            subprocess.run(['/usr/bin/update-desktop-database', str(apps)], env=env, check=True)
            self.assertEqual(effective(), 'other.desktop')
            run('install', '--version', '1.0.0')
            run('register-candidate')
            self.assertEqual(effective(), 'other.desktop')
            subprocess.run(['/usr/bin/update-desktop-database', str(data / 'applications')], env=env, check=True)
            self.assertEqual(effective(), 'other.desktop')
            run('set-default-file-manager')
            self.assertEqual(effective(), 'io.github.tuyomori_cyber.Dpane.desktop')
            run('restore-default-file-manager')
            self.assertEqual(effective(), 'other.desktop')
            run('restore-candidate-registration')
            self.assertEqual(effective(), 'other.desktop')
            self.assertFalse((config / 'mimeapps.list').exists())
            run('uninstall')
