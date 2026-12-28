import os
from pathlib import Path
import tempfile
import unittest

import mime_recovery
from mime_restore_plan import plan_candidate_association, plan_default_guard, plan_guarded_default_change, plan_guarded_default_restore
from unittest.mock import patch


class MimeReplacementObservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = self.root / 'mimeapps.list'
        self.temporary = self.root / ('.dpane-mime-restore-' + 'a' * 32)
        self.before = b'[Added Associations]\ninode/directory=dpane.desktop;\n'
        self.restored = b'[Added Associations]\ntext/plain=editor.desktop;\n'
        self.target.write_bytes(self.before)
        self.temporary.write_bytes(self.restored)
        self.target.chmod(0o600)
        self.temporary.chmod(0o600)
        def identity(path):
            info = path.stat()
            return [info.st_dev, info.st_ino, info.st_mode & 0o777]
        self.before_identity, self.restored_identity = identity(self.target), identity(self.temporary)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        self.addCleanup(os.close, self.fd)

    def observe(self):
        return mime_recovery._observe_candidate_restoration_replacement(
            self.fd, self.temporary.name, self.before, self.before_identity,
            self.restored, self.restored_identity)

    def test_recognizes_before_and_after_atomic_replace(self):
        self.assertEqual(self.observe(), 'before-replace')
        os.replace(self.temporary, self.target)
        self.assertEqual(self.observe(), 'after-replace')
        self.assertEqual(self.target.read_bytes(), self.restored)

    def test_rejects_changed_or_missing_temp_and_unexpected_name(self):
        self.temporary.write_bytes(self.restored + b'# changed\n')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.temporary.write_bytes(self.restored)
        unknown = self.root / '.dpane-mime-other'
        unknown.write_bytes(b'unknown')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        unknown.unlink()
        self.temporary.unlink()
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(self.target.read_bytes(), self.before)

    def test_rejects_same_bytes_with_an_unrecorded_target_identity(self):
        self.target.rename(self.root / 'mimeapps.list.parked')
        self.target.write_bytes(self.before)
        self.target.chmod(0o600)
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(self.target.read_bytes(), self.before)

    def test_after_replace_can_preserve_unrelated_rows_but_not_target_changes(self):
        os.replace(self.temporary, self.target)
        self.target.write_bytes(self.restored + b'text/xml=viewer.desktop;\n')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(mime_recovery._observe_candidate_restoration_replacement(
            self.fd, self.temporary.name, self.before, self.before_identity, self.restored,
            self.restored_identity, allow_after_unrelated=True), 'after-replace')
        self.target.write_bytes(self.restored + b'inode/directory=other.desktop;\n')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            mime_recovery._observe_candidate_restoration_replacement(
                self.fd, self.temporary.name, self.before, self.before_identity, self.restored,
                self.restored_identity, allow_after_unrelated=True)

    def test_before_replace_can_observe_unrelated_rows_for_cancellation(self):
        self.target.write_bytes(self.before + b'text/plain=editor.desktop;\n')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(mime_recovery._observe_candidate_restoration_replacement(
            self.fd, self.temporary.name, self.before, self.before_identity, self.restored,
            self.restored_identity, allow_before_unrelated=True), 'before-replace')
        self.target.write_bytes(self.before.replace(b'dpane.desktop', b'other.desktop'))
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            mime_recovery._observe_candidate_restoration_replacement(
                self.fd, self.temporary.name, self.before, self.before_identity, self.restored,
                self.restored_identity, allow_before_unrelated=True)

    def test_after_replace_accepts_only_recorded_future_temporary(self):
        future = self.root / ('.dpane-mime-restore-' + 'b' * 32)
        future.write_bytes(b'next')
        future.chmod(0o600)
        info = future.stat()
        allowed = (future.name, b'next', [info.st_dev, info.st_ino, info.st_mode & 0o777])
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            mime_recovery._observe_candidate_restoration_replacement(
                self.fd, self.temporary.name, self.before, self.before_identity, self.restored,
                self.restored_identity, allowed_after_temporary=allowed)
        future.unlink()
        os.replace(self.temporary, self.target)
        future.write_bytes(b'next')
        future.chmod(0o600)
        info = future.stat()
        allowed = (future.name, b'next', [info.st_dev, info.st_ino, info.st_mode & 0o777])
        self.assertEqual(mime_recovery._observe_candidate_restoration_replacement(
            self.fd, self.temporary.name, self.before, self.before_identity, self.restored,
            self.restored_identity, allowed_after_temporary=allowed), 'after-replace')
        future.write_bytes(b'other')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            mime_recovery._observe_candidate_restoration_replacement(
                self.fd, self.temporary.name, self.before, self.before_identity, self.restored,
                self.restored_identity, allowed_after_temporary=allowed)


