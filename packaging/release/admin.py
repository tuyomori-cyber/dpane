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
    parser.add_argument('command', choices=('inspect', 'recover-first-commit'))
    args = parser.parse_args()
    if args.command == 'inspect':
        print(json.dumps(inspect(), ensure_ascii=False, sort_keys=True))
        return 0
    from installation_joint import JointInstallError, recover_joint_first_commit
    from installation_entry import EntryError
    from installation_launch import LaunchError
    try:
        home = paths.management_directory().parents[2]
        recover_joint_first_commit(home / '.local/lib/dpane', home / '.local/bin')
    except (JointInstallError, EntryError, LaunchError, paths.InstallationPathError,
            registry.RegistryError, foundation.FoundationError, OSError) as error:
        print(f'Dpane: 初回確定を復旧できません: {error}', file=sys.stderr)
        return 3
    print('初回確定の二重名を照合して復旧しました。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
