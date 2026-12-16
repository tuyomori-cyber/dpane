#!/usr/bin/python3 -I
"""Installed fixed entry for the formal operation record.

It derives every path from the account record, retains the shared registry
lock while the application runs, and never accepts a pending operation.
"""
import runpy
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main():
    from installation_entry import EntryError, validate_recorded_entry
    from installation_launch import LaunchError, validate_install_candidate
    from installation_operation import OperationRecordError, parse
    from installation_paths import InstallationPathError, release_layout
    from installation_registry import RegistryError, acquire

    try:
        layout = release_layout()
        with acquire(shared=True) as handle:
            if handle.names() != {'operation.committed'}:
                raise LaunchError('未完了または不明な操作記録があります')
            record = parse(handle.read('operation.committed')[0], parent=layout.parent,
                           forwarder_dir=layout.forwarder_dir)
            if record['operation'] == 'uninstall':
                raise LaunchError('削除済みの配置は起動できません')
            validate_recorded_entry(layout.parent / 'entry', record['contract'])
            validate_install_candidate(layout.parent / 'runtime', record['contract']['version'],
                                       record['runtime_files'])
            main_file = layout.parent / 'runtime/versions' / record['contract']['version'] / 'dpane'
            if not main_file.is_file():
                raise RuntimeError('起動対象がありません')
            sys.path.insert(0, str(main_file.parent))
            sys.argv[0] = str(main_file)
            runpy.run_path(sys.argv[0], run_name='__main__')
    except (EntryError, LaunchError, OperationRecordError, InstallationPathError,
            RegistryError, OSError, RuntimeError) as error:
        print(f'Dpane: 起動できません: {error}', file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
