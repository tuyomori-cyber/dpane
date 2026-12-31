#!/usr/bin/python3
"""Read-only metadata and MIME inspection for the laptop test account.

Run as dpanetest. This script neither copies nor modifies files, does not start
Dpane or GIO, and does not claim that a non-session environment is an X11
session. Output may contain local paths, hashes, ACL entries and MIME handlers.
"""
import hashlib
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys


def inspect(path, *, mime=False, directory=False):
    print(f'\n[{path}]')
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        print('absent')
        return
    except OSError as exc:
        print(f'cannot inspect: {exc}')
        return
    print(f'type={stat.filemode(st.st_mode)} uid={st.st_uid} gid={st.st_gid} '
          f'links={st.st_nlink} size={st.st_size} dev={st.st_dev} inode={st.st_ino}')
    if stat.S_ISLNK(st.st_mode):
        print(f'link target={os.readlink(path)}')
        return
    try:
        print('xattrs=' + ','.join(os.listxattr(path, follow_symlinks=False)))
    except OSError as exc:
        print(f'xattrs unavailable: {exc}')
    try:
        result = subprocess.run(['/usr/bin/getfacl', '-cp', '--', str(path)],
                                text=True, capture_output=True, timeout=10)
        print('acl:\n' + (result.stdout if result.returncode == 0 else result.stderr).rstrip())
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'acl unavailable: {exc}')
    if directory and stat.S_ISDIR(st.st_mode):
        try:
            print('entries=' + ', '.join(sorted(os.listdir(path))))
        except OSError as exc:
            print(f'listing unavailable: {exc}')
    if stat.S_ISREG(st.st_mode):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if before.st_size > 4 * 1024 * 1024:
                    print('content too large for inspection')
                    return
                content = stream.read(4 * 1024 * 1024 + 1)
                after = os.fstat(stream.fileno())
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                print('file changed during inspection; stop')
                return
            print('sha256=' + hashlib.sha256(content).hexdigest())
            if mime:
                section = ''
                for line in content.decode('utf-8', errors='replace').splitlines():
                    stripped = line.strip()
                    if stripped.startswith('[') and stripped.endswith(']'):
                        section = stripped
                    elif stripped.startswith('inode/directory='):
                        print(f'{section} {stripped}')
        except OSError as exc:
            print(f'content unavailable: {exc}')


def main():
    account = pwd.getpwnam('dpanetest')
    if os.getuid() != account.pw_uid or account.pw_dir != '/home/dpanetest':
        sys.exit('Run as the existing dpanetest user with HOME /home/dpanetest; no changes made.')
    print(f'hostname={os.uname().nodename} uid={os.getuid()} gid={os.getgid()} account_home={account.pw_dir}')
    print('This is not an active-session or GIO-effective-default check.')
    home = Path(account.pw_dir)
    for path in [home, home / '.local', home / '.local/lib', home / '.local/bin',
                 home / '.local/state', home / '.config', home / '.local/share',
                 home / '.local/share/applications']:
        inspect(path)
    for path in [home / '.local/lib/dpane', home / '.local/bin/dpane',
                 home / '.local/state/dpane-installation-records',
                 home / '.local/state/dpane-k4-lock-update-20261223',
                 home / '.local/state/dpane-k4-20261223-backup',
                 home / '.local/share/applications/io.github.tuyomori_cyber.Dpane.desktop',
                 home / '.local/share/applications/io.github.tuyomori_cyber.Dpane.Menu.desktop']:
        inspect(path, directory=True)
    for path in [home / '.config/xfce-mimeapps.list', home / '.config/mimeapps.list',
                 home / '.local/share/applications/xfce-mimeapps.list',
                 home / '.local/share/applications/mimeapps.list',
                 Path('/etc/xdg/xdg-xubuntu/xfce-mimeapps.list'),
                 Path('/etc/xdg/xdg-xubuntu/mimeapps.list'),
                 Path('/etc/xdg/xfce-mimeapps.list'), Path('/etc/xdg/mimeapps.list')]:
        inspect(path, mime=True)
    print('\nStop on unknown, conflicting, unsafe or incomplete state. No ownership or operation authorization is inferred.')


if __name__ == '__main__':
    main()
