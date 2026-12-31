"""Q6: repeat maintenance through the packaged management CLI and real GIO."""
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from tests.test_release_payload import builder
import installation_registry as registry


class FormalRepetitionTests(unittest.TestCase):
    def test_maintenance_across_candidate_selected_and_restored_states(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive = base / 'candidate.tar.gz'
            builder.build_archive_candidate(archive, version='1.0')
            with tarfile.open(archive, 'r:gz') as source:
                source.extractall(base / 'unpacked', filter='data')
            root = base / 'unpacked'
            for directory in [root, *(p for p in root.rglob('*') if p.is_dir())]:
                directory.chmod(0o700)
            bundle = root / 'dpane-candidate'
            home, config, data, system = (base / name for name in ('home', 'config', 'data', 'system'))
            for directory in (home, config, data, system, data / 'applications'):
                directory.mkdir(mode=0o700)
            apps = data / 'applications'
            (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                               'Exec=/bin/true %U\nMimeType=inode/directory;\n')
            original = b'[Default Applications]\ninode/directory=other.desktop;\n'
            target = config / 'mimeapps.list'
            target.write_bytes(original)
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
                     "os.fstat = lambda fd: normalize(real_fstat(fd))\n"
                     "real_switch = os.replace\n"
                     "def fault_switch(*a, **kw):\n"
                     "    real_switch(*a, **kw)\n"
                     "    if os.environ.get('DPANE_TEST_FAULT') == 'switched' and a[0] == 'current.next': os._exit(73)\n"
                     "os.replace = fault_switch\n"
                     "from dpane_rebind import rebind_prune\n"
                     "real_remove_remaining = rebind_prune.remove_remaining\n"
                     "def interrupted_prune(*args, **kwargs):\n"
                     "    if os.environ.get('DPANE_TEST_FAULT') == 'prune-plan': os._exit(73)\n"
                     "    if os.environ.get('DPANE_TEST_FAULT') == 'prune-remove-error':\n"
                     "        def fail_unlink(*a, **kw): raise OSError('injected deletion failure')\n"
                     "        os.unlink = fail_unlink\n"
                     "    if os.environ.get('DPANE_TEST_FAULT') == 'prune-partial':\n"
                     "        real_unlink = os.unlink\n"
                     "        def unlink(*a, **kw):\n"
                     "            real_unlink(*a, **kw)\n"
                     "            os._exit(73)\n"
                     "        os.unlink = unlink\n"
                     "    result = real_remove_remaining(*args, **kwargs)\n"
                     "    if os.environ.get('DPANE_TEST_FAULT') == 'prune-all': os._exit(73)\n"
                     "    return result\n"
                     "rebind_prune.remove_remaining = interrupted_prune\n"
                     "import installation_registry\n"
                     "real_remove_rebind = installation_registry.RegistryHandle.remove_rebind\n"
                     "def interrupted_cleanup(h, name, expected):\n"
                     "    real_remove_rebind(h, name, expected)\n"
                     "    if os.environ.get('DPANE_TEST_FAULT') == 'cleanup' and name == installation_registry.REBIND_SOURCE: os._exit(73)\n"
                     "installation_registry.RegistryHandle.remove_rebind = interrupted_cleanup\n"
                     "from dpane_rebind import rebind_journal\n"
                     "real_publish = rebind_journal.RebindJournal.publish\n"
                     "def fault_publish(j, verify):\n"
                     "    if os.environ.get('DPANE_TEST_FAULT') == 'prune-published':\n"
                     "        real_publish(j, verify)\n"
                     "        os._exit(73)\n"
                     "    if os.environ.get('DPANE_TEST_FAULT') != 'commit-sync': return real_publish(j, verify)\n"
                     "    real_replace, real_fsync = os.replace, os.fsync\n"
                     "    state = [False]\n"
                     "    def replace(*a, **kw):\n"
                     "        real_replace(*a, **kw)\n"
                     "        if a[0] == 'operation.transition': state[0] = True\n"
                     "    def fsync(fd):\n"
                     "        if state[0] and fd == j.h.registry: raise OSError('injected sync failure')\n"
                     "        return real_fsync(fd)\n"
                     "    os.replace, os.fsync = replace, fsync\n"
                     "    try: return real_publish(j, verify)\n"
                     "    finally: os.replace, os.fsync = real_replace, real_fsync\n"
                     "rebind_journal.RebindJournal.publish = fault_publish\n")
            admin.write_text(admin.read_text().replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
            env = dict(os.environ, HOME=str(home), PYTHONPATH='', XDG_CONFIG_HOME=str(config),
                       XDG_DATA_HOME=str(data), XDG_CONFIG_DIRS=str(system), XDG_DATA_DIRS=str(system),
                       XDG_CACHE_HOME=str(base / 'cache'), XDG_CURRENT_DESKTOP='XFCE', GIO_USE_VFS='local',
                       DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-q6')
            def run(*args):
                result = subprocess.run([str(admin), *args], cwd=base, env=env,
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, f'{args}: {result.stderr}')
            def effective():
                result = subprocess.run(['/usr/bin/python3', '-c',
                    'from gi.repository import Gio; a=Gio.AppInfo.get_default_for_type("inode/directory",False); print(a.get_id() if a else "")'],
                    cwd=base, env=env, capture_output=True, text=True, timeout=20, check=True)
                return result.stdout.strip()
            def stable():
                self.assertEqual((area / registry.REBIND_REGISTRATION).read_bytes(), registration)
                self.assertFalse((area / registry.REBIND_JOURNAL).exists())
            subprocess.run(['/usr/bin/update-desktop-database', str(apps)], env=env, check=True)
            self.assertEqual(effective(), 'other.desktop')
            run('install', '--version', '1.0')
            run('register-candidate')
            self.assertEqual(effective(), 'other.desktop')
            area = home / '.local/state/dpane-installation-records'
            registration = (area / registry.REBIND_REGISTRATION).read_bytes()
            initial_settings = target.read_bytes()
            prior_committed = (area / registry.COMMITTED).read_bytes()
            partial = area / registry.REBIND_JOURNAL
            partial.write_bytes(b'partial journal')
            partial.chmod(0o600)
            blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=60)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
            self.assertEqual(partial.read_bytes(), b'partial journal')
            self.assertEqual(target.read_bytes(), initial_settings)
            self.assertEqual((area / registry.COMMITTED).read_bytes(), prior_committed)
            self.assertEqual((area / registry.REBIND_REGISTRATION).read_bytes(), registration)
            partial.unlink()
            unknown = area / 'unrecognized-record'
            unknown.write_bytes(b'not managed')
            unknown.chmod(0o600)
            blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=60)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
            self.assertEqual(unknown.read_bytes(), b'not managed')
            self.assertEqual(target.read_bytes(), initial_settings)
            self.assertEqual((area / registry.COMMITTED).read_bytes(), prior_committed)
            unknown.unlink()
            for name in (registry.REBIND_REGISTRATION, registry.COMMITTED):
                record = area / name
                saved = record.read_bytes()
                record.write_bytes(b'{broken')
                blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                         capture_output=True, text=True, timeout=60)
                self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
                self.assertEqual(record.read_bytes(), b'{broken')
                self.assertEqual(target.read_bytes(), initial_settings)
                record.write_bytes(saved)
            recorded = area / registry.REBIND_REGISTRATION
            saved_record = base / 'test-saved-registration'
            recorded.rename(saved_record)
            recorded.write_bytes(registration)
            recorded.chmod(0o600)
            blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=60)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
            self.assertEqual(recorded.read_bytes(), registration)
            recorded.unlink()
            saved_record.rename(recorded)
            pending = area / registry.PENDING
            pending.write_bytes(prior_committed)
            pending.chmod(0o600)
            blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=60)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
            self.assertEqual(pending.read_bytes(), prior_committed)
            pending.unlink()
            saved_config = base / 'saved-config'
            config.rename(saved_config)
            config.mkdir(mode=0o700)
            blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=60)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
            self.assertEqual((saved_config / 'mimeapps.list').read_bytes(), initial_settings)
            config.rmdir()
            saved_config.rename(config)
            current_link = home / '.local/lib/dpane/runtime/current'
            saved_link = base / 'saved-current'
            current_link.rename(saved_link)
            current_link.symlink_to('versions/unknown')
            blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=60)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
            self.assertEqual(os.readlink(current_link), 'versions/unknown')
            self.assertEqual(target.read_bytes(), initial_settings)
            current_link.unlink()
            saved_link.rename(current_link)
            higher = config / 'xfce-mimeapps.list'
            higher.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
            higher.chmod(0o600)
            blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=60)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
            self.assertEqual(higher.read_bytes(), b'[Default Applications]\ninode/directory=other.desktop;\n')
            self.assertEqual(target.read_bytes(), initial_settings)
            self.assertEqual((area / registry.COMMITTED).read_bytes(), prior_committed)
            higher.unlink()
            temporary = config / ('.dpane-mime-restore-' + 'a' * 32)
            temporary.write_bytes(b'unrecorded')
            temporary.chmod(0o600)
            blocked = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base, env=env,
                                     capture_output=True, text=True, timeout=60)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
            self.assertEqual(temporary.read_bytes(), b'unrecorded')
            self.assertEqual(target.read_bytes(), initial_settings)
            temporary.unlink()
            unrelated = b'# external change\n'
            with target.open('ab') as stream:
                stream.write(unrelated)
            requirements = bundle / 'runtime/candidate-requirements.json'
            def update(version, fail_sync=False, interrupt_switch=False, interrupt_cleanup=False):
                value = json.loads(requirements.read_text())
                value['version'] = version
                requirements.write_text(json.dumps(value))
                if interrupt_switch:
                    stopped = subprocess.run([str(admin), 'update', '--version', version], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT='switched'), capture_output=True, text=True, timeout=60)
                    self.assertEqual(stopped.returncode, 73, stopped.stderr)
                    self.assertTrue((area / registry.REBIND_JOURNAL).exists())
                    self.assertEqual((area / registry.REBIND_REGISTRATION).read_bytes(), registration)
                if interrupt_cleanup:
                    stopped = subprocess.run([str(admin), 'update', '--version', version], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT='cleanup'), capture_output=True, text=True, timeout=60)
                    self.assertEqual(stopped.returncode, 73, stopped.stderr)
                    self.assertEqual((area / registry.REBIND_REGISTRATION).read_bytes(), registration)
                if fail_sync:
                    failed = subprocess.run([str(admin), 'update', '--version', version], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT='commit-sync'), capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(failed.returncode, 0, failed.stdout)
                    self.assertTrue((area / registry.REBIND_JOURNAL).exists())
                    self.assertEqual((area / registry.REBIND_REGISTRATION).read_bytes(), registration)
                run('update', '--version', version)
                stable()
            update('1.1')
            replacement = config / 'external-replacement'
            replacement.write_bytes(target.read_bytes() + b'# replaced safely\n')
            replacement.chmod(0o600)
            os.replace(replacement, target)
            unrelated += b'# replaced safely\n'
            run('set-default-file-manager')
            default_record = (area / registry.REBIND_DEFAULT).read_bytes()
            self.assertEqual(effective(), 'io.github.tuyomori_cyber.Dpane.desktop')
            value = json.loads(requirements.read_text())
            value['version'] = '1.2'
            requirements.write_text(json.dumps(value))
            selected_settings = target.read_bytes()
            changed_settings = selected_settings.replace(b'inode/directory=io.github.tuyomori_cyber.Dpane.desktop;',
                                                        b'inode/directory=unknown.desktop;', 1)
            self.assertNotEqual(selected_settings, changed_settings)
            target.write_bytes(changed_settings)
            committed = area / registry.COMMITTED
            prior_committed = committed.read_bytes()
            conflict = subprocess.run([str(admin), 'update', '--version', '1.2'], cwd=base, env=env,
                                      capture_output=True, text=True, timeout=60)
            self.assertNotEqual(conflict.returncode, 0, conflict.stdout)
            self.assertEqual(target.read_bytes(), changed_settings)
            self.assertEqual(committed.read_bytes(), prior_committed)
            self.assertEqual((area / registry.REBIND_REGISTRATION).read_bytes(), registration)
            target.write_bytes(selected_settings)
            update('1.2', interrupt_switch=True)
            self.assertEqual((area / registry.REBIND_DEFAULT).read_bytes(), default_record)
            interrupted = subprocess.run([str(admin), 'prune', '--version', '1.0'], cwd=base,
                env=dict(env, DPANE_TEST_FAULT='prune-plan'), capture_output=True, text=True, timeout=60)
            self.assertEqual(interrupted.returncode, 73, interrupted.stderr)
            self.assertTrue((area / registry.REBIND_JOURNAL).exists())
            failed = subprocess.run([str(admin), 'prune', '--version', '1.0'], cwd=base,
                env=dict(env, DPANE_TEST_FAULT='prune-remove-error'), capture_output=True, text=True, timeout=60)
            self.assertNotEqual(failed.returncode, 0, failed.stdout)
            self.assertTrue((area / registry.REBIND_JOURNAL).exists())
            interrupted = subprocess.run([str(admin), 'prune', '--version', '1.0'], cwd=base,
                env=dict(env, DPANE_TEST_FAULT='prune-partial'), capture_output=True, text=True, timeout=60)
            self.assertEqual(interrupted.returncode, 73, interrupted.stderr)
            self.assertTrue((area / registry.REBIND_JOURNAL).exists())
            run('prune', '--version', '1.0')
            stable()
            self.assertEqual((area / registry.REBIND_DEFAULT).read_bytes(), default_record)
            update('1.3', fail_sync=True)
            run('restore-default-file-manager')
            self.assertEqual(effective(), 'other.desktop')
            update('1.4', interrupt_cleanup=True)
            stopped = subprocess.run([str(admin), 'prune', '--version', '1.1'], cwd=base,
                env=dict(env, DPANE_TEST_FAULT='prune-all'), capture_output=True, text=True, timeout=60)
            self.assertEqual(stopped.returncode, 73, stopped.stderr)
            run('prune', '--version', '1.1')
            stable()
            stopped = subprocess.run([str(admin), 'prune', '--version', '1.2'], cwd=base,
                env=dict(env, DPANE_TEST_FAULT='prune-published'), capture_output=True, text=True, timeout=60)
            self.assertEqual(stopped.returncode, 73, stopped.stderr)
            run('prune', '--version', '1.2')
            stable()
            run('set-default-file-manager')
            selected = target.read_bytes()
            start = selected.index(b'inode/directory=')
            end = selected.index(b'\n', start)
            external = selected[:start] + b'inode/directory=other.desktop;' + selected[end:]
            self.assertNotEqual(selected, external)
            target.write_bytes(external)
            self.assertEqual(effective(), 'other.desktop')
            external_restore = subprocess.run([str(admin), 'restore-default-file-manager'], cwd=base,
                env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(external_restore.returncode, 0,
                             f'{external_restore.stderr} settings={target.read_bytes()!r}')
            self.assertEqual(effective(), 'other.desktop')
            run('restore-candidate-registration')
            self.assertEqual(target.read_bytes(), original + b'[Added Associations]\n' + unrelated)
            self.assertEqual(effective(), 'other.desktop')
            run('uninstall')

    def test_initial_mime_conditions_through_packaged_cli(self):
        for case in ('implicit-absent', 'implicit-unrelated', 'explicit-user', 'explicit-lower', 'absent-external', 'fail-default', 'fail-journal', 'fail-pending', 'fail-target', 'fail-cleanup', 'fail-register-link'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                archive = base / 'candidate.tar.gz'
                builder.build_archive_candidate(archive, version='1.0')
                with tarfile.open(archive, 'r:gz') as source:
                    source.extractall(base / 'unpacked', filter='data')
                root = base / 'unpacked'
                for directory in [root, *(p for p in root.rglob('*') if p.is_dir())]:
                    directory.chmod(0o700)
                home, config, data, system, system_data = (base / name for name in
                    ('home', 'config', 'data', 'system', 'system-data'))
                for directory in (home, config, data, system, system_data, data / 'applications',
                                  system_data / 'applications'):
                    directory.mkdir(mode=0o700)
                apps = system_data / 'applications'
                (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                    'Exec=/bin/true %U\nMimeType=inode/directory;\n')
                target = config / 'mimeapps.list'
                initial = {'implicit-absent': None,
                           'implicit-unrelated': b'[Default Applications]\ntext/plain=editor.desktop;\n',
                           'explicit-user': b'[Default Applications]\ninode/directory=other.desktop;\n',
                           'explicit-lower': None,
                           'absent-external': None,
                           'fail-default': b'[Default Applications]\ninode/directory=other.desktop;\n',
                           'fail-journal': b'[Default Applications]\ninode/directory=other.desktop;\n',
                           'fail-pending': b'[Default Applications]\ninode/directory=other.desktop;\n',
                           'fail-target': b'[Default Applications]\ninode/directory=other.desktop;\n',
                           'fail-cleanup': b'[Default Applications]\ninode/directory=other.desktop;\n',
                           'fail-register-link': b'[Default Applications]\ninode/directory=other.desktop;\n'}[case]
                if initial is not None:
                    target.write_bytes(initial)
                    target.chmod(0o600)
                if case == 'explicit-lower':
                    lower = system / 'mimeapps.list'
                    lower.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
                    lower.chmod(0o600)
                admin = root / 'dpane-candidate/admin/dpane-admin'
                setup = ("import installation_paths, os\nfrom types import SimpleNamespace\n"
                         f"installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(home)!r})\n"
                         "real_stat, real_fstat = os.stat, os.fstat\n"
                         "mapped_uid = real_stat('/').st_uid\n"
                         "def normalize(info):\n"
                         "    if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:\n"
                         "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                         "    return info\n"
                         "os.stat = lambda *a, **kw: normalize(real_stat(*a, **kw))\n"
                         "os.fstat = lambda fd: normalize(real_fstat(fd))\n"
                         "real_replace, real_unlink, real_link = os.replace, os.unlink, os.link\n"
                         "def fault_link(*args, **kwargs):\n"
                         "    if os.environ.get('DPANE_TEST_FAULT') == 'fail-register-link' and args[1] == 'io.github.tuyomori_cyber.Dpane.desktop': raise OSError('injected link failure')\n"
                         "    return real_link(*args, **kwargs)\n"
                         "os.link = fault_link\n"
                         "def fault_replace(*args, **kwargs):\n"
                         "    if os.environ.get('DPANE_TEST_FAULT') == 'fail-target' and args[1] == 'mimeapps.list': raise OSError('injected replacement failure')\n"
                         "    real_replace(*args, **kwargs)\n"
                         "    if os.environ.get('DPANE_TEST_FAULT') == 'settings-replaced' and args[1] == 'mimeapps.list': os._exit(73)\n"
                         "def fault_unlink(*args, **kwargs):\n"
                         "    real_unlink(*args, **kwargs)\n"
                         "    if os.environ.get('DPANE_TEST_FAULT') == 'candidate-removed' and args[0] == 'io.github.tuyomori_cyber.Dpane.desktop': os._exit(73)\n"
                         "os.replace, os.unlink = fault_replace, fault_unlink\n"
                         "import installation_registry\n"
                         "real_create = installation_registry.RegistryHandle.create\n"
                         "def fault_create(h, name, data):\n"
                         "    fault = os.environ.get('DPANE_TEST_FAULT')\n"
                         "    if (fault, name) in (('fail-default', installation_registry.REBIND_DEFAULT), ('fail-journal', installation_registry.REBIND_JOURNAL), ('fail-pending', installation_registry.PENDING)): raise OSError('injected write failure')\n"
                         "    return real_create(h, name, data)\n"
                         "installation_registry.RegistryHandle.create = fault_create\n"
                         "real_remove_rebind = installation_registry.RegistryHandle.remove_rebind\n"
                         "def fault_remove_rebind(h, name, expected):\n"
                         "    if os.environ.get('DPANE_TEST_FAULT') == 'fail-cleanup' and name == installation_registry.REBIND_JOURNAL: raise OSError('injected deletion failure')\n"
                         "    real_remove_rebind(h, name, expected)\n"
                         "    if os.environ.get('DPANE_TEST_FAULT') == 'retire-r' and name == installation_registry.REBIND_REGISTRATION: os._exit(73)\n"
                         "installation_registry.RegistryHandle.remove_rebind = fault_remove_rebind\n")
                admin.write_text(admin.read_text().replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
                env = dict(os.environ, HOME=str(home), PYTHONPATH='', XDG_CONFIG_HOME=str(config),
                           XDG_DATA_HOME=str(data), XDG_CONFIG_DIRS=str(system), XDG_DATA_DIRS=str(system_data),
                           XDG_CACHE_HOME=str(base / 'cache'), XDG_CURRENT_DESKTOP='XFCE', GIO_USE_VFS='local',
                           DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-q6')
                def run(*args):
                    result = subprocess.run([str(admin), *args], cwd=base, env=env,
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, f'{case} {args}: {result.stderr}')
                def effective():
                    result = subprocess.run(['/usr/bin/python3', '-c',
                        'from gi.repository import Gio; a=Gio.AppInfo.get_default_for_type("inode/directory",False); print(a.get_id() if a else "")'],
                        cwd=base, env=env, capture_output=True, text=True, timeout=20, check=True)
                    return result.stdout.strip()
                subprocess.run(['/usr/bin/update-desktop-database', str(apps)], env=env, check=True)
                self.assertEqual(effective(), 'other.desktop')
                run('install', '--version', '1.0')
                if case == 'fail-register-link':
                    area = home / '.local/state/dpane-installation-records'
                    before = (area / registry.COMMITTED).read_bytes()
                    failed = subprocess.run([str(admin), 'register-candidate'], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT=case), capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(failed.returncode, 0, failed.stdout)
                    self.assertEqual((area / registry.COMMITTED).read_bytes(), before)
                    self.assertTrue((area / registry.REBIND_REGISTRATION).exists())
                    self.assertTrue((area / registry.REBIND_JOURNAL).exists())
                    self.assertFalse((data / 'applications/io.github.tuyomori_cyber.Dpane.desktop').exists())
                    self.assertEqual(effective(), 'other.desktop')
                    continue
                if case == 'explicit-user':
                    stopped = subprocess.run([str(admin), 'register-candidate'], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT='settings-replaced'), capture_output=True, text=True, timeout=60)
                    self.assertEqual(stopped.returncode, 73, stopped.stderr)
                run('register-candidate')
                self.assertEqual(effective(), 'other.desktop')
                if case == 'absent-external':
                    with target.open('ab') as stream:
                        stream.write(b'\n[Other]\n# added externally\ntext/plain=editor.desktop;\n')
                subprocess.run(['/usr/bin/update-desktop-database', str(data / 'applications')], env=env, check=True)
                self.assertEqual(effective(), 'other.desktop')
                if case.startswith('fail-'):
                    area = home / '.local/state/dpane-installation-records'
                    previous = (area / registry.COMMITTED).read_bytes()
                    saved_registration = (area / registry.REBIND_REGISTRATION).read_bytes()
                    settings_before = target.read_bytes()
                    failed = subprocess.run([str(admin), 'set-default-file-manager'], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT=case), capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(failed.returncode, 0, failed.stdout)
                    if case in ('fail-pending', 'fail-cleanup'):
                        self.assertTrue((area / registry.REBIND_JOURNAL).exists())
                        self.assertTrue((area / registry.REBIND_DEFAULT).exists())
                        self.assertEqual(effective(), 'io.github.tuyomori_cyber.Dpane.desktop')
                    else:
                        self.assertEqual(target.read_bytes(), settings_before)
                        self.assertEqual(effective(), 'other.desktop')
                        if case == 'fail-target':
                            self.assertTrue((area / registry.REBIND_JOURNAL).exists())
                    if case == 'fail-cleanup':
                        self.assertNotEqual((area / registry.COMMITTED).read_bytes(), previous)
                    else:
                        self.assertEqual((area / registry.COMMITTED).read_bytes(), previous)
                    self.assertEqual((area / registry.REBIND_REGISTRATION).read_bytes(), saved_registration)
                    continue
                run('set-default-file-manager')
                self.assertEqual(effective(), 'io.github.tuyomori_cyber.Dpane.desktop')
                if case == 'absent-external':
                    selected = target.read_bytes()
                    start = selected.index(b'inode/directory=')
                    end = selected.index(b'\n', start)
                    target.write_bytes(selected[:start] + b'inode/directory=other.desktop;' + selected[end:])
                    self.assertEqual(effective(), 'other.desktop')
                if case == 'explicit-user':
                    stopped = subprocess.run([str(admin), 'restore-default-file-manager'], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT='settings-replaced'), capture_output=True, text=True, timeout=60)
                    self.assertEqual(stopped.returncode, 73, stopped.stderr)
                run('restore-default-file-manager')
                self.assertEqual(effective(), 'other.desktop')
                if case == 'explicit-user':
                    stopped = subprocess.run([str(admin), 'restore-candidate-registration'], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT='candidate-removed'), capture_output=True, text=True, timeout=60)
                    self.assertEqual(stopped.returncode, 73, stopped.stderr)
                    stopped = subprocess.run([str(admin), 'restore-candidate-registration'], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT='settings-replaced'), capture_output=True, text=True, timeout=60)
                    self.assertEqual(stopped.returncode, 73, stopped.stderr)
                    stopped = subprocess.run([str(admin), 'restore-candidate-registration'], cwd=base,
                        env=dict(env, DPANE_TEST_FAULT='retire-r'), capture_output=True, text=True, timeout=60)
                    self.assertEqual(stopped.returncode, 73, stopped.stderr)
                run('restore-candidate-registration')
                self.assertEqual(effective(), 'other.desktop')
                if case == 'absent-external':
                    self.assertIn(b'# added externally\ntext/plain=editor.desktop;', target.read_bytes())
                    self.assertIn(b'inode/directory=other.desktop;', target.read_bytes())
                else:
                    self.assertEqual(target.read_bytes() if target.exists() else None, initial)
                run('uninstall')
