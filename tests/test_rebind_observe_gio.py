"""R preparation against an isolated XDG environment and real GIO."""
import os
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

import installation_registry as registry
import installation_launch as launch
import tests.test_installation_registry as registry_tests
from tests.test_installation_operation import record
from tests.experiments import (rebind_restoration as restoration, rebind_state, rebind_journal as journal,
                               rebind_update_operation as update, rebind_prune_operation as prune)


@unittest.skipUnless(shutil.which('update-desktop-database') and Path('/usr/bin/python3').is_file(),
                     '隔離GIOの試験ツールがありません')
class RegistrationObservationTests(unittest.TestCase):
    setUp = registry_tests.RegistryTests.setUp

    def setup_xdg(self):
        config = self.home / '.config'
        system_config = self.home / 'system-config'
        system_data = self.home / 'system-data'
        data = self.home / 'data'
        cache = self.home / 'cache'
        for directory in (config, system_config, system_data, cache, data / 'applications',
                          system_data / 'applications'):
            directory.mkdir(mode=0o700)
        other = system_data / 'applications/other.desktop'
        other.write_text('[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true %U\n'
                         'MimeType=inode/directory;\n')
        env = {'HOME': str(self.home), 'XDG_CONFIG_HOME': str(config), 'XDG_CONFIG_DIRS': str(system_config),
               'XDG_DATA_HOME': str(data), 'XDG_DATA_DIRS': str(system_data), 'XDG_CACHE_HOME': str(cache),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'GIO_USE_VFS': 'local',
               'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated-test'}
        return config, data, system_data, env

    def test_no_explicit_default_is_observed_without_modifying_settings(self):
        config, data, system_data, env = self.setup_xdg()
        with patch.dict(os.environ, env):
            subprocess.run(['update-desktop-database', str(system_data / 'applications')], check=True,
                           capture_output=True, env=os.environ.copy())
            with registry.initialize():
                pass
            with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
                ref, after, observation = restoration.observe_and_prepare_registration(h, 'dpane-test.desktop')
                self.assertEqual(observation['effective_id'], 'other.desktop')
                self.assertIsNone(observation['config'])
                self.assertFalse((config / 'mimeapps.list').exists())
                self.assertFalse((data / 'applications/dpane-test.desktop').exists())
                value, before, protected, saved_after = restoration.read_registration(h, ref)
                self.assertTrue(value['guard'])
                self.assertIsNone(before)
                self.assertIn(b'other.desktop;', protected)
                self.assertIn(b'dpane-test.desktop;', after)
                self.assertEqual(after, saved_after)

    def test_explicit_default_is_observed_and_preserved(self):
        config, data, system_data, env = self.setup_xdg()
        before = b'[Default Applications]\ninode/directory=other.desktop;\n[Other]\ntext/plain=editor.desktop;\n'
        target = config / 'mimeapps.list'
        target.write_bytes(before)
        target.chmod(0o600)
        with patch.dict(os.environ, env):
            subprocess.run(['update-desktop-database', str(system_data / 'applications')], check=True,
                           capture_output=True, env=os.environ.copy())
            with registry.initialize():
                pass
            with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
                ref, after, observation = restoration.observe_and_prepare_registration(h, 'dpane-test.desktop')
                self.assertEqual(observation['effective_id'], 'other.desktop')
                self.assertEqual(target.read_bytes(), before)
                value, saved, protected, saved_after = restoration.read_registration(h, ref)
                self.assertFalse(value['guard'])
                self.assertEqual(saved, before)
                self.assertEqual(protected, before)
                self.assertEqual(after, saved_after)
                self.assertIn(b'text/plain=editor.desktop;', after)

    def test_current_candidate_and_default_verified_with_real_gio(self):
        config, data, system_data, env = self.setup_xdg()
        with patch.dict(os.environ, env):
            subprocess.run(['update-desktop-database', str(system_data / 'applications')], check=True,
                           capture_output=True, env=os.environ.copy())
            with registry.initialize():
                pass
            with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
                reg_ref, associated, observed = restoration.observe_and_prepare_registration(h, 'dpane-test.desktop')
                candidate = data / 'applications/dpane-test.desktop'
                candidate_bytes = (b'[Desktop Entry]\nType=Application\nName=Dpane\nExec=/bin/true %U\n'
                                   b'MimeType=inode/directory;\n')
                candidate.write_bytes(candidate_bytes)
                candidate.chmod(0o600)
                target = config / 'mimeapps.list'
                target.write_bytes(associated)
                target.chmod(0o600)
                subprocess.run(['update-desktop-database', str(data / 'applications')], check=True,
                               capture_output=True, env=os.environ.copy())
                info = candidate.stat()
                candidate_ref = {'desktop_id': candidate.name, 'sha256': hashlib.sha256(candidate_bytes).hexdigest(),
                                 'identity': [info.st_dev, info.st_ino, 0o600],
                                 'parent_identity': observed['desktop_parent_identity']}
                current = record('mime-change')
                current['mime_recovery'] = {'schema': 8, 'format': 'dpane-current-rebind', 'state': 'candidate',
                    'target_directory': str(config), 'file_name': 'mimeapps.list', 'registration': reg_ref,
                    'default': None, 'candidate': candidate_ref,
                    'seal': {'name': registry.REBIND_SEAL, 'sha256': 'a' * 64, 'identity': [1, 1]}}
                self.assertTrue(rebind_state.verify_active(h, current, candidate_bytes))
                target.write_bytes(associated + b'\n[Other]\ntext/plain=editor.desktop;\n')
                self.assertTrue(rebind_state.verify_active(h, current, candidate_bytes))
                # Prepare a real isolated version tree. R/C/J is exercised
                # below, but setting publication remains test-fixture setup.
                runtime = self.home / 'runtime'
                versions = runtime / 'versions'
                runtime.mkdir(mode=0o700)
                versions.mkdir(mode=0o700)
                old_version = versions / '1.0'
                old_version.mkdir(mode=0o700)
                (old_version / 'payload').write_bytes(b'old')
                (old_version / 'payload').chmod(0o700)
                old_fd = os.open(old_version, launch.DIR_FLAGS)
                try:
                    old_files = launch._manifest(old_fd)
                finally:
                    os.close(old_fd)
                marker = old_version / launch.MARKER
                marker.write_text(json.dumps({'schema': 1, 'version': '1.0', 'files': old_files}))
                marker.chmod(0o600)
                (runtime / 'current').symlink_to('versions/1.0')
                runtime_fd = os.open(runtime, launch.DIR_FLAGS)
                versions_fd = os.open(versions, launch.DIR_FLAGS)
                self.addCleanup(os.close, runtime_fd)
                self.addCleanup(os.close, versions_fd)
                current['runtime_files'] = old_files
                h.create(registry.COMMITTED, journal._encode(current))
                reg_names = [restoration.R_REG_GUARD, restoration.R_REG_AFTER]
                expected_reg = h.read(registry.REBIND_REGISTRATION)
                def parents():
                    if (os.fstat(runtime_fd).st_ino != runtime.stat().st_ino
                            or os.fstat(versions_fd).st_ino != versions.stat().st_ino):
                        raise RuntimeError('parent changed')
                def verify_current(*_):
                    value = json.loads(h.read(registry.COMMITTED)[0])
                    return rebind_state.verify_active(h, value, candidate_bytes)
                def do_update(version, retained):
                    source = self.home / ('candidate-' + version)
                    source.mkdir(mode=0o700)
                    (source / 'payload').write_text('version ' + version)
                    (source / 'payload').chmod(0o700)
                    fd = os.open(source, launch.DIR_FLAGS)
                    try:
                        inventory = launch._manifest(fd, source=True)
                    finally:
                        os.close(fd)
                    old = json.loads(h.read(registry.COMMITTED)[0])
                    contract = dict(old['contract'], version=version)
                    update.begin(h, runtime_fd, versions_fd, source, version, contract, inventory,
                                 parents, verify_current)
                    update.resume(h, runtime_fd, versions_fd, parents, verify_current, retained_names=retained)
                do_update('1.1', reg_names)
                reg_value, _, _, _ = restoration.read_registration(h, reg_ref)
                context = dict(reg_value['context'], file_identity=[target.stat().st_dev, target.stat().st_ino, 0o600])
                default_ref, selected = restoration.prepare_default(h, reg_ref, target.read_bytes(), context,
                                                                    lambda *_: True)
                target.write_bytes(selected)
                current['mime_recovery']['state'] = 'dpane-default'
                current['mime_recovery']['default'] = default_ref
                self.assertTrue(rebind_state.verify_active(h, current, candidate_bytes))
                default_names = [restoration.R_DEFAULT_BEFORE, restoration.R_DEFAULT_AFTER]
                def commit_state(state, default, retained, cleanup=()):
                    raw = h.read(registry.COMMITTED)[0]
                    value = json.loads(raw)
                    value['operation'] = 'mime-change'
                    value['prune'] = None
                    value['previous'] = {'sha256': hashlib.sha256(raw).hexdigest()}
                    value['mime_recovery']['state'] = state
                    value['mime_recovery']['default'] = default
                    value['mime_recovery'].pop('seal')
                    candidate_state = dict(value, mime_recovery=dict(value['mime_recovery'],
                        seal={'name': registry.REBIND_SEAL, 'sha256': 'a' * 64, 'identity': [1, 1]}))
                    def verify_next(*_):
                        return rebind_state.verify_active(h, candidate_state, candidate_bytes)
                    j = journal.RebindJournal(h)
                    j.begin('test-setting', {}, verify_next)
                    j.stage(value, list(cleanup), {}, verify_next, retained_names=retained)
                    j.publish(verify_next)
                    j.finish(verify_next)
                commit_state('dpane-default', default_ref, reg_names + default_names)
                do_update('1.2', reg_names + default_names)
                prune.begin(h, versions_fd, '1.0', parents, verify_current)
                prune.resume(h, versions_fd, parents, verify_current, retained_names=reg_names + default_names)
                restored = restoration.plan_default_release(h, default_ref, target.read_bytes())
                target.write_bytes(restored.content)
                commit_state('candidate', None, reg_names, [registry.REBIND_DEFAULT] + default_names)
                do_update('1.3', reg_names)
                prune.begin(h, versions_fd, '1.1', parents, verify_current)
                prune.resume(h, versions_fd, parents, verify_current, retained_names=reg_names)
                self.assertEqual(h.read(registry.REBIND_REGISTRATION), expected_reg)
                self.assertEqual(json.loads(h.read(registry.COMMITTED)[0])['contract']['version'], '1.3')
                candidate.rename(data / 'applications/saved.desktop')
                candidate.write_bytes(candidate_bytes)
                candidate.chmod(0o600)
                with self.assertRaises(rebind_state.StateError):
                    verify_current()
