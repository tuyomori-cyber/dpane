import unittest
from unittest.mock import patch

import installation_registry as registry
import tests.test_installation_registry as registry_tests
from tests.experiments import rebind_restoration as restore
from tests.experiments import rebind_journal as journal


CANDIDATE = 'dpane-test.desktop'


class RestorationTests(unittest.TestCase):
    setUp = registry_tests.RegistryTests.setUp

    def setUp(self):
        registry_tests.RegistryTests.setUp(self)
        with registry.initialize():
            pass
        self.context = {'target_directory': str(self.home / '.config'), 'parent_identity': [1, 2],
                        'effective_id': 'other.desktop', 'environment': {'XDG_CURRENT_DESKTOP': 'XFCE'},
                        'file_identity': None, 'desktop_directory': str(self.home / 'data/applications'),
                        'desktop_parent_identity': [3, 4]}

    def open(self):
        return registry.acquire(mime_recovery=True, rebind_recovery=True)

    def test_absent_guard_register_and_release_plans_keep_order(self):
        with self.open() as h:
            reg, associated = restore.prepare_registration(h, None, CANDIDATE, self.context,
                                                           guard=True, verify=lambda *_: True)
            plan = restore.plan_candidate_release(h, reg, associated)
            self.assertEqual(plan.status, 'restore-target')
            with self.assertRaises(restore.RestorationError):
                restore.plan_guard_release(h, reg, plan.content, candidate_absent=False)
            result = restore.plan_guard_release(h, reg, plan.content, candidate_absent=True)
            self.assertIsNone(result.content)
            self.assertTrue(result.prior_file_absent)
            with self.assertRaises(restore.RestorationError):
                restore.prepare_registration(h, b'other', CANDIDATE, dict(self.context, file_identity=[5, 6, 384]),
                                             guard=True, verify=lambda *_: True)
            self.assertEqual(restore.read_registration(h, reg)[1], None)

    def test_explicit_default_unrelated_changes_and_target_conflict(self):
        original = b'[Default Applications]\ninode/directory=other.desktop;\n'
        context = dict(self.context, file_identity=[5, 6, 384])
        with self.open() as h:
            reg, associated = restore.prepare_registration(h, original, CANDIDATE, context,
                                                           guard=False, verify=lambda *_: True)
            changed = associated + b'\n[Other]\ntext/plain=editor.desktop;\n'
            default, applied = restore.prepare_default(h, reg, changed, context, lambda *_: True)
            later = applied + b'text/html=browser.desktop;\n'
            release = restore.plan_default_release(h, default, later)
            self.assertEqual(release.status, 'restore-target')
            self.assertIn(b'text/html=browser.desktop;', release.content)
            candidate = restore.plan_candidate_release(h, reg, release.content)
            self.assertEqual(candidate.status, 'restore-target')
            self.assertIn(b'text/html=browser.desktop;', candidate.content)
            conflict = applied.replace(b'inode/directory=dpane-test.desktop;',
                                       b'inode/directory=foreign.desktop;', 1)
            self.assertEqual(restore.plan_default_release(h, default, conflict).status, 'changed-by-others')
            self.assertEqual(restore.read_registration(h, reg)[1], original)

    def test_guard_preserves_unrelated_lines_and_reports_conflict(self):
        original = b'[Other]\ntext/plain=editor.desktop;\n'
        context = dict(self.context, file_identity=[5, 6, 384])
        with self.open() as h:
            reg, applied = restore.prepare_registration(h, original, CANDIDATE, context,
                                                       guard=True, verify=lambda *_: True)
            current = applied + b'text/html=browser.desktop;\n'
            first = restore.plan_candidate_release(h, reg, current)
            last = restore.plan_guard_release(h, reg, first.content, candidate_absent=True)
            self.assertIn(b'text/html=browser.desktop;', last.content)
            conflict = first.content.replace(b'inode/directory=other.desktop;', b'inode/directory=foreign.desktop;')
            self.assertEqual(restore.plan_guard_release(h, reg, conflict, candidate_absent=True).status,
                             'changed-by-others')

    def test_corrupt_snapshot_and_unverified_context_stop(self):
        with self.open() as h:
            with self.assertRaises(restore.RestorationError):
                restore.prepare_registration(h, None, CANDIDATE, self.context,
                                             guard=True, verify=lambda *_: False)
            self.assertEqual(h.mime_names(), set())
            reg, _ = restore.prepare_registration(h, None, CANDIDATE, self.context,
                                                   guard=True, verify=lambda *_: True)
            path = self.area / restore.R_REG_AFTER
            path.write_bytes(b'changed')
            with self.assertRaises(journal.RebindError):
                restore.read_registration(h, reg)
            self.assertEqual(path.read_bytes(), b'changed')

    def test_observation_change_before_record_completion_stops(self):
        observed = dict(self.context, config=None)
        changed = dict(observed, effective_id='other-app.desktop')
        with self.open() as h:
            with patch('candidate_default_probe._observe', side_effect=[observed, observed, changed]), \
                 patch('candidate_default_probe.candidate_preflight', return_value=False):
                with self.assertRaises(restore.RestorationError):
                    restore.observe_and_prepare_registration(h, CANDIDATE)
            self.assertNotIn(registry.REBIND_REGISTRATION, h.mime_names())
            self.assertIn(restore.R_REG_AFTER, h.mime_names())
