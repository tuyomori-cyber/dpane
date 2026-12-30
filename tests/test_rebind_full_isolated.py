"""Full isolated R/C/J experiment with formal layout and actual GIO."""
import json
import os
import subprocess
import unittest
from unittest.mock import patch

import candidate_desktop
import installation_install as installation
import installation_paths as paths
import installation_registry as registry
import mime_recovery
import tests.test_formal_installation as formal_tests
from tests.experiments import (rebind_journal as journal, rebind_restoration as restoration, rebind_register_operation as registration,
    rebind_default_operation as default, rebind_update_operation as update,
    rebind_prune_operation as prune, rebind_retire_operation as retire,
    rebind_layout as layout_verify, rebind_state)


class FullIsolatedRebindTests(unittest.TestCase):
    setUp = formal_tests.FormalInstallationTests.setUp
    _candidate = formal_tests.FormalInstallationTests._candidate

    def test_register_repeat_maintenance_default_release_and_retire(self):
        config = self.home / '.config'
        data = self.home / 'data'
        system_config = self.home / 'system-config'
        system_data = self.home / 'system-data'
        cache = self.home / 'cache'
        for directory in (config, data, system_config, system_data, cache, data / 'applications',
                          system_data / 'applications'):
            directory.mkdir(mode=0o700)
        (system_data / 'applications/other.desktop').write_text(
            '[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        env = {'HOME': str(self.home), 'XDG_CONFIG_HOME': str(config), 'XDG_CONFIG_DIRS': str(system_config),
               'XDG_DATA_HOME': str(data), 'XDG_DATA_DIRS': str(system_data), 'XDG_CACHE_HOME': str(cache),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'GIO_USE_VFS': 'local',
               'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated-test'}
        def refresh(path):
            subprocess.run(['update-desktop-database', path], check=True, capture_output=True,
                           env=os.environ.copy())
        with patch.dict(os.environ, env):
            refresh(str(system_data / 'applications'))
            instance = installation.FormalInstaller(self.payload, self.entry)
            instance.install('1.0')
            settings_dir = config / 'dpane'
            settings_dir.mkdir(mode=0o700)
            settings = settings_dir / 'settings.json'
            settings.write_text('{"scale":100}\n')
            settings.chmod(0o600)
            layout = paths.release_layout()
            desktop = candidate_desktop._expected(layout)
            parent = paths.open_release_directory(layout.parent)
            forwarder = paths.open_release_directory(layout.forwarder_dir)
            self.addCleanup(os.close, parent)
            self.addCleanup(os.close, forwarder)
            runtime = os.open('runtime', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            versions = os.open('versions', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=runtime)
            self.addCleanup(os.close, runtime)
            self.addCleanup(os.close, versions)
            def parents():
                instance._check_prune_parents(layout, parent, runtime, versions)
                paths.verify_release_directory_path(layout.forwarder_dir, forwarder)
            with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
                def basic_verify(phase, data):
                    if phase == 'registration-progress' or phase == 'retirement-progress':
                        value = data['record']
                    elif phase == 'after' and isinstance(data, dict) and 'context' in data:
                        value = json.loads(h.read(registry.COMMITTED)[0])
                    else:
                        value = data
                    return layout_verify.verify(value, parent, forwarder)
                r, _, observed = restoration.observe_and_prepare_registration(h, mime_recovery.DESKTOP_ID)
                registration.begin(h, r, observed, desktop, basic_verify)
                registration.resume(h, desktop, refresh, basic_verify)
                reg_saved = h.read(registry.REBIND_REGISTRATION)
                reg_names = [restoration.R_REG_GUARD, restoration.R_REG_AFTER]
                def maintenance_verify(phase, data):
                    updating = pruning = None
                    if phase == 'before':
                        value = data
                    elif phase in ('staged', 'resume-update', 'switch', 'after-update'):
                        value, updating = data['old'], data['evidence']
                    elif phase in ('resume-prune', 'after-prune'):
                        value, pruning = data['record'], data['evidence']
                    elif phase == 'before-publication':
                        value = data['next']
                    elif phase in ('publish', 'cleanup'):
                        value = data['record']
                    else:
                        return False
                    if 'seal' not in value['mime_recovery']:
                        value = dict(value, mime_recovery=dict(value['mime_recovery'],
                            seal={'name': registry.REBIND_SEAL, 'sha256': 'a' * 64, 'identity': [1, 1]}))
                    return (layout_verify.verify(value, parent, forwarder, update=updating, prune=pruning)
                            and rebind_state.verify_active(h, value, desktop))
                def restart_lock():
                    nonlocal h
                    h.close()
                    h = registry.acquire(mime_recovery=True, rebind_recovery=True)
                    self.addCleanup(h.close)
                def do_update(version, retained, interrupt=None):
                    self._candidate(version)
                    (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# ' + version + '\n')
                    _, files, entries = installation._candidate_snapshot(self.payload, self.entry, version)
                    old = json.loads(h.read(registry.COMMITTED)[0])
                    contract = dict(old['contract'], version=version, entry_files=entries)
                    update.begin(h, runtime, versions, self.payload, version, contract, files,
                                 parents, maintenance_verify)
                    if interrupt:
                        publish = journal.RebindJournal.publish
                        def stop_at_publish(j, verify):
                            if interrupt == 'after':
                                publish(j, verify)
                            raise RuntimeError('simulated interruption at C publication')
                        with patch.object(journal.RebindJournal, 'publish', stop_at_publish):
                            with self.assertRaisesRegex(RuntimeError, 'simulated interruption'):
                                update.resume(h, runtime, versions, parents, maintenance_verify,
                                              retained_names=retained)
                        restart_lock()
                    update.resume(h, runtime, versions, parents, maintenance_verify, retained_names=retained)
                def do_prune(version, retained, interrupt=False):
                    prune.begin(h, versions, version, parents, maintenance_verify)
                    if interrupt:
                        unlink = os.unlink
                        def stop_after_unlink(*args, **kwargs):
                            unlink(*args, **kwargs)
                            raise RuntimeError('simulated interruption during prune')
                        with patch.object(os, 'unlink', side_effect=stop_after_unlink):
                            with self.assertRaisesRegex(RuntimeError, 'simulated interruption'):
                                prune.resume(h, versions, parents, maintenance_verify, retained_names=retained)
                        restart_lock()
                    prune.resume(h, versions, parents, maintenance_verify, retained_names=retained)
                do_update('1.1', reg_names)
                default.begin(h, 'select', desktop, basic_verify)
                default.resume(h, desktop, basic_verify)
                all_names = reg_names + [restoration.R_DEFAULT_BEFORE, restoration.R_DEFAULT_AFTER]
                do_update('1.2', all_names, interrupt='before')
                do_update('1.2.1', all_names, interrupt='after')
                do_prune('1.0', all_names, interrupt=True)
                target = config / 'mimeapps.list'
                target.write_bytes(target.read_bytes() + b'\n[Other]\ntext/plain=editor.desktop;\n')
                default.begin(h, 'restore', desktop, basic_verify)
                default.resume(h, desktop, basic_verify)
                do_update('1.3', reg_names)
                do_prune('1.1', reg_names)
                do_update('1.4', reg_names)
                self.assertEqual(h.read(registry.REBIND_REGISTRATION), reg_saved)
                retire.begin(h, desktop, basic_verify)
                retire.resume(h, desktop, refresh, basic_verify)
                final = json.loads(h.read(registry.COMMITTED)[0])
                self.assertEqual(final['mime_recovery']['state'], 'none')
                self.assertEqual(final['contract']['version'], '1.4')
                self.assertEqual(h.mime_names(), set())
                self.assertIn(b'text/plain=editor.desktop;', target.read_bytes())
                self.assertEqual(settings.read_text(), '{"scale":100}\n')
                self.assertFalse((data / 'applications' / mime_recovery.DESKTOP_ID).exists())
                self.assertTrue(layout_verify.verify(final, parent, forwarder))
                h.close()
