import unittest

from mime_restore_plan import MimePlanError, plan


class MimeRestorePlanTests(unittest.TestCase):
    def test_restores_only_target_and_preserves_later_unrelated_changes(self):
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\ntext/plain=edit.desktop;\n'
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\ntext/plain=edit.desktop;\n'
        current = applied + b'image/png=view.desktop;\n'
        result = plan(before, applied, current)
        self.assertEqual(result.status, 'restore-target')
        self.assertEqual(result.content, before + b'image/png=view.desktop;\n')

    def test_explicit_absence_is_preserved_without_deleting_other_settings(self):
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        current = applied + b'text/plain=edit.desktop;\n'
        result = plan(None, applied, current)
        self.assertTrue(result.prior_file_absent)
        self.assertEqual(result.content, b'[Default Applications]\ntext/plain=edit.desktop;\n')

    def test_later_different_file_manager_is_never_overwritten(self):
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        current = b'[Default Applications]\ninode/directory=dolphin.desktop;\n'
        result = plan(before, applied, current)
        self.assertEqual(result.status, 'changed-by-others')
        self.assertEqual(result.content, current)

    def test_crlf_preserved_and_duplicates_or_invalid_data_refused(self):
        before = b'[Default Applications]\r\ninode/directory=thunar.desktop;\r\n'
        applied = b'[Default Applications]\r\ninode/directory=dpane.desktop;\r\n'
        self.assertEqual(plan(before, applied, applied).content, before)
        for current in (applied + b'inode/directory=other.desktop;\r\n',
                        applied + b'[Default Applications]\r\n', b'\xff', b'key=value\n'):
            with self.subTest(current=current), self.assertRaises(MimePlanError):
                plan(before, applied, current)


if __name__ == '__main__':
    unittest.main()
