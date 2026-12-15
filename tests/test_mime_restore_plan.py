import unittest

from mime_restore_plan import MimePlanError, plan, plan_associations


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

    def test_associations_restores_all_target_keys_preserving_other_changes(self):
        before = (b'[Default Applications]\ninode/directory=thunar.desktop;\n'
                  b'[Added Associations]\ninode/directory=thunar.desktop;\n'
                  b'[Removed Associations]\ninode/directory=other.desktop;\n')
        applied = (b'[Default Applications]\ninode/directory=dpane.desktop;\n'
                   b'[Added Associations]\ninode/directory=dpane.desktop;thunar.desktop;\n'
                   b'[Removed Associations]\n')
        current = applied + b'text/plain=other.desktop;\n'
        result = plan_associations(before, applied, current)
        self.assertEqual(result.status, 'restore-target')
        self.assertEqual(result.content, before + b'text/plain=other.desktop;\n')

    def test_associations_preserves_prior_absence_and_detects_conflict(self):
        applied = (b'[Default Applications]\ninode/directory=dpane.desktop;\n'
                   b'[Added Associations]\ninode/directory=dpane.desktop;\n')
        result = plan_associations(None, applied, applied + b'text/plain=editor.desktop;\n')
        self.assertTrue(result.prior_file_absent)
        self.assertEqual(result.content, b'[Default Applications]\n[Added Associations]\ntext/plain=editor.desktop;\n')
        current = applied.replace(b'dpane.desktop;\n', b'other.desktop;\n', 1)
        result = plan_associations(None, applied, current)
        self.assertEqual(result.status, 'changed-by-others')
        self.assertEqual(result.content, current)

    def test_associations_handles_missing_section_crlf_and_rejects_duplicates(self):
        before = b'[Removed Associations]\r\ninode/directory=old.desktop;\r\n'
        applied = b'[Default Applications]\r\ninode/directory=dpane.desktop;\r\n'
        result = plan_associations(before, applied, applied)
        self.assertEqual(result.content, b'[Default Applications]\r\n[Removed Associations]\r\ninode/directory=old.desktop;\r\n')
        for current in (applied + b'[Added Associations]\ninode/directory=a;\ninode/directory=b;\n',
                        applied + b'[Removed Associations]\n[Removed Associations]\n', b'\xff'):
            with self.subTest(current=current), self.assertRaises(MimePlanError):
                plan_associations(before, applied, current)

    def test_associations_no_target_change_does_not_create_absent_file(self):
        result = plan_associations(None, None, None)
        self.assertEqual(result.status, 'unchanged')
        self.assertIsNone(result.content)


if __name__ == '__main__':
    unittest.main()
