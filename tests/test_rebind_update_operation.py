"""Isolated actual-tree update through the new common journal."""
import json
import hashlib
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import installation_launch as launch
import installation_registry as registry
import tests.test_installation_registry as registry_tests
from tests.test_installation_operation import record
from tests.experiments import rebind_journal as journal, rebind_update_operation as update
from tests.experiments import rebind_prune_operation as prune, rebind_restoration as restoration


class RebindUpdateTests(unittest.TestCase):
    setUp = registry_tests.RegistryTests.setUp

    def setUp(self):
        registry_tests.RegistryTests.setUp(self)
        self.runtime = self.home / 'runtime'
        self.versions = self.runtime / 'versions'
        self.runtime.mkdir(mode=0o700)
        self.versions.mkdir(mode=0o700)
        old = self.versions / '1.0'
        old.mkdir(mode=0o700)
        (old / 'payload').write_bytes(b'old')
        (old / 'payload').chmod(0o700)
        fd = os.open(old, launch.DIR_FLAGS)
        try:
            files = launch._manifest(fd)
        finally:
            os.close(fd)
        marker = old / launch.MARKER
        marker.write_text(json.dumps({'schema': 1, 'version': '1.0', 'files': files}))
        marker.chmod(0o600)
        (self.runtime / 'current').symlink_to('versions/1.0')
        self.runtime_fd = os.open(self.runtime, launch.DIR_FLAGS)
        self.versions_fd = os.open(self.versions, launch.DIR_FLAGS)
        self.addCleanup(os.close, self.runtime_fd)
        self.addCleanup(os.close, self.versions_fd)
        value = record('update')
        value['runtime_files'] = files
        value['mime_recovery'] = {'schema': 8, 'format': 'dpane-current-rebind', 'state': 'none',
                                  'target_directory': '/home/test/.config', 'file_name': 'mimeapps.list',
                                  'registration': None, 'default': None, 'candidate': None,
                                  'seal': {'name': registry.REBIND_SEAL, 'sha256': 'a' * 64,
                                           'identity': [1, 1]}}
        with registry.initialize():
            pass
        with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
            h.create(registry.COMMITTED, journal._encode(value))
        self.initial = value

    def open(self):
        return registry.acquire(mime_recovery=True, rebind_recovery=True)

    def source(self, version):
        source = self.home / ('payload-' + version)
        source.mkdir(mode=0o700)
        (source / 'payload').write_text('version ' + version)
        (source / 'payload').chmod(0o700)
        fd = os.open(source, launch.DIR_FLAGS)
        try:
            files = launch._manifest(fd, source=True)
        finally:
            os.close(fd)
        return source, files

    def begin(self, h, version):
        source, files = self.source(version)
        old = json.loads(h.read(registry.COMMITTED)[0])
        candidate = dict(old['contract'], version=version)
        update.begin(h, self.runtime_fd, self.versions_fd, source, version, candidate, files,
                     lambda: None, lambda *_: True)

    def test_update_repeats_from_current_state(self):
        with self.open() as h:
            for version in ('1.1', '1.2', '1.3'):
                self.begin(h, version)
                update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
                self.assertEqual(os.readlink(self.runtime / 'current'), 'versions/' + version)
            current = json.loads(h.read(registry.COMMITTED)[0])
            self.assertEqual(current['contract']['version'], '1.3')
            self.assertEqual(set(current['retained']), {'1.0', '1.1', '1.2'})
            self.assertEqual(h.mime_names(), set())

    def test_resume_after_promotion_and_after_link_switch(self):
        with self.open() as h:
            self.begin(h, '1.1')
            real_rename = os.rename
            def promote_then_stop(*args, **kwargs):
                real_rename(*args, **kwargs)
                raise OSError('interrupted after promotion')
            with patch.object(update.os, 'rename', side_effect=promote_then_stop):
                with self.assertRaises(OSError):
                    update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
            self.assertEqual(os.readlink(self.runtime / 'current'), 'versions/1.0')
        with self.open() as h:
            update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
            self.begin(h, '1.2')
            real_replace = os.replace
            def switch_then_stop(*args, **kwargs):
                real_replace(*args, **kwargs)
                if args[0] == 'current.next':
                    raise OSError('interrupted after switch')
            with patch.object(update.os, 'replace', side_effect=switch_then_stop):
                with self.assertRaises(OSError):
                    update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
            self.assertEqual(os.readlink(self.runtime / 'current'), 'versions/1.2')
        with self.open() as h:
            update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
            self.assertEqual(json.loads(h.read(registry.COMMITTED)[0])['contract']['version'], '1.2')

    def test_unknown_version_is_preserved(self):
        with self.open() as h:
            self.begin(h, '1.1')
            foreign = self.versions / '1.1'
            foreign.mkdir(mode=0o700)
            (foreign / 'keep').write_text('preserve')
            with self.assertRaises(update.UpdateError):
                update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
            self.assertEqual((foreign / 'keep').read_text(), 'preserve')
            self.assertEqual(os.readlink(self.runtime / 'current'), 'versions/1.0')
            self.assertTrue((self.versions / '1.1.staging').exists())

    def test_replaced_stage_is_preserved(self):
        import shutil
        with self.open() as h:
            self.begin(h, '1.1')
            stage = self.versions / '1.1.staging'
            saved = self.home / 'saved-stage'
            stage.rename(saved)
            shutil.copytree(saved, stage)
            with self.assertRaises(update.UpdateError):
                update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
            self.assertTrue((stage / 'payload').exists())
            self.assertTrue((saved / 'payload').exists())
            self.assertEqual(os.readlink(self.runtime / 'current'), 'versions/1.0')

    def test_c1_sync_failure_after_actual_update_resumes(self):
        with self.open() as h:
            self.begin(h, '1.1')
            real_replace, real_fsync = os.replace, os.fsync
            replaced = False
            def replace_then_mark(*args, **kwargs):
                nonlocal replaced
                real_replace(*args, **kwargs)
                if args[0] == registry.TRANSITION:
                    replaced = True
            def fail_registry_sync(fd):
                if replaced and fd == h.registry:
                    raise OSError('failed C1 directory sync')
                return real_fsync(fd)
            with patch.object(journal.os, 'replace', side_effect=replace_then_mark), \
                 patch.object(journal.os, 'fsync', side_effect=fail_registry_sync):
                with self.assertRaises(journal.RebindError):
                    update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
        with self.open() as h:
            update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True)
            self.assertEqual(json.loads(h.read(registry.COMMITTED)[0])['contract']['version'], '1.1')
            self.assertEqual(os.readlink(self.runtime / 'current'), 'versions/1.1')
            self.assertEqual(h.mime_names(), set())

    def test_update_and_prune_with_registration_and_default_r(self):
        context = {'target_directory': str(self.home / '.config'), 'parent_identity': [1, 2],
                   'effective_id': 'other.desktop', 'environment': {}, 'file_identity': None,
                   'desktop_directory': str(self.home / 'data/applications'), 'desktop_parent_identity': [3, 4]}
        with self.open() as h:
            h.create(registry.REBIND_FORMAT, b'format')
            reg, associated = restoration.prepare_registration(h, None, 'dpane-test.desktop', context,
                                                               guard=True, verify=lambda *_: True)
            reg_names = [restoration.R_REG_GUARD, restoration.R_REG_AFTER]
            reg_saved = h.read(registry.REBIND_REGISTRATION)
            def commit_state(state, default_ref, retained, cleanup=()):
                before = h.read(registry.COMMITTED)[0]
                value = json.loads(before)
                value['operation'] = 'mime-change'
                value['prune'] = None
                value['previous'] = {'sha256': hashlib.sha256(before).hexdigest()}
                value['mime_recovery'] = {'schema': 8, 'format': 'dpane-current-rebind', 'state': state,
                    'target_directory': context['target_directory'], 'file_name': 'mimeapps.list',
                    'registration': reg, 'default': default_ref,
                    'candidate': {'desktop_id': 'dpane-test.desktop', 'sha256': 'a' * 64,
                                  'identity': [5, 6, 0o600], 'parent_identity': [3, 4]}}
                j = journal.RebindJournal(h)
                j.begin('simulate-setting', {}, lambda *_: True)
                j.stage(value, list(cleanup), {}, lambda *_: True, retained_names=retained)
                j.publish(lambda *_: True)
                j.finish(lambda *_: True)
            commit_state('candidate', None, reg_names)
            self.begin(h, '1.1')
            update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True,
                          retained_names=reg_names)
            default, selected = restoration.prepare_default(h, reg, associated,
                dict(context, file_identity=[5, 6, 384]), lambda *_: True)
            default_names = [restoration.R_DEFAULT_BEFORE, restoration.R_DEFAULT_AFTER]
            commit_state('dpane-default', default, reg_names + default_names)
            self.begin(h, '1.2')
            update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True,
                          retained_names=reg_names + default_names)
            prune.begin(h, self.versions_fd, '1.0', lambda: None, lambda *_: True)
            prune.resume(h, self.versions_fd, lambda: None, lambda *_: True,
                         retained_names=reg_names + default_names)
            restored = restoration.plan_default_release(h, default, selected)
            self.assertEqual(restored.status, 'restore-target')
            commit_state('candidate', None, reg_names, [registry.REBIND_DEFAULT] + default_names)
            self.begin(h, '1.3')
            update.resume(h, self.runtime_fd, self.versions_fd, lambda: None, lambda *_: True,
                          retained_names=reg_names)
            prune.begin(h, self.versions_fd, '1.1', lambda: None, lambda *_: True)
            prune.resume(h, self.versions_fd, lambda: None, lambda *_: True, retained_names=reg_names)
            self.assertEqual(h.read(registry.REBIND_REGISTRATION), reg_saved)
            self.assertEqual(json.loads(h.read(registry.COMMITTED)[0])['contract']['version'], '1.3')
            self.assertEqual(restoration.plan_candidate_release(h, reg, restored.content).status, 'restore-target')
