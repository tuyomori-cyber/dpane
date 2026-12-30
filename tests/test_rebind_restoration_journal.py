"""R/C/J integration with simulated configuration; no GIO or MIME writes."""
import hashlib
import unittest

import installation_registry as registry
import tests.test_installation_registry as registry_tests
from tests.test_installation_operation import record
from tests.experiments import rebind_journal as journal, rebind_restoration as restoration


class RestorationJournalTests(unittest.TestCase):
    setUp = registry_tests.RegistryTests.setUp

    def test_registration_default_maintenance_release_keeps_distinct_r(self):
        with registry.initialize() as h:
            h.create(registry.COMMITTED, journal._encode(record()))
        with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
            h.create(registry.REBIND_FORMAT, b'format')
            context = {'target_directory': str(self.home / '.config'), 'parent_identity': [1, 2],
                       'effective_id': 'other.desktop', 'environment': {}, 'file_identity': None,
                       'desktop_directory': str(self.home / 'data/applications'), 'desktop_parent_identity': [3, 4]}
            reg, associated = restoration.prepare_registration(h, None, 'dpane-test.desktop', context,
                                                               guard=True, verify=lambda *_: True)
            registration_snapshots = [restoration.R_REG_GUARD, restoration.R_REG_AFTER]
            reg_before = h.read(registry.REBIND_REGISTRATION)

            def advance(state, registration, default, retained, cleanup, observed):
                old = h.read(registry.COMMITTED)[0]
                value = record('mime-change')
                value['previous'] = {'sha256': hashlib.sha256(old).hexdigest()}
                value['mime_recovery'] = {'schema': 8, 'format': 'dpane-current-rebind', 'state': state,
                    'target_directory': context['target_directory'], 'file_name': 'mimeapps.list',
                    'registration': registration, 'default': default,
                    'candidate': None if state == 'none' else
                    {'desktop_id': 'dpane-test.desktop', 'sha256': 'a' * 64,
                     'identity': [5, 6, 0o600], 'parent_identity': [3, 4]}}
                j = journal.RebindJournal(h)
                j.begin('simulate', {'expected': observed.decode()}, lambda *_: True)
                j.stage(value, cleanup, {'expected': observed.decode()}, lambda *_: True,
                        retained_names=retained)
                j.publish(lambda *_: True)
                j.finish(lambda *_: True)

            advance('candidate', reg, None, registration_snapshots, [], associated)
            default, selected = restoration.prepare_default(h, reg, associated,
                dict(context, file_identity=[5, 6, 384]), lambda *_: True)
            default_snapshots = [restoration.R_DEFAULT_BEFORE, restoration.R_DEFAULT_AFTER]
            advance('dpane-default', reg, default, registration_snapshots + default_snapshots, [], selected)
            for _ in range(3):
                advance('dpane-default', reg, default, registration_snapshots + default_snapshots, [], selected)
                self.assertEqual(h.read(registry.REBIND_REGISTRATION), reg_before)
            released = restoration.plan_default_release(h, default, selected)
            self.assertEqual(released.status, 'restore-target')
            advance('candidate', reg, None, registration_snapshots,
                    [registry.REBIND_DEFAULT] + default_snapshots, released.content)
            self.assertEqual(h.read(registry.REBIND_REGISTRATION), reg_before)
            without_candidate = restoration.plan_candidate_release(h, reg, released.content)
            unguarded = restoration.plan_guard_release(h, reg, without_candidate.content, candidate_absent=True)
            self.assertIsNone(unguarded.content)
            advance('none', None, None, [], [registry.REBIND_REGISTRATION] + registration_snapshots
                    + [registry.REBIND_FORMAT], b'')
            self.assertEqual(h.mime_names(), set())
