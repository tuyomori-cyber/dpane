#!/usr/bin/python3 -I
"""Installed fixed entry for the formal operation record.

It derives every path from the account record, retains the shared registry
lock while the application runs, and never accepts a pending operation.
"""
import os
import json
import runpy
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main():
    from installation_entry import EntryError, validate_recorded_entry
    from installation_launch import DIR_FLAGS, LaunchError, _validate_version, validate_install_candidate
    from installation_operation import OperationRecordError, parse
    from installation_paths import InstallationPathError, release_layout
    from installation_registry import RegistryError, REBIND_RECORDS, acquire
    from mime_recovery import MimeRecoveryError, validate_for_launch
    from menu_registration import MenuError, verify as verify_menu
    from dpane_rebind import (rebind_access, rebind_journal, rebind_restoration, rebind_state)
    import candidate_desktop

    try:
        layout = release_layout()
        with acquire(shared=True, mime_recovery=True, rebind_recovery=True) as handle:
            # ``dpane <path>`` is a short-lived CLI client which starts the
            # GUI in a child process when necessary.  Pass this already-held
            # descriptor through that single handoff so the child keeps the
            # shared lifecycle lock for the GUI lifetime.  The environment is
            # restored before this entry returns and ordinary launchers never
            # opt into the handoff.
            lock_fd = handle.lock_fd
            was_inheritable = os.get_inheritable(lock_fd)
            previous_lock_fd = os.environ.get('DPANE_INSTALL_LOCK_FD')
            os.set_inheritable(lock_fd, True)
            os.environ['DPANE_INSTALL_LOCK_FD'] = str(lock_fd)
            names = handle.names()
            try:
                mime_names = handle.mime_names()
                raw = handle.read('operation.committed')[0] if 'operation.committed' in names else b'{}'
                decoded = json.loads(raw)
                if not isinstance(decoded, dict):
                    raise LaunchError('操作記録の形式が不正です')
                reference = decoded.get('mime_recovery')
                new_format = bool(mime_names & REBIND_RECORDS) or (
                    isinstance(reference, dict) and reference.get('format') == 'dpane-current-rebind')
                if mime_names and not new_format:
                    validate_for_launch(handle)
                if handle.menu_names():
                    verify_menu(handle)
                if names == {'operation.committed', 'operation.pending'}:
                    # A byte-identical P is only deferred post-commit cleanup.
                    # Launch never removes it; an administrator must do that
                    # explicitly under the exclusive lock.
                    if (handle.read('operation.pending')[0]
                            != handle.read('operation.committed')[0]):
                        raise LaunchError('未完了または不明な操作記録があります')
                elif names != {'operation.committed'}:
                    raise LaunchError('未完了または不明な操作記録があります')
                if new_format:
                    record = rebind_access.read_stable(handle, layout)
                    if record['mime_recovery']['state'] != 'none':
                        rebind_state.verify_active(handle, record, candidate_desktop._expected(layout))
                else:
                    record = parse(raw, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                reference = record['mime_recovery']
                if (not new_format and reference is not None and not handle.mime_names()
                        and (reference['schema'], reference.get('phase')) not in
                            ((3, 'restored'), (6, 'settings-restored'))):
                    raise LaunchError('参照されたMIME復旧記録がありません')
                if record['operation'] == 'uninstall':
                    raise LaunchError('削除済みの配置は起動できません')
                validate_recorded_entry(layout.parent / 'entry', record['contract'])
                validate_install_candidate(layout.parent / 'runtime', record['contract']['version'],
                                           record['runtime_files'])
                versions = layout.parent / 'runtime/versions'
                if set(path.name for path in versions.iterdir()) != {
                        record['contract']['version'], *record['retained']}:
                    raise LaunchError('保持版一覧が確定記録と一致しません')
                versions_fd = os.open(versions, DIR_FLAGS)
                try:
                    for name, files in record['retained'].items():
                        if _validate_version(versions_fd, name) != files:
                            raise LaunchError('保持版の内容が確定記録と一致しません')
                finally:
                    os.close(versions_fd)
                main_file = layout.parent / 'runtime/versions' / record['contract']['version'] / 'dpane'
                if not main_file.is_file():
                    raise RuntimeError('起動対象がありません')
                os.environ['DPANE_FORMAL_CONFIG_DIRECTORY'] = record['config_directory']
                sys.path.insert(0, str(main_file.parent))
                sys.argv[0] = str(main_file)
                runpy.run_path(sys.argv[0], run_name='__main__')
            finally:
                os.set_inheritable(lock_fd, was_inheritable)
                if previous_lock_fd is None:
                    os.environ.pop('DPANE_INSTALL_LOCK_FD', None)
                else:
                    os.environ['DPANE_INSTALL_LOCK_FD'] = previous_lock_fd
    except (EntryError, LaunchError, OperationRecordError, InstallationPathError,
            RegistryError, MimeRecoveryError, MenuError, OSError, RuntimeError, ValueError,
            rebind_access.AccessError, rebind_journal.RebindError,
            rebind_restoration.RestorationError, rebind_state.StateError) as error:
        print(f'Dpane: 起動できません: {error}', file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
