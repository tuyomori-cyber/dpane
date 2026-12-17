#!/usr/bin/python3 -I
"""Independent diagnostic and limited first-commit recovery candidate."""
import argparse
import json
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
        handle = registry.acquire(shared=True)
    except (registry.RegistryError, foundation.FoundationError, OSError) as error:
        result = {'lock': 'unavailable', 'lock_error': str(error), 'authorizes_recovery': False}
        return _snapshots(result)
    with handle:
        result = {'lock': 'shared', 'authorizes_recovery': False}
        return _snapshots(result)


def _snapshots(result):
    for name, operation in (('foundation', foundation.inspect), ('registry', registry.inspect)):
        try:
            result[name] = operation()
        except (registry.RegistryError, foundation.FoundationError, OSError) as error:
            result[name] = {'status': 'unavailable', 'error': str(error)}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('inspect', 'recover-first-commit', 'install', 'update',
                                             'prune', 'cancel-unstarted-update',
                                             'resume-published-update', 'resume-unstarted-prune',
                                             'finalize-committed-cleanup', 'migrate-settings',
                                             'begin-default-file-manager-change',
                                             'capture-default-file-manager-change',
                                             'restore-default-file-manager',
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
            return 3
        print('Dpane: 設定を引継ぎました: ' + (', '.join(copied) if copied else '対象なし'))
        return 0
    if args.command in ('begin-default-file-manager-change',
                        'capture-default-file-manager-change', 'restore-default-file-manager',
                        'finalize-default-file-manager-restore',
                        'cancel-unstarted-default-file-manager-restore'):
        if args.version or args.from_dir:
            parser.error('この操作に --version / --from-dir は指定できません')
        from mime_recovery import (MimeRecoveryError, begin, capture_applied, restore,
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
            elif args.command == 'finalize-default-file-manager-restore':
                finalize_cleanup()
                print('Dpane: MIME復元後の記録を後処理しました。')
            else:
                cancel_unstarted_restore()
                print('Dpane: 未開始のMIME復元を取り消しました。')
        except (MimeRecoveryError, paths.InstallationPathError, registry.RegistryError,
                foundation.FoundationError, OSError, ValueError) as error:
            print(f'Dpane: MIME復旧操作を停止しました: {error}', file=sys.stderr)
            return 3
        return 0
    if args.command in ('install', 'update', 'prune', 'cancel-unstarted-update',
                        'resume-published-update', 'resume-unstarted-prune',
                        'finalize-committed-cleanup'):
        if args.command in ('install', 'update', 'prune') and not args.version:
            parser.error('--version が必要です')
        if args.command not in ('install', 'update', 'prune') and args.version:
            parser.error('この操作に --version は指定できません')
        from installation_install import FormalInstaller, InstallationError
        archive_root = Path(__file__).resolve().parent.parent
        installer = FormalInstaller(archive_root / 'runtime', archive_root / 'entry')
        try:
            if args.command == 'install':
                installer.install(args.version)
            elif args.command == 'update':
                installer.update(args.version)
            elif args.command == 'prune':
                installer.prune(args.version)
            elif args.command == 'cancel-unstarted-update':
                installer.cancel_unstarted_update()
            elif args.command == 'resume-published-update':
                installer.resume_published_update()
            elif args.command == 'finalize-committed-cleanup':
                installer.finalize_committed_cleanup()
            else:
                installer.resume_unstarted_prune()
        except InstallationError as error:
            print(f'Dpane: 操作を停止しました: {error}', file=sys.stderr)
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
