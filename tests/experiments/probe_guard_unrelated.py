#!/usr/bin/env python3
"""Probe an unmet guard requirement using disposable formal-installation fixtures.

The test supplies and removes the guard itself. Exit 1 means the real formal
installer stopped on the unrelated edit; no user installation is exercised.
"""
import sys
from unittest.mock import patch

from tests.test_formal_installation import FormalInstallationTests
import installation_install


def main():
    case = FormalInstallationTests('test_guard_model_wraps_separate_candidate_lifecycle')
    case.setUp()
    original = installation_install.FormalInstaller.uninstall
    observed = {'failure': None, 'preserved': False}

    def inject_unrelated(installer):
        path = case.home.parent / 'config/mimeapps.list'
        with path.open('ab') as stream:
            stream.write(b'text/plain=unrelated.desktop;\n')
        try:
            return original(installer)
        except installation_install.InstallationError as error:
            observed['failure'] = str(error)
            observed['preserved'] = b'text/plain=unrelated.desktop;' in path.read_bytes()
            raise

    try:
        with patch.object(installation_install.FormalInstaller, 'uninstall', inject_unrelated):
            try:
                case.test_guard_model_wraps_separate_candidate_lifecycle()
            except installation_install.InstallationError:
                if not observed['preserved']:
                    print('FAIL: unrelated setting was not preserved', file=sys.stderr)
                else:
                    print('UNMET: unrelated setting preserved, but uninstall stopped: '
                          + str(observed['failure']), file=sys.stderr)
                return 1
            except AssertionError as error:
                # The model expects the pre-edit guard bytes after uninstall;
                # any new behavior needs a purpose-built acceptance test.
                print(f'UNRESOLVED: inspect the post-uninstall state: {error}', file=sys.stderr)
                return 2
            print('UNRESOLVED: add a post-uninstall preservation assertion', file=sys.stderr)
            return 2
    finally:
        case.doCleanups()


if __name__ == '__main__':
    sys.exit(main())
