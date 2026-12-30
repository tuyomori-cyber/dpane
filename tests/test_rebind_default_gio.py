"""Actual isolated GIO registration, default selection and restoration."""
import json
import os
import subprocess
import unittest
from unittest.mock import patch

import installation_registry as registry
from tests.test_installation_operation import record
import tests.test_rebind_observe_gio as gio_tests
from tests.experiments import (rebind_journal as journal, rebind_restoration as restoration,
                               rebind_register_operation as registration, rebind_default_operation as default,
                               rebind_state)


class DefaultGioTests(unittest.TestCase):
    setUp = gio_tests.RegistrationObservationTests.setUp
    setup_xdg = gio_tests.RegistrationObservationTests.setup_xdg

    def test_repeated_select_restore_and_interrupted_replacements(self):
        config, data, system_data, env = self.setup_xdg()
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
                registration_before = h.read(registry.REBIND_REGISTRATION)
            for iteration in range(2):
                with open_registry() as h:
                    default.begin(h, 'select', content, lambda *_: True)
                    if iteration == 0:
                        real_replace = os.replace
                        def replace_then_interrupt(*args, **kwargs):
                            real_replace(*args, **kwargs)
                            if args[1] == 'mimeapps.list':
                                raise OSError('interrupted after replace')
                        with patch.object(default.os, 'replace', side_effect=replace_then_interrupt):
                            with self.assertRaises(OSError):
                                default.resume(h, content, lambda *_: True)
                    else:
                        default.resume(h, content, lambda *_: True)
                with open_registry() as h:
                    if iteration == 0:
                        default.resume(h, content, lambda *_: True)
                    current = json.loads(h.read(registry.COMMITTED)[0])
                    self.assertEqual(current['mime_recovery']['state'], 'dpane-default')
                    self.assertTrue(rebind_state.verify_active(h, current, content))
                    target = config / 'mimeapps.list'
                    target.write_bytes(target.read_bytes() + b'\n[Other]\ntext/plain=editor.desktop;\n')
                    default.begin(h, 'restore', content, lambda *_: True)
                    if iteration == 0:
                        real_replace = os.replace
                        with patch.object(default.os, 'replace', side_effect=replace_then_interrupt):
                            with self.assertRaises(OSError):
                                default.resume(h, content, lambda *_: True)
                        target.write_bytes(target.read_bytes() + b'text/html=browser.desktop;\n')
                    else:
                        remove = h.remove_rebind
                        def remove_then_stop(name, expected):
                            remove(name, expected)
                            if name == restoration.R_DEFAULT_BEFORE:
                                raise OSError('interrupted during default R cleanup')
                        with patch.object(h, 'remove_rebind', side_effect=remove_then_stop):
                            with self.assertRaises(OSError):
                                default.resume(h, content, lambda *_: True)
                with open_registry() as h:
                    default.resume(h, content, lambda *_: True)
                    current = json.loads(h.read(registry.COMMITTED)[0])
                    self.assertEqual(current['mime_recovery']['state'], 'candidate')
                    self.assertTrue(rebind_state.verify_active(h, current, content))
                    self.assertNotIn(registry.REBIND_DEFAULT, h.mime_names())
                    self.assertEqual(h.read(registry.REBIND_REGISTRATION), registration_before)
                    self.assertIn(b'text/plain=editor.desktop;', target.read_bytes())
                    if iteration == 0:
                        self.assertIn(b'text/html=browser.desktop;', target.read_bytes())
