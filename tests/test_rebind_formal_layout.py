"""Isolated installed layout with current-state update and prune adapters."""
import hashlib
import json
import os
import unittest

import installation_install as installation
import installation_paths as paths
import installation_registry as registry
import tests.test_formal_installation as formal_tests
from tests.experiments import (rebind_journal as journal, rebind_layout as layout_verify,
                               rebind_update_operation as update, rebind_prune_operation as prune)


class FormalLayoutRebindTests(unittest.TestCase):
    setUp = formal_tests.FormalInstallationTests.setUp
    _candidate = formal_tests.FormalInstallationTests._candidate

    def test_update_and_prune_verify_formal_installed_objects(self):
        installation.FormalInstaller(self.payload, self.entry).install('1.0')
        layout = paths.release_layout()
        parent = paths.open_release_directory(layout.parent)
        forwarder = paths.open_release_directory(layout.forwarder_dir)
        self.addCleanup(os.close, parent)
        self.addCleanup(os.close, forwarder)
        runtime = os.open('runtime', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        versions = os.open('versions', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=runtime)
        self.addCleanup(os.close, runtime)
        self.addCleanup(os.close, versions)
        instance = installation.FormalInstaller(self.payload, self.entry)
        def parents():
            instance._check_prune_parents(layout, parent, runtime, versions)
            paths.verify_release_directory_path(layout.forwarder_dir, forwarder)
        with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
            raw = h.read(registry.COMMITTED)[0]
            initial = json.loads(raw)
            self.assertTrue(layout_verify.verify(initial, parent, forwarder))
            successor = dict(initial, operation='mime-restore', previous={'sha256': hashlib.sha256(raw).hexdigest()},
                mime_recovery={'schema': 8, 'format': 'dpane-current-rebind', 'state': 'none',
                    'target_directory': str(self.home / '.config'), 'file_name': 'mimeapps.list',
                    'registration': None, 'default': None, 'candidate': None})
            j = journal.RebindJournal(h)
            j.begin('isolated-initial', {}, lambda *_: True)
            j.stage(successor, [], {}, lambda *_: True)
            j.publish(lambda *_: True)
            j.finish(lambda *_: True)
            def verify(phase, data):
                if phase == 'before':
                    return layout_verify.verify(data, parent, forwarder)
                if phase in ('staged', 'resume-update', 'switch', 'after-update'):
                    return layout_verify.verify(data['old'], parent, forwarder, update=data['evidence'])
                if phase in ('resume-prune', 'after-prune'):
                    return layout_verify.verify(data['record'], parent, forwarder, prune=data['evidence'])
                if phase == 'before-publication':
                    return layout_verify.verify(data['next'], parent, forwarder)
                if phase in ('publish', 'cleanup'):
                    return layout_verify.verify(data['record'], parent, forwarder)
                return False
            self._candidate('1.1')
            (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# new\n')
            _, files, entries = installation._candidate_snapshot(self.payload, self.entry, '1.1')
            old = json.loads(h.read(registry.COMMITTED)[0])
            new_contract = dict(old['contract'], version='1.1', entry_files=entries)
            update.begin(h, runtime, versions, self.payload, '1.1', new_contract, files, parents, verify)
            update.resume(h, runtime, versions, parents, verify)
            prune.begin(h, versions, '1.0', parents, verify)
            prune.resume(h, versions, parents, verify)
            final = json.loads(h.read(registry.COMMITTED)[0])
            self.assertEqual(final['contract']['version'], '1.1')
            self.assertEqual(final['retained'], {})
            self.assertTrue(layout_verify.verify(final, parent, forwarder))
