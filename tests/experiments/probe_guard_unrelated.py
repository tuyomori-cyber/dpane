#!/usr/bin/env python3
"""Probe an unmet requirement in disposable formal-installation fixtures.

The guard is installed by the test, not Dpane. Exit 1 means an unrelated edit
was preserved but formal uninstall stopped. No user installation is exercised.
"""
import os
from pathlib import Path
import sys
from unittest.mock import patch

from tests.test_formal_installation import FormalInstallationTests
import installation_install
import mime_recovery


def main():
    case = FormalInstallationTests('test_gio_default_candidate_lifecycle')
    case.setUp()
    try:
        root = Path(case.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(case.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(case.payload, case.entry)
            installer.install_basic('1.0')
            installer.register_candidate()
            mime_recovery.set_default_file_manager()
            mime_recovery.restore()
            with target.open('ab') as stream:
                stream.write(b'text/plain=unrelated.desktop;\n')
            try:
                installer.uninstall()
            except installation_install.InstallationError as error:
                if b'text/plain=unrelated.desktop;' not in target.read_bytes():
                    print('FAIL: unrelated setting was not preserved', file=sys.stderr)
                else:
                    print('UNMET: unrelated setting preserved, but uninstall stopped: ' + str(error),
                          file=sys.stderr)
                return 1
            if b'text/plain=unrelated.desktop;' not in target.read_bytes():
                print('FAIL: uninstall lost the unrelated setting', file=sys.stderr)
                return 1
            print('PASS: uninstall retained the unrelated setting')
            return 0
    finally:
        case.doCleanups()


if __name__ == '__main__':
    sys.exit(main())
