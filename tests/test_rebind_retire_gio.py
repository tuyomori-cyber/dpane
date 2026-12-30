"""Actual isolated GIO candidate retirement with recorded cleanup."""
import os
import subprocess
import unittest
from unittest.mock import patch

import installation_registry as registry
import candidate_default_probe
from tests.test_installation_operation import record
import tests.test_rebind_observe_gio as gio_tests
from tests.experiments import (rebind_journal as journal, rebind_restoration as restoration,
    rebind_register_operation as registration, rebind_default_operation as default,
    rebind_retire_operation as retire, rebind_state)


class RetireGioTests(unittest.TestCase):
    setUp = gio_tests.RegistrationObservationTests.setUp
    setup_xdg = gio_tests.RegistrationObservationTests.setup_xdg

    def run_retire(self, explicit, interrupt, *, repeat=False):
        config, data, system_data, env = self.setup_xdg()
        target = config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=other.desktop;\n[Other]\ntext/plain=editor.desktop;\n'
        if explicit:
            target.write_bytes(original)
            target.chmod(0o600)
        candidate = data / 'applications/dpane-test.desktop'
        content = (b'[Desktop Entry]\nType=Application\nName=Dpane\nExec=/bin/true %U\n'
                   b'MimeType=inode/directory;\n')
        def refresh(path):
            subprocess.run(['update-desktop-database', path], check=True, capture_output=True,
                           env=os.environ.copy())
        def open_registry():
            return registry.acquire(mime_recovery=True, rebind_recovery=True)
        with patch.dict(os.environ, env):
            refresh(str(system_data / 'applications'))
            with registry.initialize() as h:
                h.create(registry.COMMITTED, journal._encode(record()))
            with open_registry() as h:
                r, _, observed = restoration.observe_and_prepare_registration(h, candidate.name)
                registration.begin(h, r, observed, content, lambda *_: True)
                registration.resume(h, content, refresh, lambda *_: True)
                default.begin(h, 'select', content, lambda *_: True)
                default.resume(h, content, lambda *_: True)
                default.begin(h, 'restore', content, lambda *_: True)
                default.resume(h, content, lambda *_: True)
                retire.begin(h, content, lambda *_: True)
                if interrupt in ('candidate', 'config'):
                    original_unlink = os.unlink
                    name = candidate.name if interrupt == 'candidate' else 'mimeapps.list'
                    def unlink_then_stop(*args, **kwargs):
                        original_unlink(*args, **kwargs)
                        if args[0] == name:
                            raise OSError('interrupted after unlink')
                    with patch.object(retire.os, 'unlink', side_effect=unlink_then_stop):
                        with self.assertRaises(OSError):
                            retire.resume(h, content, refresh, lambda *_: True)
                    self.assertFalse(candidate.exists())
                    self.assertIn(registry.REBIND_JOURNAL, h.mime_names())
                    if interrupt == 'candidate':
                        self.assertIn(b'other.desktop;', target.read_bytes())
                    else:
                        self.assertFalse(target.exists())
                elif interrupt == 'r-cleanup':
                    remove = h.remove_rebind
                    def remove_then_stop(name, expected):
                        remove(name, expected)
                        if name == restoration.R_REG_AFTER:
                            raise OSError('interrupted during R cleanup')
                    with patch.object(h, 'remove_rebind', side_effect=remove_then_stop):
                        with self.assertRaises(OSError):
                            retire.resume(h, content, refresh, lambda *_: True)
                    self.assertFalse(candidate.exists())
                    self.assertIn(registry.REBIND_SEAL, h.mime_names())
                else:
                    retire.resume(h, content, refresh, lambda *_: True)
            with open_registry() as h:
                if interrupt:
                    retire.resume(h, content, refresh, lambda *_: True)
                self.assertFalse(candidate.exists())
                self.assertEqual(h.mime_names(), set())
                self.assertEqual(journal._decode(h.read(registry.COMMITTED)[0])['mime_recovery']['state'], 'none')
                if explicit:
                    self.assertEqual(target.read_bytes(), original)
                else:
                    self.assertFalse(target.exists())
                if repeat:
                    new_r, _, observed = restoration.observe_and_prepare_registration(h, candidate.name)
                    registration.begin(h, new_r, observed, content, lambda *_: True)
                    registration.resume(h, content, refresh, lambda *_: True)
                    self.assertTrue(candidate.exists())
                    self.assertEqual(journal._decode(h.read(registry.COMMITTED)[0])['mime_recovery']['state'],
                                     'candidate')

    def test_implicit_restores_absence_after_interrupted_config_removal(self):
        self.run_retire(False, 'config')

    def test_explicit_restores_original_after_interrupted_candidate_hide(self):
        self.run_retire(True, 'candidate')

    def test_resume_after_registration_r_partially_deleted(self):
        self.run_retire(False, 'r-cleanup')

    def test_register_again_after_complete_retirement(self):
        self.run_retire(False, None, repeat=True)

    def run_external_default(self, external, *, release_first=False, select_first=True):
        config, data, system_data, env = self.setup_xdg()
        candidate = data / 'applications/dpane-test.desktop'
        content = (b'[Desktop Entry]\nType=Application\nName=Dpane\nExec=/bin/true %U\n'
                   b'MimeType=inode/directory;\n')
        (system_data / 'applications/new.desktop').write_text(
            '[Desktop Entry]\nType=Application\nName=New\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        def refresh(path):
            subprocess.run(['update-desktop-database', path], check=True, capture_output=True,
                           env=os.environ.copy())
        with patch.dict(os.environ, env):
            refresh(str(system_data / 'applications'))
            with registry.initialize() as h:
                h.create(registry.COMMITTED, journal._encode(record()))
            with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
                ref, _, observed = restoration.observe_and_prepare_registration(h, candidate.name)
                if external == 'original':
                    external = observed['effective_id']
                elif external == 'different':
                    external = 'other.desktop' if observed['effective_id'] == 'new.desktop' else 'new.desktop'
                registration.begin(h, ref, observed, content, lambda *_: True)
                registration.resume(h, content, refresh, lambda *_: True)
                if select_first:
                    default.begin(h, 'select', content, lambda *_: True)
                    default.resume(h, content, lambda *_: True)
                target = config / 'mimeapps.list'
                text = target.read_bytes()
                start = text.index(b'inode/directory=')
                end = text.index(b'\n', start)
                text = text[:start] + ('inode/directory=' + external + ';').encode() + text[end:]
                target.write_bytes(text)
                self.assertEqual(candidate_default_probe._query_effective(), external)
                self.assertTrue(candidate_default_probe.candidate_preflight(text, external, candidate.name), text)
                if release_first:
                    default.begin(h, 'restore', content, lambda *_: True)
                    default.resume(h, content, lambda *_: True)
                    current = journal._decode(h.read(registry.COMMITTED)[0])
                    self.assertEqual(current['mime_recovery']['state'], 'external-default')
                    self.assertNotIn(registry.REBIND_DEFAULT, h.mime_names())
                    self.assertEqual(candidate_default_probe._query_effective(), external)
                    self.assertTrue(rebind_state.verify_active(h, current, content))
                    default.begin(h, 'select', content, lambda *_: True)
                    default.resume(h, content, lambda *_: True)
                    default.begin(h, 'restore', content, lambda *_: True)
                    default.resume(h, content, lambda *_: True)
                    current = journal._decode(h.read(registry.COMMITTED)[0])
                    self.assertEqual(current['mime_recovery']['state'], 'external-default')
                    self.assertEqual(candidate_default_probe._query_effective(), external)
                retire.begin(h, content, lambda *_: True)
                retire.resume(h, content, refresh, lambda *_: True)
                self.assertEqual(candidate_default_probe._query_effective(), external)
                self.assertIn(('inode/directory=' + external + ';').encode(), target.read_bytes())
                self.assertFalse(candidate.exists())
                self.assertEqual(h.mime_names(), set())

    def test_later_external_default_is_preserved(self):
        self.run_external_default('different', release_first=True)

    def test_later_choice_equal_to_original_default_is_preserved(self):
        self.run_external_default('original')

    def test_later_external_default_after_candidate_only_is_preserved(self):
        self.run_external_default('different', select_first=False)
