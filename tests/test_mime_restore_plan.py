import unittest

from mime_restore_plan import (MimePlanError, plan, plan_associations, plan_default_change, plan_default_guard,
                               plan_guard_restore,
                               plan_candidate_association, plan_candidate_restoration, candidate_default_preflight,
                               plan_guarded_default_change, plan_guarded_default_restore)


class MimeRestorePlanTests(unittest.TestCase):
    def test_default_guard_only_adds_missing_directory_default(self):
        self.assertEqual(plan_default_guard(None, 'other.desktop'),
                         b'[Default Applications]\ninode/directory=other.desktop;\n')
        original = b'[Default Applications]\r\ntext/plain=editor.desktop;\r\n'
        self.assertEqual(plan_default_guard(original, 'other.desktop'),
                         b'[Default Applications]\r\ninode/directory=other.desktop;\r\n'
                         b'text/plain=editor.desktop;\r\n')
        original = b'[Added Associations]\ntext/plain=editor.desktop;\n'
        self.assertEqual(plan_default_guard(original, 'other.desktop'), original +
                         b'[Default Applications]\ninode/directory=other.desktop;\n')

    def test_default_guard_rejects_existing_default_and_unsafe_input(self):
        for original, effective in ((b'[Default Applications]\ninode/directory=other.desktop;\n', 'old.desktop'),
                (b'[Default Applications]\ninode/directory=old.desktop;\n'
                 b'inode/directory=other.desktop;\n', 'old.desktop'),
                (b'[Default Applications]\ninode/directory=', 'old.desktop'),
                (None, '../old.desktop'), (None, 'old.desktop;evil.desktop'), (None, None)):
            with self.subTest(original=original, effective=effective), self.assertRaises(MimePlanError):
                plan_default_guard(original, effective)

    def test_guard_restore_preserves_unrelated_new_settings_and_original_absence(self):
        effective = 'other.desktop'
        guard = plan_default_guard(None, effective)
        restored = plan_guard_restore(None, effective, guard)
        self.assertEqual((restored.status, restored.content), ('restore-target', None))
        current = guard + b'text/plain=editor.desktop;\n'
        restored = plan_guard_restore(None, effective, current)
        self.assertEqual(restored.content, b'[Default Applications]\ntext/plain=editor.desktop;\n')
        before = b'[Added Associations]\ntext/plain=old.desktop;\n'
        guard = plan_default_guard(before, effective)
        current = guard.replace(b'text/plain=old.desktop;', b'text/plain=new.desktop;')
        restored = plan_guard_restore(before, effective, current)
        self.assertEqual(restored.content, b'[Added Associations]\ntext/plain=new.desktop;\n')

    def test_guard_restore_preserves_comments_and_refuses_target_change(self):
        guard = plan_default_guard(None, 'other.desktop')
        restored = plan_guard_restore(None, 'other.desktop', guard + b'# retained\n')
        self.assertEqual(restored.content, b'[Default Applications]\n# retained\n')
        for current in (None, guard.replace(b'other.desktop', b'new.desktop'),
                        b'[Added Associations]\ntext/plain=editor.desktop;\n'):
            with self.subTest(current=current):
                restored = plan_guard_restore(None, 'other.desktop', current)
                self.assertEqual((restored.status, restored.content), ('changed-by-others', current))
        with self.assertRaises(MimePlanError):
            plan_guard_restore(None, 'other.desktop', guard + b'inode/directory=another.desktop;\n')

    def test_candidate_association_does_not_change_default(self):
        before = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                  b'[Removed Associations]\ninode/directory=dpane.desktop;else.desktop;\n')
        self.assertEqual(plan_candidate_association(before, 'dpane.desktop'),
                         b'[Default Applications]\ninode/directory=other.desktop;\n'
                         b'[Removed Associations]\ninode/directory=else.desktop;\n'
                         b'[Added Associations]\ninode/directory=dpane.desktop;\n')

    def test_candidate_association_validation_refuses_other_edits(self):
        from unittest.mock import patch
        import mime_recovery
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        proposed = plan_candidate_association(before, 'dpane.desktop')
        with patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            mime_recovery._verify_candidate_association_planned(before, proposed)
            for bad in (before, proposed.replace(b'other.desktop', b'dpane.desktop'),
                        proposed + b'text/plain=unrelated.desktop;\n'):
                with self.subTest(bad=bad), self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._verify_candidate_association_planned(before, bad)
        with self.assertRaises(MimePlanError):
            plan_candidate_association(b'[Other]\ntext/plain=unchanged', 'dpane.desktop')

    def test_candidate_restoration_removes_only_its_empty_added_section(self):
        applied_absent = plan_candidate_association(None, 'dpane.desktop')
        self.assertIsNone(plan_candidate_restoration(None, applied_absent, applied_absent,
                                                    'dpane.desktop').content)
        self.assertIn(b'# kept', plan_candidate_restoration(None, applied_absent, applied_absent + b'# kept\n',
                                                           'dpane.desktop').content)
        applied_empty = plan_candidate_association(b'', 'dpane.desktop')
        self.assertEqual(plan_candidate_restoration(b'', applied_empty, applied_empty, 'dpane.desktop').content, b'')
        guard = plan_default_guard(None, 'other.desktop')
        applied = plan_candidate_association(guard, 'dpane.desktop')
        restored = plan_candidate_restoration(guard, applied, applied, 'dpane.desktop')
        self.assertEqual(restored.content, guard)
        self.assertIsNone(plan_guard_restore(None, 'other.desktop', restored.content).content)
        with_comment = applied + b'# kept\n'
        restored = plan_candidate_restoration(guard, applied, with_comment, 'dpane.desktop')
        self.assertIn(b'[Added Associations]\n# kept\n', restored.content)
        with_other = applied + b'text/plain=editor.desktop;\n'
        restored = plan_candidate_restoration(guard, applied, with_other, 'dpane.desktop')
        self.assertIn(b'[Added Associations]\ntext/plain=editor.desktop;\n', restored.content)
        existing = guard + b'[Added Associations]\n'
        applied_existing = plan_candidate_association(existing, 'dpane.desktop')
        restored = plan_candidate_restoration(existing, applied_existing, applied_existing, 'dpane.desktop')
        self.assertEqual(restored.content, existing)

    def test_guarded_default_plans_preserve_unrelated_changes_and_refuse_target_conflicts(self):
        associated_without_default = plan_candidate_association(None, 'dpane.desktop')
        selected_without_default = plan_default_change(associated_without_default, 'dpane.desktop')
        restored_without_default = plan_guarded_default_restore(associated_without_default,
            selected_without_default, selected_without_default, 'dpane.desktop')
        self.assertEqual(restored_without_default.content, associated_without_default)
        self.assertIn(b'# kept', plan_guarded_default_restore(associated_without_default,
            selected_without_default, selected_without_default + b'# kept\n', 'dpane.desktop').content)
        guard = plan_default_guard(None, 'other.desktop')
        associated = plan_candidate_association(guard, 'dpane.desktop')
        current = associated + b'text/plain=editor.desktop;\n'
        change = plan_guarded_default_change(associated, current, 'dpane.desktop')
        self.assertEqual(change.status, 'change-target')
        self.assertIn(b'text/plain=editor.desktop;', change.content)
        self.assertIn(b'inode/directory=dpane.desktop;other.desktop;', change.content)
        later = change.content + b'text/xml=viewer.desktop;\n'
        restore = plan_guarded_default_restore(current, change.content, later, 'dpane.desktop')
        self.assertEqual(restore.status, 'restore-target')
        self.assertIn(b'inode/directory=other.desktop;', restore.content)
        self.assertIn(b'text/plain=editor.desktop;', restore.content)
        self.assertIn(b'text/xml=viewer.desktop;', restore.content)
        changed_association = current.replace(b'inode/directory=dpane.desktop;',
                                              b'inode/directory=another.desktop;')
        self.assertEqual(plan_guarded_default_change(associated, changed_association, 'dpane.desktop').status,
                         'changed-by-others')
        changed_default = later.replace(b'inode/directory=dpane.desktop;other.desktop;',
                                        b'inode/directory=foreign.desktop;')
        self.assertEqual(plan_guarded_default_restore(current, change.content, changed_default, 'dpane.desktop').status,
                         'changed-by-others')
        with self.assertRaises(MimePlanError):
            plan_guarded_default_restore(current, change.content + b'# invalid plan\n', later, 'dpane.desktop')

    def test_candidate_preflight_requires_known_highest_explicit_default(self):
        config = b'[Default Applications]\ninode/directory=other.desktop;fallback.desktop;\n'
        check = lambda data, effective, absent=True: candidate_default_preflight(
            data, effective, 'dpane.desktop', higher_priority_absent=absent)
        self.assertTrue(check(config, 'other.desktop'))
        self.assertTrue(check(b'[Default Applications]\ninode/directory=other.desktop\n', 'other.desktop'))
        for data, effective, absent in ((None, 'other.desktop', True),
                (config, 'other.desktop', False), (config, None, True),
                (config, 'fallback.desktop', True),
                (b'[Default Applications]\ninode/directory=other.desktop;fallback.desktop\n', 'other.desktop', True),
                (b'[Default Applications]\ninode/directory=dpane.desktop;\n', 'dpane.desktop', True),
                (b'[Default Applications]\ninode/directory=other.desktop;other.desktop;\n', 'other.desktop', True)):
            with self.subTest(data=data, effective=effective, absent=absent):
                self.assertFalse(check(data, effective, absent))

    def test_default_change_proposal_preserves_other_settings_and_fallbacks(self):
        before = b'[Default Applications]\r\ninode/directory=old.desktop;other.desktop;\r\ntext/plain=edit.desktop;\r\n'
        expected = (b'[Default Applications]\r\ninode/directory=dpane.desktop;old.desktop;other.desktop;\r\n'
                    b'text/plain=edit.desktop;\r\n[Added Associations]\r\ninode/directory=dpane.desktop;\r\n')
        self.assertEqual(plan_default_change(before, 'dpane.desktop'), expected)
        self.assertEqual(plan_default_change(None, 'dpane.desktop'),
                         b'[Default Applications]\ninode/directory=dpane.desktop;\n'
                         b'[Added Associations]\ninode/directory=dpane.desktop;\n')
        self.assertEqual(plan_default_change(b'[Default Applications]\ninode/directory=old.desktop\n', 'dpane.desktop'),
                         b'[Default Applications]\ninode/directory=dpane.desktop;old.desktop;\n'
                         b'[Added Associations]\ninode/directory=dpane.desktop;\n')
        for data in (b'[Default Applications]\ninode/directory=bad\n',
                     b'[Default Applications]\ninode/directory=a;a;\n', b'\xff'):
            with self.subTest(data=data), self.assertRaises(MimePlanError):
                plan_default_change(data, 'dpane.desktop')

    def test_default_change_proposal_satisfies_recovery_validation(self):
        from unittest.mock import patch
        import mime_recovery
        cases = (None, b'[Default Applications]\ninode/directory=other.desktop;\n',
                 b'[Added Associations]\ninode/directory=other.desktop;\n',
                 b'[Removed Associations]\ninode/directory=dpane.desktop;other.desktop;\n')
        for before in cases:
            with self.subTest(before=before), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
                planned = plan_default_change(before, 'dpane.desktop')
                mime_recovery._verify_planned(before, planned)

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

    def test_association_restore_keeps_changes_to_keys_not_changed_by_operation(self):
        before = (b'[Default Applications]\ninode/directory=old.desktop;\n'
                  b'[Added Associations]\ninode/directory=old.desktop;\n'
                  b'[Removed Associations]\ninode/directory=removed.desktop;\n')
        applied = plan_candidate_association(before, 'dpane.desktop')
        current = (applied.replace(b'inode/directory=old.desktop;\n',
                                   b'inode/directory=new.desktop;\n', 1)
                   .replace(b'inode/directory=removed.desktop;',
                            b'inode/directory=another.desktop;'))
        restored = plan_associations(before, applied, current)
        self.assertEqual(restored.status, 'restore-target')
        self.assertEqual(restored.content,
                         current.replace(b'inode/directory=dpane.desktop;old.desktop;',
                                         b'inode/directory=old.desktop;'))
        changed_target = current.replace(b'dpane.desktop;old.desktop;',
                                         b'dpane.desktop;old.desktop;third.desktop;')
        conflict = plan_associations(before, applied, changed_target)
        self.assertEqual((conflict.status, conflict.content), ('changed-by-others', changed_target))

    def test_candidate_restoration_authenticates_delta_and_preserves_other_rows(self):
        before = b'[Default Applications]\ninode/directory=old.desktop;\n'
        applied = plan_candidate_association(before, 'dpane.desktop')
        current = applied + b'text/plain=editor.desktop;\n'
        result = plan_candidate_restoration(before, applied, current, 'dpane.desktop')
        self.assertEqual((result.status, result.content),
                         ('restore-target', before + b'[Added Associations]\ntext/plain=editor.desktop;\n'))
        conflict = current.replace(b'inode/directory=dpane.desktop;',
                                   b'inode/directory=other.desktop;')
        result = plan_candidate_restoration(before, applied, conflict, 'dpane.desktop')
        self.assertEqual((result.status, result.content), ('changed-by-others', conflict))
        missing = plan_candidate_restoration(before, applied, None, 'dpane.desktop')
        self.assertEqual((missing.status, missing.content), ('changed-by-others', None))
        with self.assertRaises(MimePlanError):
            plan_candidate_restoration(before, applied, current +
                                       b'inode/directory=duplicate.desktop;\n', 'dpane.desktop')
        for invalid in (before, applied + b'text/plain=intruder.desktop;\n',
                        applied.replace(b'old.desktop', b'other.desktop')):
            with self.subTest(invalid=invalid), self.assertRaises(MimePlanError):
                plan_candidate_restoration(before, invalid, current, 'dpane.desktop')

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
        original = b'[Default Applications]\ninode/directory=old.desktop;\n'
        external = original.replace(b'old.desktop', b'external.desktop')
        result = plan_associations(original, original, external)
        self.assertEqual((result.status, result.content), ('unchanged', external))



if __name__ == '__main__':
    unittest.main()
