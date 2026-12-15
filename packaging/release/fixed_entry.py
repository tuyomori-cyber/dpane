#!/usr/bin/python3 -I
"""Candidate fixed entry; install only after ownership management is connected."""
import runpy
import sys
from pathlib import Path

# Isolated mode ignores PYTHONDONTWRITEBYTECODE. Installed files must remain
# identical to their recorded inventory across the CLI-to-GUI handoff.
sys.dont_write_bytecode = True

# The installer replaces this literal before recording the bundle's contents.
DESTINATION = None


def main():
    if DESTINATION is None:
        print('Dpane: 未設定の起動入口です', file=sys.stderr)
        return 3
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from installation_launch import LaunchError, verified_runtime

    try:
        with verified_runtime(Path(DESTINATION)) as target:
            # The CLI's child cannot inherit the verifier's close-on-exec fd.
            target = target.resolve(strict=True)
            main_file = target / 'dpane-main'
            if not main_file.is_file():
                raise RuntimeError('起動対象がありません')
            sys.path.insert(0, str(target))
            sys.argv[0] = str(main_file)
            runpy.run_path(sys.argv[0], run_name='__main__')
    except (LaunchError, OSError, RuntimeError) as error:
        print(f'Dpane: 起動できません: {error}', file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
