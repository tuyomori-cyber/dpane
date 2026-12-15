#!/usr/bin/python3 -I
"""Candidate fixed entry for the joint test record; not a release launcher."""
import runpy
import sys
from pathlib import Path

sys.dont_write_bytecode = True

# A candidate builder fixes these paths before the bundle is inventoried.
PARENT = None
FORWARDER_DIR = None


def main():
    if PARENT is None or FORWARDER_DIR is None:
        print('Dpane: 未設定の起動入口です', file=sys.stderr)
        return 3
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from installation_joint import JointInstallError, verified_joint_runtime
    from installation_entry import EntryError
    from installation_launch import LaunchError
    from installation_paths import InstallationPathError
    from installation_registry import RegistryError

    try:
        with verified_joint_runtime(Path(PARENT), Path(FORWARDER_DIR), require_fixed_config=True) as target:
            main_file = target / 'dpane-main'
            if not main_file.is_file():
                raise RuntimeError('起動対象がありません')
            sys.path.insert(0, str(target))
            sys.argv[0] = str(main_file)
            runpy.run_path(sys.argv[0], run_name='__main__')
    except (JointInstallError, EntryError, LaunchError, InstallationPathError,
            RegistryError, OSError, RuntimeError) as error:
        print(f'Dpane: 起動できません: {error}', file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
