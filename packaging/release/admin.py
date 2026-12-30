#!/usr/bin/python3 -I
"""Independent installation, diagnostic and recovery command."""
import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import installation_foundation as foundation
import installation_paths as paths
import installation_registry as registry


def inspect():
    """Attempt a locked snapshot, then report a non-authoritative fallback."""
    try:
        handle = registry.acquire(shared=True, mime_recovery=True, menu_recovery=True, rebind_recovery=True)
    except (registry.RegistryError, foundation.FoundationError, OSError) as error:
        result = {'lock': 'unavailable', 'lock_error': str(error), 'authorizes_recovery': False}
        return _snapshots(result)
    with handle:
        result = {'lock': 'shared', 'authorizes_recovery': False}
        result['management'] = _management(handle)
        return _snapshots(result)


def _management(handle):
    """Report record contents independently; do not infer ownership or recovery."""
    from installation_operation import parse, _sha256
    try:
        layout = paths.release_layout()
        names = handle.names()
        mime_names = handle.mime_names()
        menu_names = handle.menu_names()
        result = {'status': 'available', 'operation_records': sorted(names),
                  'mime_records': sorted(mime_names), 'menu_records': sorted(menu_names), 'records': {},
                  'ownership_verified': False}
        from dpane_rebind import rebind_journal
        result['rebind_records'] = {}
        for name in sorted(mime_names & registry.REBIND_RECORDS):
            try:
                raw, identity = handle.read(name)
                details = {'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(), 'identity': identity}
                if name.endswith('.json'):
                    details['value'] = rebind_journal._decode(raw)
                result['rebind_records'][name] = details
            except (OSError, ValueError, registry.RegistryError, rebind_journal.RebindError) as error:
                result['rebind_records'][name] = {'status': 'unreadable-or-invalid', 'error': str(error)}
        menu_status = 'absent'
        if menu_names == {registry.MENU_PREPARE, registry.MENU_METADATA}:
            import installation_launch
            try:
                import menu_registration
                menu_registration.verify(handle)
                menu_status = 'matches-record'
            except (OSError, ValueError, paths.InstallationPathError, registry.RegistryError,
                    installation_launch.LaunchError) as error:
                menu_status = 'unknown-or-mismatch'
                result['menu_error'] = str(error)
        elif menu_names:
            menu_status = 'unfinished-or-unknown'
        result['menu_status'] = menu_status
        if registry.COMMITTED not in names:
            result['committed_state'] = 'unknown-or-absent'
        elif (names == {registry.COMMITTED} and not mime_names
              and menu_status in ('absent', 'matches-record')):
            result['committed_state'] = 'committed-record-present'
        else:
            result['committed_state'] = 'unfinished-or-recovery-evidence'
        for name in sorted(names):
            try:
                if name in (registry.ENTRY_PLACED, registry.UPDATE_STAGED, registry.UNINSTALL_FORWARDER):
                    raw = handle.read(name)[0]
                    marker = json.loads(raw.decode('utf-8'))
                    identity_key = {registry.ENTRY_PLACED: 'entry_identity',
                                    registry.UPDATE_STAGED: 'stage_identity',
                                    registry.UNINSTALL_FORWARDER: 'forwarder_stamp'}[name]
                    if (not isinstance(marker, dict) or set(marker) !=
                            {'schema', 'pending_sha256', 'parent_identity', identity_key}
                            or type(marker['schema']) is not int or marker['schema'] != 1
                            or raw != (json.dumps(marker, sort_keys=True, separators=(',', ':')) + '\n').encode()):
                        raise ValueError('配置途中の記録が不正です')
                    _sha256(marker['pending_sha256'], '配置途中の操作記録')
                    for key in ('parent_identity', identity_key):
                        value = marker[key]
                        expected_length = 8 if key == 'forwarder_stamp' else 2
                        if (not isinstance(value, list) or len(value) != expected_length
                                or any(type(part) is not int or part < 0 for part in value)):
                            raise ValueError('配置途中の実体識別が不正です')
                    result['records'][name] = {'status': 'parsed', 'value': marker}
                    continue
                if name in (registry.CANDIDATE_PENDING, registry.BASIC_PENDING):
                    raw = handle.read(name)[0]
                    marker = json.loads(raw.decode('utf-8'))
                    if (not isinstance(marker, dict) or type(marker.get('schema')) is not int
                            or (marker['schema'], set(marker)) not in
                               ((1, {'schema', 'install_sha256'}),
                                (2, {'schema', 'install_sha256', 'previous_sha256'}))
                            or raw != (json.dumps(marker, sort_keys=True, separators=(',', ':')) + '\n').encode()):
                        raise ValueError('候補未完了記録が不正です')
                    _sha256(marker['install_sha256'], '候補未完了の配置記録')
                    if marker['schema'] == 2:
                        _sha256(marker['previous_sha256'], '再配置前の確定記録')
                    result['records'][name] = {'status': 'parsed', 'value': marker}
                    continue
                if name == registry.CANDIDATE_CANCEL:
                    raw = handle.read(name)[0]
                    marker = json.loads(raw.decode('utf-8'))
                    if (not isinstance(marker, dict) or set(marker) !=
                            {'schema', 'committed_sha256', 'marker', 'environment',
                             'desktop_directory', 'desktop_boundary', 'desktop_missing', 'desktop_parent_identity'}
                            or type(marker['schema']) is not int or marker['schema'] != 1
                            or raw != (json.dumps(marker, sort_keys=True, separators=(',', ':')) + '\n').encode()):
                        raise ValueError('候補取消し記録が不正です')
                    _sha256(marker['committed_sha256'], '候補取消し前の確定記録')
                    result['records'][name] = {'status': 'parsed', 'value': marker}
                    continue
                raw = handle.read(name)[0]
                value = json.loads(raw)
                reference = value.get('mime_recovery') if isinstance(value, dict) else None
                if (name == registry.COMMITTED and isinstance(reference, dict)
                        and reference.get('format') == 'dpane-current-rebind'):
                    from dpane_rebind import rebind_access, rebind_journal, rebind_restoration
                    try:
                        record = rebind_access.read_stable(handle, layout)
                    except (ValueError, OSError, registry.RegistryError, rebind_access.AccessError,
                            rebind_journal.RebindError, rebind_restoration.RestorationError) as error:
                        raise ValueError(f'新形式の確定状態を確認できません: {error}') from error
                else:
                    record = parse(raw, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                result['records'][name] = {'status': 'parsed', 'value': record}
            except (OSError, ValueError, registry.RegistryError) as error:
                result['records'][name] = {'status': 'unknown', 'error': str(error)}
        committed = result['records'].get(registry.COMMITTED, {})
        if committed.get('status') == 'parsed':
            result['targets'] = _inspect_targets(layout, committed['value'])
        return result
    except (OSError, ValueError, paths.InstallationPathError, registry.RegistryError) as error:
        return {'status': 'unknown', 'error': str(error), 'ownership_verified': False}


def _inspect_targets(layout, record):
    """Compare recorded active targets; a match alone never proves ownership."""
    from installation_entry import EntryError, validate_recorded_entry
    from installation_launch import LaunchError, validate_install_candidate
    from installation_install import FormalInstaller, InstallationError
    installer = FormalInstaller(layout.parent, layout.parent)
    def check_forwarder():
        fd = paths.open_release_directory(layout.forwarder_dir)
        try:
            installer._validate_forwarder(fd, record['forwarder'])
        finally:
            os.close(fd)
    checks = {
        'entry': (layout.parent / 'entry',
                  lambda: validate_recorded_entry(layout.parent / 'entry', record['contract'])),
        'runtime': (layout.parent / 'runtime',
                    lambda: validate_install_candidate(layout.parent / 'runtime',
                                                       record['contract']['version'], record['runtime_files'])),
        'retained': (layout.parent / 'runtime/versions', lambda: installer._validate_retained(layout, record)),
        'forwarder': (layout.forwarder_dir / 'dpane', check_forwarder),
    }
    result = {}
    for name, (target, check) in checks.items():
        try:
            check()
            result[name] = {'status': 'matches-record', 'target': str(target)}
        except (OSError, ValueError, EntryError, LaunchError, InstallationError,
                paths.InstallationPathError) as error:
            result[name] = {'status': 'unknown-or-mismatch', 'target': str(target), 'error': str(error)}
    return result


def _snapshots(result):
    try:
        management = paths.management_directory()
        targets = {'foundation': management,
                   'registry': management.parent / registry.REGISTRY}
    except paths.InstallationPathError:
        # The original inspection errors remain the authoritative indication
        # that the account's management location could not be determined.
        targets = {}
    for name, operation in (('foundation', foundation.inspect), ('registry', registry.inspect)):
        try:
            result[name] = operation()
        except (registry.RegistryError, foundation.FoundationError, OSError) as error:
            result[name] = {'status': 'unavailable', 'error': str(error)}
        if name in targets:
            result[name]['target'] = str(targets[name])
        if result[name]['status'] == 'parent-absent' and name in targets:
            parent = targets[name].parent
            missing = result[name]['missing']
            result[name]['missing_path'] = str(parent.parent if missing == '.local' else parent)
            result[name]['guidance'] = ('親の不在は初期状態として許容されます。'
                                        '実際の導入可否は安全検査と操作時に確認します。')
    result['initial_targets'] = _initial_targets()
    return result


def _initial_targets():
    """Describe candidate paths only; this is not an installation preflight."""
    result = {'authorizes_installation': False,
              'guidance': '初回導入時の候補パスです。存在・権限・必要なFS機能はこの表示では確認していません。'}
    try:
        layout = paths.release_layout()
        result['placement'] = str(layout.parent)
        result['forwarder'] = str(layout.forwarder_dir / 'dpane')
        result['management'] = str(layout.management)
    except paths.InstallationPathError as error:
        result['placement_error'] = str(error)
    try:
        result['settings'] = str(paths.initial_config_directory())
    except paths.InstallationPathError as error:
        result['settings_error'] = str(error)
    try:
        import menu_registration
        result['menu'] = str(menu_registration._apps_path() / menu_registration.DESKTOP_ID)
    except (OSError, ValueError, paths.InstallationPathError) as error:
        result['menu_error'] = str(error)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'set-default-file-manager はディレクトリの既定ファイラーを Dpane に変更します。'
        'register-candidate は既定を維持できる場合にディレクトリ候補を登録します。'
        'restore-default-file-manager はその変更を取り消して候補を残します。'
        'restore-candidate-registration は候補を削除して登録前の設定を復元します。'
        'install は初回導入または撤去済み記録を照合した再導入を行います。'
        'reinstall は互換用の別名です。'
        'resume-install は未着手、記録済み入口のみ、または完全配置の中断を再開します。'
        'cancel-unstarted-update は未着手または記録済みの完全な未公開ステージを取り消します。'
        'uninstall は候補を取り消して配置物を削除します。'
        'resume-unstarted-uninstall は転送ファイルが削除済みでも、他の対象が完全な場合は削除を再開します。'))
    parser.add_argument('command', choices=('inspect', 'recover-first-commit', 'install', 'reinstall', 'resume-install', 'resume-candidate-install', 'resume-basic-menu', 'register-candidate', 'update',
                                             'prune', 'uninstall', 'resume-unstarted-uninstall', 'cancel-unstarted-update',
                                             'resume-published-update', 'resume-unstarted-prune',
                                             'finalize-committed-cleanup', 'migrate-settings',
                                             'begin-default-file-manager-change',
                                             'capture-default-file-manager-change',
                                             'set-default-file-manager',
                                             'restore-default-file-manager',
                                             'restore-candidate-registration',
                                             'finalize-default-file-manager-restore',
                                             'cancel-unstarted-default-file-manager-restore'))
    parser.add_argument('--version', help='install、update、pruneで対象にする版')
    parser.add_argument('--from-dir', help='設定引継ぎ元（migrate-settingsだけで必須）')
    args = parser.parse_args()
    if args.command == 'inspect':
        print(json.dumps(inspect(), ensure_ascii=False, sort_keys=True))
        return 0
    if args.command == 'migrate-settings':
        if not args.from_dir or args.version:
            parser.error('migrate-settings には --from-dir が必要で、--version は指定できません')
        from installation_operation import parse
        from installation_settings import SettingsError, copy_explicit
        try:
            with registry.acquire() as handle:
                if handle.names() != {'operation.committed'}:
                    raise SettingsError('未完了または不明な操作記録があります')
                layout = paths.release_layout()
                record = parse(handle.read('operation.committed')[0], parent=layout.parent,
                               forwarder_dir=layout.forwarder_dir)
                copied = copy_explicit(args.from_dir, record['config_directory'])
        except (SettingsError, paths.InstallationPathError, registry.RegistryError, foundation.FoundationError,
                ValueError, OSError) as error:
            print(f'Dpane: 設定を引継げません: {error}', file=sys.stderr)
            print('Dpane: コピー元とコピー先を保持して状態を確認してください。'
                  'コピー先に途中まで作成された設定が残る場合があり、再実行は既存ファイルで停止します。'
                  '原因の解消後も内容を確認し、安全な方法を選んでください。', file=sys.stderr)
            return 3
        print('Dpane: 設定を引継ぎました: ' + (', '.join(copied) if copied else '対象なし'))
        return 0
    managed_actions = {'register-candidate': 'register', 'resume-candidate-install': 'register',
                       'set-default-file-manager': 'select',
                       'restore-default-file-manager': 'restore', 'restore-candidate-registration': 'retire',
                       'update': 'update', 'prune': 'prune',
                       'resume-published-update': 'resume-update', 'resume-unstarted-prune': 'resume-prune'}
    if args.command in managed_actions:
        from dpane_rebind import rebind_manager as manager
        from installation_install import FormalInstaller
        action = managed_actions[args.command]
        if action in ('update', 'prune') and not args.version:
            parser.error('--version が必要です')
        if action not in ('update', 'prune') and (args.version or args.from_dir):
            parser.error('この操作に --version / --from-dir は指定できません')
        try:
            use_new = args.command == 'register-candidate' or manager.is_new()
            if use_new:
                archive_root = Path(__file__).resolve().parent.parent
                installer = FormalInstaller(archive_root / 'runtime', archive_root / 'entry')
                if action == 'retire':
                    manager.retire_with_restore(installer)
                elif action.startswith('resume-'):
                    manager.resume_maintenance(installer, action.removeprefix('resume-'))
                else:
                    manager.perform(action, installer, version=args.version)
                print('Dpane: 操作を完了しました。')
                return 0
        except manager.ERRORS as error:
            print(f'Dpane: {args.command} を停止しました: {error}', file=sys.stderr)
            try:
                import mime_recovery
                target = Path(mime_recovery._target_directory()) / 'mimeapps.list'
                print(f'Dpane: 設定対象: {target}、配置: {paths.release_layout().parent}、'
                      f'管理領域: {paths.management_directory().parent / registry.REGISTRY}', file=sys.stderr)
            except (OSError, ValueError, paths.InstallationPathError):
                print('Dpane: 対象のパスを確定できません。', file=sys.stderr)
            print('Dpane: 対象と残存する設定・配置・管理記録を保持し、inspect で状態を確認してください。'
                  '途中まで操作されている場合があります。記録と対象を照合してから再開してください。',
                  file=sys.stderr)
            return 3
    if args.command in ('begin-default-file-manager-change',
                        'capture-default-file-manager-change', 'restore-default-file-manager',
                        'set-default-file-manager',
                        'restore-candidate-registration',
                        'finalize-default-file-manager-restore',
                        'cancel-unstarted-default-file-manager-restore'):
        if args.version or args.from_dir:
            parser.error('この操作に --version / --from-dir は指定できません')
        from mime_recovery import (MimeRecoveryError, begin, capture_applied, restore,
                                   set_default_file_manager, restore_candidate_registration,
                                   finalize_cleanup, cancel_unstarted_restore)
        try:
            if args.command == 'begin-default-file-manager-change':
                begin()
                print('Dpane: GIO変更前のMIME設定を保存しました。続けて明示的な変更を行ってください。')
            elif args.command == 'capture-default-file-manager-change':
                capture_applied()
                print('Dpane: GIO変更後のMIME設定を保存しました。復元は restore-default-file-manager で行えます。')
            elif args.command == 'restore-default-file-manager':
                restore()
                print('Dpane: MIME設定を復元しました。')
            elif args.command == 'set-default-file-manager':
                set_default_file_manager()
                print('Dpane: ディレクトリの既定ファイラーを変更しました。')
            elif args.command == 'restore-candidate-registration':
                restore_candidate_registration()
                print('Dpane: 候補登録を取り消し、MIME設定を復元しました。')
            elif args.command == 'finalize-default-file-manager-restore':
                finalize_cleanup()
                print('Dpane: MIME復元後の記録を後処理しました。')
            else:
                cancel_unstarted_restore()
                print('Dpane: 未開始のMIME復元を取り消しました。')
        except (MimeRecoveryError, paths.InstallationPathError, registry.RegistryError,
                foundation.FoundationError, OSError, ValueError) as error:
            print(f'Dpane: {args.command} を停止しました: {error}', file=sys.stderr)
            print('Dpane: 設定・配置・管理記録を変更せず保持し、inspect で状態を確認してください。'
                  '原因が解消しても、記録と対象を照合し、安全な再開方法を確認してから操作してください。', file=sys.stderr)
            return 3
        return 0
    if args.command in ('install', 'reinstall', 'resume-install', 'resume-candidate-install', 'resume-basic-menu', 'register-candidate', 'update', 'prune', 'uninstall', 'resume-unstarted-uninstall', 'cancel-unstarted-update',
                        'resume-published-update', 'resume-unstarted-prune',
                        'finalize-committed-cleanup'):
        if args.command in ('install', 'reinstall', 'update', 'prune') and not args.version:
            parser.error('--version が必要です')
        if args.command not in ('install', 'reinstall', 'update', 'prune') and args.version:
            parser.error('この操作に --version は指定できません')
        from installation_install import FormalInstaller, InstallationError
        archive_root = Path(__file__).resolve().parent.parent
        installer = FormalInstaller(archive_root / 'runtime', archive_root / 'entry')
        try:
            if args.command in ('install', 'reinstall'):
                # This snapshot only selects a path. Both operations independently
                # acquire the lifecycle lock and revalidate all state before writes.
                state = registry.inspect()['status']
                if state in ('absent', 'parent-absent'):
                    installer.install_basic(args.version)
                else:
                    installer.reinstall(args.version, basic_required=True)
            elif args.command == 'resume-install':
                installer.resume_install()
            elif args.command == 'resume-candidate-install':
                installer.resume_candidate_install()
            elif args.command == 'resume-basic-menu':
                installer.resume_basic_menu()
            elif args.command == 'register-candidate':
                installer.register_candidate()
            elif args.command == 'update':
                installer.update(args.version)
            elif args.command == 'prune':
                installer.prune(args.version)
            elif args.command == 'uninstall':
                result = installer.uninstall()
                print('Dpane: 候補登録を取り消し、設定を復元しました。' if result == 'candidate-restored'
                      else 'Dpane: 取消しが必要な候補登録はありません。')
            elif args.command == 'resume-unstarted-uninstall':
                installer.resume_unstarted_uninstall()
            elif args.command == 'cancel-unstarted-update':
                installer.cancel_unstarted_update()
            elif args.command == 'resume-published-update':
                installer.resume_published_update()
            elif args.command == 'finalize-committed-cleanup':
                installer.finalize_committed_cleanup()
            else:
                installer.resume_unstarted_prune()
        except (InstallationError, registry.RegistryError) as error:
            print(f'Dpane: {args.command} を停止しました: {error}', file=sys.stderr)
            print('Dpane: 設定・配置・管理記録を変更せず保持し、inspect で状態を確認してください。'
                  '原因が解消しても、記録と対象を照合し、安全な再開方法を確認してから操作してください。', file=sys.stderr)
            return 3
        print('Dpane: 操作を完了しました。')
        return 0
    from installation_joint import JointInstallError, recover_joint_first_commit
    from installation_entry import EntryError
    from installation_launch import LaunchError
    try:
        layout = paths.release_layout()
        recover_joint_first_commit(layout.parent, layout.forwarder_dir)
    except (JointInstallError, EntryError, LaunchError, paths.InstallationPathError,
            registry.RegistryError, foundation.FoundationError, OSError) as error:
        print(f'Dpane: 初回確定を復旧できません: {error}', file=sys.stderr)
        return 3
    print('初回確定の二重名を照合して復旧しました。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
