"""Fixed per-user installation management location; creates no files."""
import os
from pathlib import Path
import pwd


class InstallationPathError(Exception):
    pass


def management_directory():
    """Use the account database home, independently of HOME and XDG settings."""
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError as error:
        raise InstallationPathError('ユーザーのホームを取得できません') from error
    if not isinstance(home, str) or not home or not Path(home).is_absolute() or '\0' in home:
        raise InstallationPathError('ユーザーのホームが不正です')
    return Path(home) / '.local' / 'state' / 'dpane-installation'
