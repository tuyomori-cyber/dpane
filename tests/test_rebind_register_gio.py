"""Actual candidate registration in a disposable XDG/GIO environment."""
import json
import os
import subprocess
import unittest
from unittest.mock import patch

import installation_registry as registry
import mime_recovery
from tests.test_installation_operation import record
import tests.test_rebind_observe_gio as gio_tests
from tests.experiments import rebind_journal as journal, rebind_restoration as restoration
from tests.experiments import rebind_register_operation as registration, rebind_state


class RegisterGioTests(unittest.TestCase):
    setUp = gio_tests.RegistrationObservationTests.setUp
    setup_xdg = gio_tests.RegistrationObservationTests.setup_xdg

    def run_registration(self, existing, interrupt_destination=None, *, conflict=False):
        config, data, system_data, env = self.setup_xdg()
        target = config / 'mimeapps.list'
        original = (b'[Other]\ntext/plain=editor.desktop;\n' if existing == 'unrelated' else
                    b'[Default Applications]\ninode/directory=other.desktop;\n[Other]\ntext/plain=editor.desktop;\n')
        if existing:
            target.write_bytes(original)
            target.chmod(0o600)
        candidate_bytes = (b'[Desktop Entry]\nType=Application\nName=Dpane\nExec=/bin/true %U\n'
                           b'MimeType=inode/directory;\n')
        candidate = data / 'applications/dpane-test.desktop'
        def refresh(path):
            subprocess.run(['update-desktop-database', path], check=True, capture_output=True,
                           env=os.environ.copy())
        with patch.dict(os.environ, env):
            refresh(str(system_data / 'applications'))
            with registry.initialize() as h:
                h.create(registry.COMMITTED, journal._encode(record()))
            with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
                reg, _, observed = restoration.observe_and_prepare_registration(h, candidate.name)
                registration.begin(h, reg, observed, candidate_bytes, lambda *_: True)
                if conflict:
                    foreign = b'[Default Applications]\ninode/directory=other.desktop;\n'
                    target.write_bytes(foreign)
                    target.chmod(0o600)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        registration.resume(h, candidate_bytes, refresh, lambda *_: True)
                    self.assertEqual(target.read_bytes(), foreign)
                    self.assertFalse(candidate.exists())
                    self.assertIn(registry.REBIND_JOURNAL, h.mime_names())
                    self.assertIn(registry.REBIND_REGISTRATION, h.mime_names())
                    return
                if interrupt_destination:
                    real_link = os.link
                    def link_then_interrupt(*args, **kwargs):
                        real_link(*args, **kwargs)
                        if args[1] == interrupt_destination:
                            raise OSError('interrupted after link')
                    with patch.object(registration.os, 'link', side_effect=link_then_interrupt):
                        with self.assertRaises(OSError):
                            registration.resume(h, candidate_bytes, refresh, lambda *_: True)
                else:
                    registration.resume(h, candidate_bytes, refresh, lambda *_: True)
            with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
                if interrupt_destination:
                    registration.resume(h, candidate_bytes, refresh, lambda *_: True)
                current = json.loads(h.read(registry.COMMITTED)[0])
                self.assertEqual(current['mime_recovery']['state'], 'candidate')
                self.assertTrue(rebind_state.verify_active(h, current, candidate_bytes))
                self.assertEqual(candidate.read_bytes(), candidate_bytes)
                self.assertIn(b'other.desktop;', target.read_bytes())
                self.assertNotIn(registry.REBIND_JOURNAL, h.mime_names())
                self.assertIn(registry.REBIND_REGISTRATION, h.mime_names())
                if existing:
                    self.assertIn(b'text/plain=editor.desktop;', target.read_bytes())

    def test_implicit_default_with_interruption_during_guard_link(self):
        self.run_registration(False, 'mimeapps.list')

    def test_explicit_default_with_interruption_during_candidate_link(self):
        self.run_registration(True, 'dpane-test.desktop')

    def test_target_conflict_preserves_user_file_and_journal(self):
        self.run_registration(False, conflict=True)

    def test_existing_unrelated_file_without_explicit_default(self):
        self.run_registration('unrelated')
