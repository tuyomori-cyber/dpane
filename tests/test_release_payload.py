import ast
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('release_payload_builder',
                                              ROOT / 'packaging/release/build_payload.py')
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


class ReleasePayloadTests(unittest.TestCase):
    def test_default_change_commands_are_disabled(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / 'admin'
            builder.build_admin_candidate(bundle)
            for command in ('begin-default-file-manager-change',
                            'capture-default-file-manager-change'):
                with self.subTest(command=command):
                    result = subprocess.run([str(bundle / 'dpane-admin'), command],
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 3)
                    self.assertIn('まだ利用できません', result.stderr)

    def test_archive_candidate_contains_formal_entry_and_independent_admin(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'dpane.tar.gz'
            builder.build_archive_candidate(target)
            with tarfile.open(target, 'r:gz') as archive:
                members = archive.getmembers()
                names = {m.name for m in members}
                self.assertTrue(all(m.isfile() or m.isdir() for m in members))
                self.assertEqual(len(members), len(names))
                self.assertIn('dpane-candidate/runtime/dpane', names)
                requirements = json.loads(archive.extractfile(
                    'dpane-candidate/runtime/candidate-requirements.json').read())
                self.assertEqual(requirements['version'], '1.0.0')
                self.assertEqual(requirements['admin_format'], 1)
                self.assertIn('dpane-candidate/admin/dpane-admin', names)
                self.assertEqual(archive.extractfile('dpane-candidate/LICENSE').read(),
                                 (ROOT / 'LICENSE').read_bytes())
                self.assertEqual(archive.extractfile('dpane-candidate/INSTALL.md').read(),
                                 (ROOT / 'packaging/release/INSTALL.md').read_bytes())
                self.assertIn('dpane-candidate/entry/installation_launch.py', names)
                self.assertIn('dpane-candidate/entry/installation_operation.py', names)
                entry = archive.extractfile('dpane-candidate/entry/dpane-entry').read()
            self.assertIn(b'release_layout', entry)
            self.assertIn(b'operation.committed', entry)
            original = target.read_bytes()
            with self.assertRaises(FileExistsError):
                builder.build_archive_candidate(target)
            self.assertEqual(target.read_bytes(), original)

    def test_documented_extraction_accepts_candidate_and_rejects_unsafe_members(self):
        guide = (ROOT / 'packaging/release/INSTALL.md').read_text()
        match = re.search(r"python3 - dpane\.tar\.gz dpane-unpacked <<'PY'\n(.*?)\nPY", guide, re.S)
        self.assertIsNotNone(match)
        script = match.group(1)
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            candidate = base / 'candidate.tar.gz'
            builder.build_archive_candidate(candidate)
            def extract(archive, destination):
                return subprocess.run(['/usr/bin/python3', '-', str(archive), str(destination)],
                                      input=script, text=True, capture_output=True, timeout=20)
            result = extract(candidate, base / 'good')
            self.assertEqual(result.returncode, 0, result.stderr)
            bundle = base / 'good/dpane-candidate'
            self.assertEqual((bundle / 'LICENSE').read_bytes(), (ROOT / 'LICENSE').read_bytes())
            self.assertTrue(os.access(bundle / 'admin/dpane-admin', os.X_OK))
            for directory in (path for path in bundle.rglob('*') if path.is_dir()):
                self.assertEqual(directory.stat().st_mode & 0o077, 0, str(directory))
            self.assertEqual(extract(candidate, base / 'good').returncode != 0, True)
            for name, kind in (('../escape', 'file'), ('/absolute', 'file'),
                               ('dpane-candidate/link', 'symlink'),
                               ('dpane-candidate/file', 'duplicate')):
                with self.subTest(name=name, kind=kind):
                    malicious = base / (kind + '.tar.gz')
                    with tarfile.open(malicious, 'w:gz') as archive:
                        item = tarfile.TarInfo(name)
                        if kind == 'symlink':
                            item.type = tarfile.SYMTYPE
                            item.linkname = '/tmp'
                        archive.addfile(item)
                        if kind == 'duplicate':
                            archive.addfile(item)
                    destination = base / ('out-' + kind + name.replace('/', '_'))
                    rejected = extract(malicious, destination)
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertFalse(destination.exists())

    def test_admin_candidate_is_independent_and_refuses_existing_output(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / 'admin'
            builder.build_admin_candidate(bundle)
            self.assertEqual({p.name for p in bundle.iterdir()},
                             {'dpane-admin', *builder.ADMIN_SUPPORT})
            self.assertEqual((bundle / 'dpane-admin').stat().st_mode & 0o777, 0o700)
            with self.assertRaises(FileExistsError):
                builder.build_admin_candidate(bundle)
            self.assertTrue((bundle / 'dpane-admin').is_file())

    def test_archive_admin_installs_from_its_sibling_payload_without_source_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive = base / 'dpane.tar.gz'
            builder.build_archive_candidate(archive, version='1.0')
            with tarfile.open(archive, 'r:gz') as source:
                source.extractall(base / 'unpacked', filter='data')
            (base / 'unpacked').chmod(0o775)
            (base / 'unpacked/dpane-candidate').chmod(0o775)
            bundle = base / 'unpacked/dpane-candidate'
            home = base / 'home'
            home.mkdir(mode=0o700)
            admin = bundle / 'admin/dpane-admin'
            script = admin.read_text()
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
            admin.write_text(script.replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
            config, data, empty = base / 'config', base / 'data', base / 'empty'
            for directory in (config, data, empty):
                directory.mkdir(mode=0o700)
            apps = data / 'applications'
            apps.mkdir(mode=0o700)
            (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                               'Exec=/bin/true %U\nMimeType=inode/directory;\n')
            target = config / 'mimeapps.list'
            target.write_text('[Default Applications]\ninode/directory=other.desktop;\n')
            target.chmod(0o600)
            env = dict(os.environ, HOME=str(home), PYTHONPATH='', XDG_CONFIG_HOME=str(config),
                       XDG_DATA_HOME=str(data), XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty),
                       XDG_CURRENT_DESKTOP='XFCE', GIO_USE_VFS='local',
                       DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
            result = subprocess.run([str(admin), 'install', '--version', '1.0'], cwd=base,
                                    env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((base / 'unpacked').stat().st_mode & 0o777, 0o775)
            self.assertEqual((base / 'unpacked/dpane-candidate').stat().st_mode & 0o777, 0o775)
            self.assertTrue((home / '.local/lib/dpane/entry/dpane-entry').is_file())
            self.assertTrue((home / '.local/bin/dpane').is_file())
            (home / '.local/bin').chmod(0o775)
            inspected = subprocess.run([str(admin), 'inspect'], cwd=base,
                                       env=env,
                                       capture_output=True, text=True, timeout=20)
            self.assertEqual(inspected.returncode, 0, inspected.stderr)
            management = json.loads(inspected.stdout)['management']
            self.assertFalse(management['ownership_verified'])
            self.assertEqual(management['targets']['entry']['status'], 'matches-record')
            self.assertEqual(management['targets']['runtime']['status'], 'matches-record')
            self.assertEqual(management['targets']['forwarder']['status'], 'matches-record')
            forwarder = home / '.local/bin/dpane'
            original_forwarder = forwarder.read_bytes()
            forwarder.write_bytes(b'changed')
            altered = subprocess.run([str(admin), 'inspect'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=20)
            self.assertEqual(json.loads(altered.stdout)['management']['targets']['forwarder']['status'],
                             'unknown-or-mismatch')
            self.assertEqual(forwarder.read_bytes(), b'changed')
            forwarder.write_bytes(original_forwarder)
            forwarder.chmod(0o644)
            altered_mode = subprocess.run([str(admin), 'inspect'], cwd=base, env=env,
                                          capture_output=True, text=True, timeout=20)
            self.assertEqual(json.loads(altered_mode.stdout)['management']['targets']['forwarder']['status'],
                             'unknown-or-mismatch')
            forwarder.chmod(0o700)
            (home / '.local/bin').chmod(0o777)
            unsafe_parent = subprocess.run([str(admin), 'inspect'], cwd=base, env=env,
                                           capture_output=True, text=True, timeout=20)
            self.assertEqual(json.loads(unsafe_parent.stdout)['management']['targets']['forwarder']['status'],
                             'unknown-or-mismatch')
            (home / '.local/bin').chmod(0o775)
            record = management['records']['operation.committed']['value']
            self.assertEqual(record['contract']['version'], '1.0')
            self.assertEqual(record['operation'], 'install')
            self.assertTrue((apps / 'io.github.tuyomori_cyber.Dpane.Menu.desktop').is_file())
            self.assertFalse((apps / 'io.github.tuyomori_cyber.Dpane.desktop').exists())
            (home / '.local/lib/dpane/entry/dpane-entry').unlink()
            independent = subprocess.run([str(admin), 'inspect'], cwd=base,
                                         env=env,
                                         capture_output=True, text=True, timeout=20)
            self.assertEqual(independent.returncode, 0, independent.stderr)
            management = json.loads(independent.stdout)['management']
            self.assertEqual(management['records']['operation.committed']['status'], 'parsed')
            self.assertEqual(management['targets']['entry']['status'], 'unknown-or-mismatch')
            self.assertEqual(management['targets']['runtime']['status'], 'matches-record')
            committed = home / '.local/state/dpane-installation-records/operation.committed'
            committed.write_bytes(b'{broken')
            damaged = subprocess.run([str(admin), 'inspect'], cwd=base,
                                     env=env,
                                     capture_output=True, text=True, timeout=20)
            self.assertEqual(damaged.returncode, 0, damaged.stderr)
            management = json.loads(damaged.stdout)['management']
            self.assertEqual(management['records']['operation.committed']['status'], 'unknown')
            self.assertEqual(committed.read_bytes(), b'{broken')

    def test_archive_basic_install_works_before_candidate_default_is_known(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive = base / 'dpane.tar.gz'
            builder.build_archive_candidate(archive, version='1.0')
            with tarfile.open(archive, 'r:gz') as source:
                source.extractall(base / 'unpacked', filter='data')
            for directory in [base / 'unpacked', *(path for path in (base / 'unpacked').rglob('*') if path.is_dir())]:
                directory.chmod(0o700)
            home, config, data, empty = (base / name for name in ('home', 'config', 'data', 'empty'))
            for directory in (home, config, data, empty):
                directory.mkdir(mode=0o700)
            apps = data / 'applications'
            apps.mkdir(mode=0o700)
            admin = base / 'unpacked/dpane-candidate/admin/dpane-admin'
            script = admin.read_text()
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
            admin.write_text(script.replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
            env = dict(os.environ, HOME=str(home), PYTHONPATH='', XDG_CONFIG_HOME=str(config),
                       XDG_DATA_HOME=str(data), XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty),
                       XDG_CURRENT_DESKTOP='XFCE', GIO_USE_VFS='local',
                       DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
            installed = subprocess.run([str(admin), 'install', '--version', '1.0'], cwd=base, env=env,
                                       capture_output=True, text=True, timeout=20)
            self.assertEqual(installed.returncode, 0, installed.stderr)
            menu = apps / 'io.github.tuyomori_cyber.Dpane.Menu.desktop'
            self.assertTrue(menu.is_file())
            failed = subprocess.run([str(admin), 'register-candidate'], cwd=base, env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(failed.returncode, 3)
            inspected = subprocess.run([str(admin), 'inspect'], cwd=base, env=env,
                                       capture_output=True, text=True, timeout=20)
            self.assertEqual(inspected.returncode, 0, inspected.stderr)
            management = json.loads(inspected.stdout)['management']
            self.assertEqual(management['committed_state'], 'committed-record-present')
            self.assertEqual(management['records']['operation.committed']['value']['operation'], 'install')
            self.assertFalse(management['ownership_verified'])
            (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                               'Exec=/bin/true %U\nMimeType=inode/directory;\n')
            target = config / 'mimeapps.list'
            target.write_text('[Default Applications]\ninode/directory=other.desktop;\n')
            target.chmod(0o600)
            resumed = subprocess.run([str(admin), 'register-candidate'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=20)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertTrue(menu.is_file())
            self.assertTrue((apps / 'io.github.tuyomori_cyber.Dpane.desktop').is_file())
            for command in ('set-default-file-manager', 'restore-default-file-manager'):
                result = subprocess.run([str(admin), command], cwd=base, env=env,
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('inode/directory=other.desktop;', target.read_text())
            self.assertIn('io.github.tuyomori_cyber.Dpane.desktop;', target.read_text())
            updated_archive = base / 'dpane-updated.tar.gz'
            builder.build_archive_candidate(updated_archive, version='1.1')
            with tarfile.open(updated_archive, 'r:gz') as source:
                source.extractall(base / 'updated', filter='data')
            for directory in [base / 'updated', *(path for path in (base / 'updated').rglob('*') if path.is_dir())]:
                directory.chmod(0o700)
            updated_admin = base / 'updated/dpane-candidate/admin/dpane-admin'
            updated_admin.write_text(updated_admin.read_text().replace(
                "if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
            result = subprocess.run([str(updated_admin), 'update', '--version', '1.1'], cwd=base,
                                    env=env, capture_output=True, text=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([str(updated_admin), 'uninstall'], cwd=base, env=env,
                                    capture_output=True, text=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(target.read_text(), '[Default Applications]\ninode/directory=other.desktop;\n')
            self.assertFalse((home / '.local/lib/dpane/runtime').exists())

    def test_archive_admin_recovers_representative_process_exits(self):
        for first_fault, initial_config in (('entry', 'set'), ('commit-install', 'absent'),
                                            ('entry', 'no-directory')):
            with self.subTest(first_fault=first_fault, initial_config=initial_config), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                archive = base / 'dpane.tar.gz'
                builder.build_archive_candidate(archive, version='1.0')
                with tarfile.open(archive, 'r:gz') as source:
                    source.extractall(base / 'unpacked', filter='data')
                bundle = base / 'unpacked/dpane-candidate'
                for directory in [base / 'unpacked', *(p for p in (base / 'unpacked').rglob('*') if p.is_dir())]:
                    directory.chmod(0o700)
                home, config, data, empty = (base / name for name in ('home', 'config', 'data', 'empty'))
                for directory in (home, config, data, empty):
                    directory.mkdir(mode=0o700)
                apps = data / 'applications'
                apps.mkdir(mode=0o700)
                (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                                   'Exec=/bin/true %U\nMimeType=inode/directory;\n')
                target = config / 'mimeapps.list'
                (empty / 'mimeapps.list').write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
                (empty / 'mimeapps.list').chmod(0o600)
                before = {'set': b'[Default Applications]\ninode/directory=other.desktop;\n',
                          'absent': None,
                          'no-directory': b'[Default Applications]\ntext/plain=editor.desktop;\n'}[initial_config]
                if before is not None:
                    target.write_bytes(before)
                    target.chmod(0o600)
                admin = bundle / 'admin/dpane-admin'
                script = admin.read_text()
                setup = ("import installation_paths, installation_registry, installation_install, json, os\n"
                         "from types import SimpleNamespace\n"
                         f"installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(home)!r})\n"
                         "real_stat, real_fstat = os.stat, os.fstat\n"
                         "mapped_uid = real_stat('/').st_uid\n"
                         "def normalize(info):\n"
                         "    if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:\n"
                         "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                         "    return info\n"
                         "os.stat = lambda *a, **kw: normalize(real_stat(*a, **kw))\n"
                         "os.fstat = lambda fd: normalize(real_fstat(fd))\n"
                         "fault = os.environ.get('DPANE_TEST_FAULT')\n"
                         "real_create = installation_registry.RegistryHandle.create\n"
                         "def create(handle, name, data):\n"
                         "    real_create(handle, name, data)\n"
                         "    selected = {'entry': installation_registry.ENTRY_PLACED, "
                         "'stage': installation_registry.UPDATE_STAGED, "
                         "'default-before': installation_registry.MIME_DEFAULT_PREPARE, "
                         "'default-after': installation_registry.MIME_DEFAULT_METADATA}\n"
                         "    if selected.get(fault) == name: os._exit(73)\n"
                         "installation_registry.RegistryHandle.create = create\n"
                         "real_commit = installation_registry.RegistryHandle.commit_staged\n"
                         "def commit(handle, pending, committed=None):\n"
                         "    if fault == 'commit-' + json.loads(pending[0])['operation']: os._exit(73)\n"
                         "    return real_commit(handle, pending, committed)\n"
                         "installation_registry.RegistryHandle.commit_staged = commit\n"
                         "real_remove = installation_install.FormalInstaller._remove_entry_tree\n"
                         "def remove(*args, **kwargs):\n"
                         "    if fault == 'uninstall': os._exit(73)\n"
                         "    return real_remove(*args, **kwargs)\n"
                         "installation_install.FormalInstaller._remove_entry_tree = remove\n")
                admin.write_text(script.replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
                env = dict(os.environ, HOME=str(home), PYTHONPATH='', XDG_CONFIG_HOME=str(config),
                           XDG_DATA_HOME=str(data), XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty),
                           XDG_CURRENT_DESKTOP='XFCE', GIO_USE_VFS='local',
                           DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
                def run(args, *, fault=None, expected=0):
                    result = subprocess.run([str(admin), *args], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT=fault or ''), capture_output=True, text=True, timeout=40)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    return result
                def effective_default():
                    result = subprocess.run(['/usr/bin/python3', '-c',
                        'from gi.repository import Gio; '
                        'app = Gio.AppInfo.get_default_for_type("inode/directory", False); '
                        'print(app.get_id() if app else "")'], env=env, cwd=base,
                        capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    return result.stdout.strip()
                self.assertEqual(effective_default(), 'other.desktop')
                run(['install', '--version', '1.0'], fault=first_fault, expected=73)
                if first_fault == 'entry':
                    inspected = json.loads(run(['inspect']).stdout)['management']
                    self.assertEqual(inspected['records']['operation.entry-placed']['status'], 'parsed')
                    self.assertFalse(inspected['ownership_verified'])
                run(['resume-install'])
                self.assertEqual(effective_default(), 'other.desktop')
                run(['register-candidate'])
                settings = config / 'dpane'
                settings.mkdir(mode=0o700)
                bookmarks = settings / 'bookmarks.json'
                bookmarks.write_text('{"version":1,"bookmarks":[]}')
                bookmarks.chmod(0o600)
                view_settings = settings / 'settings.json'
                view_settings.write_text('{"startupPaneCount":3}')
                view_settings.chmod(0o600)
                run(['set-default-file-manager'], fault='default-before', expected=73)
                run(['set-default-file-manager'], fault='default-after', expected=73)
                run(['set-default-file-manager'])
                self.assertEqual(effective_default(), 'io.github.tuyomori_cyber.Dpane.desktop')
                record_path = home / '.local/state/dpane-installation-records/operation.committed'
                old_record = json.loads(record_path.read_text())
                requirements = bundle / 'runtime/candidate-requirements.json'
                value = json.loads(requirements.read_text())
                value['version'] = '1.1'
                requirements.write_text(json.dumps(value))
                run(['update', '--version', '1.1'], fault='stage', expected=73)
                inspected = json.loads(run(['inspect']).stdout)['management']
                self.assertEqual(inspected['records']['operation.update-staged']['status'], 'parsed')
                self.assertFalse(inspected['ownership_verified'])
                run(['cancel-unstarted-update'])
                run(['update', '--version', '1.1'], fault='commit-update', expected=73)
                run(['resume-published-update'])
                self.assertEqual(bookmarks.read_text(), '{"version":1,"bookmarks":[]}')
                self.assertEqual(view_settings.read_text(), '{"startupPaneCount":3}')
                updated_record = json.loads(record_path.read_text())
                self.assertEqual(updated_record['config_directory'], str(settings))
                self.assertEqual(updated_record['mime_recovery'], old_record['mime_recovery'])
                forwarder = home / '.local/bin/dpane'
                forwarder_bytes = forwarder.read_bytes()
                run(['uninstall'], fault='uninstall', expected=73)
                inspected = json.loads(run(['inspect']).stdout)['management']
                self.assertEqual(inspected['records']['operation.uninstall-forwarder']['status'], 'parsed')
                forwarder.write_bytes(forwarder_bytes)
                forwarder.chmod(0o700)
                run(['resume-unstarted-uninstall'], expected=3)
                self.assertEqual(forwarder.read_bytes(), forwarder_bytes)
                forwarder.unlink()
                run(['resume-unstarted-uninstall'])
                if before is None:
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(target.read_bytes(), before)
                self.assertEqual(effective_default(), 'other.desktop')
                self.assertEqual(bookmarks.read_text(), '{"version":1,"bookmarks":[]}')
                self.assertFalse((home / '.local/lib/dpane/runtime').exists())
                run(['reinstall', '--version', '1.1'])
                self.assertEqual(bookmarks.read_text(), '{"version":1,"bookmarks":[]}')
                self.assertEqual(view_settings.read_text(), '{"startupPaneCount":3}')
                run(['uninstall'])
                if before is None:
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(target.read_bytes(), before)

    def test_entry_candidate_is_self_contained_and_fixes_destination(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            destination = base / "本体 ' $"
            bundle = base / 'entry'
            builder.build_entry_candidate(bundle, destination)
            self.assertEqual({p.name for p in bundle.iterdir()},
                             {'dpane-entry', *builder.ENTRY_SUPPORT})
            tree = ast.parse((bundle / 'dpane-entry').read_text())
            setting = next(node for node in tree.body if isinstance(node, ast.Assign)
                           and any(isinstance(t, ast.Name) and t.id == 'DESTINATION'
                                   for t in node.targets))
            self.assertEqual(ast.literal_eval(setting.value), str(destination))
            for name in builder.ENTRY_SUPPORT:
                tree = ast.parse((bundle / name).read_text())
                local_imports = {n.module.split('.')[0] for n in ast.walk(tree)
                                 if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module}
                local_imports.update(alias.name.split('.')[0] for n in ast.walk(tree)
                                     if isinstance(n, ast.Import) for alias in n.names)
                local_modules = {p.stem for p in ROOT.glob('*.py')}
                self.assertFalse((local_imports & local_modules)
                                 - {Path(p).stem for p in builder.ENTRY_SUPPORT})
            self.assertEqual((bundle / 'dpane-entry').stat().st_mode & 0o777, 0o700)
            self.assertTrue(all((bundle / name).stat().st_mode & 0o777 == 0o600
                                for name in builder.ENTRY_SUPPORT))

    def test_joint_entry_candidate_binds_paths_and_has_no_test_package_dependency(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            bundle = base / 'entry'
            install = base / "lib ' space"
            bin_dir = base / 'bin'
            builder.build_entry_candidate(bundle, install, joint=True, forwarder_dir=bin_dir)
            tree = ast.parse((bundle / 'dpane-entry').read_text())
            values = {target.id: ast.literal_eval(node.value)
                      for node in tree.body if isinstance(node, ast.Assign)
                      for target in node.targets if isinstance(target, ast.Name)
                      and target.id in ('PARENT', 'FORWARDER_DIR')}
            self.assertEqual(values, {'PARENT': str(install), 'FORWARDER_DIR': str(bin_dir)})
            for path in bundle.iterdir():
                tree = ast.parse(path.read_text())
                imports = {node.module.split('.')[0] for node in ast.walk(tree)
                           if isinstance(node, ast.ImportFrom) and node.module}
                imports.update(alias.name.split('.')[0] for node in ast.walk(tree)
                               if isinstance(node, ast.Import) for alias in node.names)
                self.assertNotIn('tests', imports)
            unconfigured = base / 'unconfigured'
            builder.build_entry_candidate(unconfigured, None, joint=True)
            result = subprocess.run([str(unconfigured / 'dpane-entry')], capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 3)
            self.assertIn('未設定', result.stderr)

    def test_unconfigured_entry_cannot_start(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / 'entry'
            builder.build_entry_candidate(bundle, None)
            result = subprocess.run([str(bundle / 'dpane-entry')], capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 3)
            self.assertIn('未設定', result.stderr)

    def test_entry_candidate_refuses_existing_output_invalid_paths_and_source_links(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            output = base / 'entry'
            output.mkdir()
            (output / 'keep').write_text('keep')
            with self.assertRaises(FileExistsError):
                builder.build_entry_candidate(output, base / 'install')
            self.assertEqual((output / 'keep').read_text(), 'keep')
            for invalid in ('relative', '/tmp/../bad', '/tmp/\0bad'):
                with self.assertRaises(ValueError):
                    builder.build_entry_candidate(base / 'new', invalid)
            source = base / 'source'
            (source / 'packaging/release').mkdir(parents=True)
            shutil.copyfile(ROOT / 'packaging/release/fixed_entry.py',
                            source / 'packaging/release/fixed_entry.py')
            for name in builder.ENTRY_SUPPORT:
                shutil.copyfile(ROOT / name, source / name)
            (source / builder.ENTRY_SUPPORT[0]).unlink()
            (source / builder.ENTRY_SUPPORT[0]).symlink_to(ROOT / builder.ENTRY_SUPPORT[0])
            with self.assertRaises(OSError):
                builder.build_entry_candidate(base / 'new', base / 'install', source_root=source)
            self.assertFalse((base / 'new').exists())

    def test_entry_forwards_arguments_while_verifier_context_is_active(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            bundle = base / 'entry'
            runtime = base / 'runtime'
            runtime.mkdir()
            builder.build_entry_candidate(bundle, base / 'install')
            # Replace only the verifier in this isolated test so no account
            # installation or user state is accessed.
            (bundle / 'installation_launch.py').write_text(
                'from contextlib import contextmanager\n'
                'from pathlib import Path\n'
                'class LaunchError(Exception): pass\n'
                '@contextmanager\n'
                'def verified_runtime(destination):\n'
                f'    assert str(destination) == {str(base / "install")!r}\n'
                f'    marker = Path({str(base / "locked")!r})\n'
                '    marker.touch()\n'
                '    try:\n'
                f'        yield Path({str(runtime)!r})\n'
                '    finally:\n'
                '        marker.unlink()\n')
            (runtime / 'helper.py').write_text('VALUE = 1\n')
            (runtime / 'dpane-main').write_text(
                'import sys\nimport helper\nfrom pathlib import Path\n'
                f'assert Path({str(base / "locked")!r}).exists()\n'
                'print(repr(sys.argv[1:]))\n')
            hostile = base / 'hostile'
            hostile.mkdir()
            (hostile / 'installation_launch.py').write_text('raise RuntimeError("wrong import")\n')
            result = subprocess.run([str(bundle / 'dpane-entry'), '空 白', "quote'"],
                                    cwd=hostile, env=dict(os.environ, PYTHONPATH=str(hostile)),
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), repr(['空 白', "quote'"]))
            self.assertFalse((base / 'locked').exists())
            self.assertFalse((runtime / '__pycache__').exists())
            self.assertFalse((bundle / '__pycache__').exists())

    def test_inventory_includes_local_python_imports(self):
        local_modules = {path.stem for path in ROOT.glob('*.py')}
        included = {Path(name).stem for name in builder.RUNTIME_FILES if name.endswith('.py')}
        for name in builder.RUNTIME_FILES:
            if not name.endswith('.py') and name != 'dpane':
                continue
            source = (ROOT / 'packaging/release/application_profile.py'
                      if name == 'application_profile.py' else ROOT / name)
            tree = ast.parse(source.read_text(encoding='utf-8'), filename=name)
            imports = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name.split('.')[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imports.add(node.module.split('.')[0])
            self.assertFalse((imports & local_modules) - included,
                             f'{name} imports local modules missing from the inventory')

    def test_candidate_uses_release_profile_and_runs_without_development_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            payload = base / '配布 候補'
            builder.build_payload(payload)
            actual = {str(path.relative_to(payload)) for path in payload.rglob('*') if path.is_file()}
            self.assertEqual(actual, set(builder.RUNTIME_FILES))
            env = dict(os.environ, PYTHONPATH='', PYTHONDONTWRITEBYTECODE='1', HOME=temp,
                       XDG_CONFIG_HOME=str(base / 'config'), XDG_STATE_HOME=str(base / 'state'))
            code = ('import app, application_profile; '
                    'assert application_profile.PROFILE.config_name == "dpane"; '
                    'assert app.UI_FILE.is_file() and app.MINIMAL_UI_FILE.is_file(); '
                    'assert all(p.is_file() for p in app.ICON_FILES)')
            result = subprocess.run(['/usr/bin/python3', '-c', code], cwd=payload, env=env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([str(payload / 'dpane'), '--invalid-option'], cwd=base, env=env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse((base / 'config').exists())
            self.assertFalse((base / 'state').exists())

    def test_existing_destination_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'existing'
            target.mkdir()
            marker = target / 'keep'
            marker.write_text('keep')
            with self.assertRaises(FileExistsError):
                builder.build_payload(target)
            self.assertEqual(marker.read_text(), 'keep')
            self.assertEqual(list(target.iterdir()), [marker])

    def test_bound_config_directory_is_not_changed_by_runtime_xdg(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            payload = base / 'payload'
            configured = base / "設定 ' fixed" / 'dpane'
            builder.build_payload(payload, config_directory=configured)
            command = ['/usr/bin/python3', '-c', 'import app; print(app.settings_path())']
            for name in ('first', 'second'):
                env = dict(os.environ, HOME=str(base / name), XDG_CONFIG_HOME=str(base / name / 'config'),
                           PYTHONPATH='', PYTHONDONTWRITEBYTECODE='1')
                result = subprocess.run(command, cwd=payload, env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(configured / 'settings.json'))
            self.assertFalse(configured.exists())

    def test_config_directory_binding_refuses_relative_or_parent_paths_before_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'payload'
            for invalid in ('relative', '/tmp/../unsafe', '/tmp/\0unsafe'):
                with self.subTest(value=invalid), self.assertRaises(ValueError):
                    builder.build_payload(target, config_directory=invalid)
                self.assertFalse(target.exists())

    def test_test_entry_forwards_arguments_and_refuses_existing_main(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            payload = base / 'payload'
            builder.build_payload(payload)
            entry = base / "入口 ' name"
            entry.write_text('#!/usr/bin/python3\nimport sys\nprint(repr(sys.argv[1:]))\n')
            entry.chmod(0o700)
            builder.bind_test_entry(payload, entry)
            result = subprocess.run([str(payload / 'dpane'), 'one', '空 白'], capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), repr(['one', '空 白']))
            original = (payload / 'dpane-main').read_bytes()
            with self.assertRaises(FileExistsError):
                builder.bind_test_entry(payload, entry)
            self.assertEqual((payload / 'dpane-main').read_bytes(), original)

    def test_source_link_is_rejected_before_output_creation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'source'
            shutil.copytree(ROOT / 'ui', root / 'ui')
            for name in builder.RUNTIME_FILES:
                source = ('packaging/release/application_profile.py'
                          if name == 'application_profile.py' else name)
                target = root / source
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / source, target)
            (root / 'ui/app.js').unlink()
            (root / 'ui/app.js').symlink_to(ROOT / 'ui/app.js')
            output = Path(temp) / 'output'
            with self.assertRaises(OSError):
                builder.build_payload(output, source_root=root)
            self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
