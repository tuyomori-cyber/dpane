"""Isolated tests for the experimental common R/C/J protocol."""
import json
import os
import unittest
from unittest.mock import patch

import installation_registry as registry
import tests.test_installation_registry as registry_tests
from tests.test_installation_operation import record
from tests.experiments import rebind_journal as rebind


class RebindTests(unittest.TestCase):
    setUp = registry_tests.RegistryTests.setUp

    def open(self):
        return registry.acquire(mime_recovery=True, rebind_recovery=True)

    def install_initial(self):
        with registry.initialize() as h:
            h.create(registry.COMMITTED, rebind._encode(record()))

    def next_record(self, h, state='none', registration=None, default=None):
        value = record('mime-restore')
        value['previous'] = {'sha256': rebind.hashlib.sha256(h.read(registry.COMMITTED)[0]).hexdigest()}
        value['mime_recovery'] = {'schema': 8, 'format': 'dpane-current-rebind',
                                  'state': state, 'target_directory': '/home/test/.config',
                                  'file_name': 'mimeapps.list', 'registration': registration,
                                  'default': default, 'candidate': None if state == 'none' else
                                  {'desktop_id': 'dpane-test.desktop', 'sha256': 'a' * 64,
                                   'identity': [1, 2, 0o600], 'parent_identity': [3, 4]}}
        return value

    def prepare(self, h, with_r=True):
        if with_r:
            h.create(registry.REBIND_FORMAT, b'format')
            h.create(registry.REBIND_REGISTRATION, b'registration')
        j = rebind.RebindJournal(h)
        j.begin('retire', {'target': 'isolated'}, lambda *_: True)
        j.stage(self.next_record(h),
                [registry.REBIND_REGISTRATION, registry.REBIND_FORMAT] if with_r else [],
                {'expected': 'retired'}, lambda *_: True)
        return j

    def test_complete_and_old_or_ordinary_access_refused(self):
        self.install_initial()
        with self.open() as h:
            j = self.prepare(h)
            j.publish(lambda *_: True)
            j.finish(lambda *_: True)
            self.assertEqual(h.mime_names(), set())
            self.assertEqual(json.loads(h.read(registry.COMMITTED)[0])['mime_recovery']['state'], 'none')
        # The schema 8 reference prevents ordinary old-format adoption even
        # after the temporary barrier and journal have been removed.
        with self.assertRaises(registry.RegistryError):
            registry.acquire()

    def test_publish_after_interruption_and_resume_cleanup_after_one_deletion(self):
        self.install_initial()
        with self.open() as h:
            j = self.prepare(h)
        with self.open() as h:
            j = rebind.RebindJournal(h)
            j.publish(lambda *_: True)
            original = h.remove_rebind
            def stop_after_delete(name, expected):
                original(name, expected)
                raise RuntimeError('interrupted')
            with patch.object(h, 'remove_rebind', side_effect=stop_after_delete):
                with self.assertRaises(RuntimeError):
                    j.finish(lambda *_: True)
            self.assertNotIn(registry.REBIND_REGISTRATION, h.mime_names())
        with self.open() as h:
            rebind.RebindJournal(h).finish(lambda *_: True)
            self.assertEqual(h.mime_names(), set())

    def test_after_replace_error_preserves_and_resumes(self):
        self.install_initial()
        with self.open() as h:
            j = self.prepare(h)
            real_replace, real_fsync = os.replace, os.fsync
            replaced = False
            def replace_then_mark(*args, **kwargs):
                nonlocal replaced
                real_replace(*args, **kwargs)
                replaced = True
            def fail_directory_sync(fd):
                if replaced and fd == h.registry:
                    raise OSError('simulated directory sync failure after replace')
                return real_fsync(fd)
            with patch.object(rebind.os, 'replace', side_effect=replace_then_mark), \
                 patch.object(rebind.os, 'fsync', side_effect=fail_directory_sync):
                with self.assertRaises(rebind.RebindError):
                    j.publish(lambda *_: True)
            self.assertIn(registry.REBIND_PUBLISH, h.mime_names())
        with self.open() as h:
            rebind.RebindJournal(h).finish(lambda *_: True)
            self.assertEqual(h.mime_names(), set())

    def test_incomplete_or_conflicting_evidence_is_preserved(self):
        self.install_initial()
        with self.open() as h:
            j = self.prepare(h)
            before = h.read(registry.COMMITTED)
            with self.assertRaises(rebind.RebindError):
                j.publish(lambda *_: False)
            self.assertEqual(h.read(registry.COMMITTED), before)
            # A missing permission must never cause transition adoption.
            h.remove_rebind(registry.REBIND_PUBLISH, h.read(registry.REBIND_PUBLISH))
            with self.assertRaises((rebind.RebindError, registry.RegistryError)):
                j.publish(lambda *_: True)
            self.assertEqual(h.read(registry.COMMITTED), before)
            self.assertIn(registry.TRANSITION, h.names())

    def test_r_still_referenced_cannot_be_scheduled_for_deletion(self):
        self.install_initial()
        with self.open() as h:
            h.create(registry.REBIND_REGISTRATION, b'registration')
            r = rebind._ref(registry.REBIND_REGISTRATION, h.read(registry.REBIND_REGISTRATION))
            j = rebind.RebindJournal(h)
            j.begin('keep', {}, lambda *_: True)
            with self.assertRaises(rebind.RebindError):
                j.stage(self.next_record(h, 'candidate', registration=r),
                        [registry.REBIND_REGISTRATION], {}, lambda *_: True)
            self.assertEqual(h.read(registry.REBIND_REGISTRATION)[0], b'registration')

    def test_same_transition_repeats_from_current_committed_state(self):
        self.install_initial()
        with self.open() as h:
            j = self.prepare(h)
            j.publish(lambda *_: True)
            j.finish(lambda *_: True)
            first = h.read(registry.COMMITTED)
            j.begin('repeat', {'target': 'isolated'}, lambda *_: True)
            j.stage(self.next_record(h), [], {'expected': 'retired'}, lambda *_: True)
            j.publish(lambda *_: True)
            j.finish(lambda *_: True)
            second = h.read(registry.COMMITTED)
            self.assertNotEqual(first, second)
            self.assertEqual(json.loads(second[0])['previous']['sha256'],
                             rebind.hashlib.sha256(first[0]).hexdigest())
            self.assertEqual(h.mime_names(), set())

    def test_retained_registration_survives_cleanup_and_is_checked(self):
        self.install_initial()
        with self.open() as h:
            h.create(registry.REBIND_FORMAT, b'format')
            h.create(registry.REBIND_REGISTRATION, b'registration')
            ref = rebind._ref(registry.REBIND_REGISTRATION, h.read(registry.REBIND_REGISTRATION))
            j = rebind.RebindJournal(h)
            j.begin('candidate', {}, lambda *_: True)
            j.stage(self.next_record(h, 'candidate', registration=ref), [], {}, lambda *_: True)
            j.publish(lambda *_: True)
            j.finish(lambda *_: True)
            self.assertEqual(h.mime_names(), {registry.REBIND_FORMAT, registry.REBIND_REGISTRATION})
            self.assertEqual(rebind._matches(h, ref)[0], b'registration')

    def test_over_limit_journal_stops_before_c_or_target_change(self):
        self.install_initial()
        target = self.home / 'target'
        target.write_text('keep')
        with self.open() as h:
            old = h.read(registry.COMMITTED)
            with self.assertRaises(registry.RegistryError):
                rebind.RebindJournal(h).begin('capacity', {'data': 'x' * registry.MAX_RECORD_BYTES},
                                              lambda *_: True)
            self.assertEqual(h.read(registry.COMMITTED), old)
            self.assertEqual(target.read_text(), 'keep')
            self.assertIn(registry.REBIND_SOURCE, h.mime_names())

    def test_partial_journal_is_not_adopted(self):
        self.install_initial()
        with self.open() as h:
            j = rebind.RebindJournal(h)
            j.begin('test', {}, lambda *_: True)
            path = self.area / registry.REBIND_JOURNAL
            path.write_bytes(b'{"schema":')
            with self.assertRaises(rebind.RebindError):
                j.stage(self.next_record(h), [], {}, lambda *_: True)
            self.assertEqual(path.read_bytes(), b'{"schema":')
            self.assertNotIn(registry.REBIND_SEAL, h.mime_names())

    def test_replaced_old_c_is_not_adopted(self):
        self.install_initial()
        with self.open() as h:
            j = self.prepare(h)
            c = self.area / registry.COMMITTED
            data = c.read_bytes()
            c.rename(self.home / 'old-committed')
            c.write_bytes(data)
            c.chmod(0o600)
            with self.assertRaises(rebind.RebindError):
                j.publish(lambda *_: True)
            self.assertIn(registry.TRANSITION, h.names())

    def test_resume_after_publish_permission_removed_and_target_conflict(self):
        self.install_initial()
        target = self.home / 'target'
        target.write_text('expected')
        def verify(phase, evidence):
            return target.read_text() == 'expected'
        with self.open() as h:
            j = self.prepare(h)
            j.publish(verify)
            original = h.remove_rebind
            def stop_after_permission(name, expected):
                original(name, expected)
                if name == registry.REBIND_PUBLISH:
                    raise RuntimeError('interrupted')
            with patch.object(h, 'remove_rebind', side_effect=stop_after_permission):
                with self.assertRaises(RuntimeError):
                    j.finish(verify)
            self.assertEqual(h.mime_names(), {registry.REBIND_SEAL})
        target.write_text('changed')
        with self.open() as h:
            with self.assertRaises(rebind.RebindError):
                rebind.RebindJournal(h).finish(verify)
            self.assertEqual(h.mime_names(), {registry.REBIND_SEAL})
        target.write_text('expected')
        with self.open() as h:
            rebind.RebindJournal(h).finish(verify)
            self.assertEqual(h.mime_names(), set())

    def test_nonprefix_cleanup_and_unrecognized_entry_stop(self):
        self.install_initial()
        with self.open() as h:
            j = self.prepare(h)
            j.publish(lambda *_: True)
            h.remove_rebind(registry.REBIND_SOURCE, h.read(registry.REBIND_SOURCE))
            with self.assertRaises(rebind.RebindError):
                j.finish(lambda *_: True)
            self.assertIn(registry.REBIND_REGISTRATION, h.mime_names())
        (self.area / 'unknown').write_text('keep')
        with self.assertRaises(registry.RegistryError):
            self.open()
        self.assertEqual((self.area / 'unknown').read_text(), 'keep')

    def test_unaccounted_reserved_record_stops_publication(self):
        self.install_initial()
        with self.open() as h:
            j = self.prepare(h)
            h.create(registry.REBIND_DEFAULT, b'unaccounted')
            before = h.read(registry.COMMITTED)
            with self.assertRaises(rebind.RebindError):
                j.publish(lambda *_: True)
            self.assertEqual(h.read(registry.COMMITTED), before)
            self.assertEqual(h.read(registry.REBIND_DEFAULT)[0], b'unaccounted')


if __name__ == '__main__':
    unittest.main()