class GuardedDefaultReplacementObservationTests(unittest.TestCase):
    def test_change_and_restore_verify_plan_and_identity_without_writes(self):
        with tempfile.TemporaryDirectory() as root, patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            root = Path(root)
            target = root / 'mimeapps.list'
            temporary = root / ('.dpane-mime-restore-' + 'c' * 32)
            guard = plan_default_guard(None, 'other.desktop')
            associated = plan_candidate_association(guard, 'dpane.desktop')
            before = associated + b'text/plain=editor.desktop;\n'
            applied = plan_guarded_default_change(associated, before, 'dpane.desktop').content
            later = applied + b'text/xml=viewer.desktop;\n'
            restored = plan_guarded_default_restore(before, applied, later, 'dpane.desktop').content
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            self.addCleanup(os.close, fd)
            for source, result, restore in ((before, applied, False), (later, restored, True)):
                target.write_bytes(source)
                temporary.write_bytes(result)
                target.chmod(0o600)
                temporary.chmod(0o600)
                def identity(path):
                    info = path.stat()
                    return [info.st_dev, info.st_ino, info.st_mode & 0o777]
                args = (fd, temporary.name, before if restore else associated, source, result,
                        identity(target), identity(temporary))
                options = {'restore': restore, 'default_applied': applied if restore else None}
                self.assertEqual(mime_recovery._observe_guarded_default_replacement(*args, **options), 'before-replace')
                target.write_bytes(source + b'# later edit\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._observe_guarded_default_replacement(*args, **options)
                target.write_bytes(source)
                os.replace(temporary, target)
                self.assertEqual(mime_recovery._observe_guarded_default_replacement(*args, **options), 'after-replace')
                self.assertEqual(target.read_bytes(), result)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._observe_guarded_default_replacement(*args[:4], result + b'# bad\n', *args[5:], **options)
                target.rename(root / 'previous-target')
                target.write_bytes(result)
                target.chmod(0o600)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._observe_guarded_default_replacement(*args, **options)
                (root / 'previous-target').unlink()


class AbsentGuardPublicationObservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = self.root / 'mimeapps.list'
        self.temporary = self.root / ('.dpane-mime-guard-' + 'b' * 32)
        self.planned = b'[Default Applications]\ninode/directory=other.desktop;\n'
        self.temporary.write_bytes(self.planned)
        self.temporary.chmod(0o600)
        info = self.temporary.stat()
        self.identity = [info.st_dev, info.st_ino, info.st_mode & 0o777]
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        self.addCleanup(os.close, self.fd)

    def observe(self):
        return mime_recovery._observe_absent_guard_publication(
            self.fd, self.temporary.name, self.planned, self.identity)

    def test_observes_exclusive_publication_and_intermediate_link(self):
        self.assertEqual(self.observe(), 'staged')
        os.link(self.temporary, self.target)
        self.assertEqual(self.observe(), 'linked')
        self.temporary.unlink()
        self.assertEqual(self.observe(), 'published')
        self.assertEqual(self.target.read_bytes(), self.planned)

    def test_preserves_unknown_target_and_rejects_extra_links(self):
        self.target.write_bytes(b'external')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(self.target.read_bytes(), b'external')
        self.target.unlink()
        extra = self.root / 'external-link'
        os.link(self.temporary, extra)
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(extra.read_bytes(), self.planned)
        extra.unlink()
        unknown = self.root / '.dpane-mime-unexpected'
        unknown.write_bytes(b'unknown')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(unknown.read_bytes(), b'unknown')

    def test_rejects_same_content_with_another_identity(self):
        self.temporary.rename(self.root / 'parked')
        self.temporary.write_bytes(self.planned)
        self.temporary.chmod(0o600)
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(self.temporary.read_bytes(), self.planned)

    def test_rejects_changed_content_and_permissions(self):
        self.temporary.write_bytes(self.planned + b'# modified\n')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.temporary.write_bytes(self.planned)
        self.temporary.chmod(0o644)
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(self.temporary.read_bytes(), self.planned)


if __name__ == '__main__':
    unittest.main()
