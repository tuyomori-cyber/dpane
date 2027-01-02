#!/usr/bin/python3
"""Build a release runtime candidate in a new, caller-specified directory.

This creates no launcher or installer and does not register the application.
An incomplete output is retained on failure and must not be installed.
"""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[2]
RUNTIME_FILES = (
    'dpane', 'app.py', 'application_profile.py', 'bookmarks.py', 'error_log.py',
    'external_batch_validation.py', 'external_cli.py', 'external_requests.py',
    'external_targets.py', 'file_icons.py', 'file_operations.py', 'trash_operations.py', 'keybindings.py',
    'path_completion.py', 'validation_slots.py', 'validation_worker.py', 'desktop_launch.py',
    'ui/index.html', 'ui/startup-minimal.html', 'ui/style.css', 'ui/app.js',
    'ui/icons/archive.svg', 'ui/icons/audio.svg', 'ui/icons/broken-link.svg',
    'ui/icons/code.svg', 'ui/icons/document.svg', 'ui/icons/executable.svg',
    'ui/icons/image.svg', 'ui/icons/link.svg', 'ui/icons/text.svg',
    'ui/icons/unknown.svg', 'ui/icons/video.svg',
    'icon/window-16.png', 'icon/window-32.png', 'icon/window-48.png',
    'icon/window-64.png', 'icon/window-128.png',
)

REBIND_SUPPORT = tuple('dpane_rebind/' + name for name in (
    '__init__.py', 'rebind_access.py', 'rebind_manager.py', 'rebind_journal.py', 'rebind_restoration.py', 'rebind_state.py',
    'rebind_register_operation.py', 'rebind_default_operation.py', 'rebind_retire_operation.py',
    'rebind_layout.py', 'rebind_update_operation.py', 'rebind_prune.py', 'rebind_prune_operation.py'))

ENTRY_SUPPORT = ('installation_paths.py', 'installation_foundation.py',
                 'installation_registry.py', 'installation_launch.py',
                 'installation_contract.py', 'installation_entry.py', 'installation_joint.py',
                 'installation_operation.py', 'mime_restore_plan.py', 'mime_recovery.py',
                 'installation_install.py', 'installation_settings.py', 'keybindings.py',
                 'desktop_registration.py', 'candidate_default_probe.py', 'candidate_desktop.py',
                 'menu_registration.py') + REBIND_SUPPORT
ADMIN_SUPPORT = ('installation_paths.py', 'installation_foundation.py', 'installation_registry.py',
                 'installation_launch.py', 'installation_contract.py', 'installation_entry.py',
                 'installation_joint.py', 'installation_operation.py', 'installation_install.py',
                 'installation_settings.py', 'keybindings.py', 'mime_restore_plan.py', 'mime_recovery.py',
                 'desktop_registration.py', 'candidate_default_probe.py', 'candidate_desktop.py',
                 'menu_registration.py', 'rebind_entry_template.py') + REBIND_SUPPORT

ARCHIVE_DOCUMENTS = (('LICENSE', 'LICENSE'),
                     ('packaging/release/INSTALL.md', 'INSTALL.md'),
                     ('packaging/release/CLI.md', 'CLI.md'),
                     ('docs/操作ガイド.md', 'GUI.md'))


def copy_archive_documents(destination, *, source_root=ROOT):
    """Copy only the selected regular documents, without following source links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        root = os.open(source_root, flags)
        stack.callback(os.close, root)
        for source_name, output_name in ARCHIVE_DOCUMENTS:
            parent = os.dup(root)
            try:
                parts = Path(source_name).parts
                for component in parts[:-1]:
                    child = os.open(component, flags, dir_fd=parent)
                    os.close(parent)
                    parent = child
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=parent)
            finally:
                os.close(parent)
            with os.fdopen(fd, 'rb') as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise ValueError(f'配布元が通常ファイルではありません: {source_name}')
                target = Path(destination) / output_name
                with target.open('xb') as output:
                    shutil.copyfileobj(source, output)
                os.chmod(target, 0o600)


def source_path(name):
    """Map a release inventory name to its development-tree source."""
    if name == 'dpane' or name.endswith('.py') or name.startswith('dpane_rebind/'):
        return 'src/' + name
    return name


def build_admin_candidate(destination, *, source_root=ROOT):
    """Build an independent read-only diagnostic candidate in a new directory."""
    source_root = Path(source_root)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        root = os.open(source_root, flags)
        stack.callback(os.close, root)
        files = []
        for source_name, output_name in [
            ('packaging/release/admin.py', 'dpane-admin'),
            *((('packaging/release/formal_entry.py' if name == 'rebind_entry_template.py' else source_path(name)), name)
              for name in ADMIN_SUPPORT),
        ]:
            parent = os.dup(root)
            try:
                parts = Path(source_name).parts
                for component in parts[:-1]:
                    child = os.open(component, flags, dir_fd=parent)
                    os.close(parent)
                    parent = child
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=parent)
            finally:
                os.close(parent)
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f'配布元が通常ファイルではありません: {source_name}')
            files.append((fd, output_name))
        destination = Path(destination)
        destination.mkdir(mode=0o700)
        for fd, name in files:
            target = destination / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with os.fdopen(os.dup(fd), 'rb') as source, target.open('xb') as output:
                shutil.copyfileobj(source, output)
            os.chmod(target, 0o700 if name == 'dpane-admin' else 0o600)


def build_entry_candidate(destination, install_destination, *, source_root=ROOT, joint=False,
                          forwarder_dir=None, formal=False):
    """Build an uninstalled fixed-entry candidate in a new directory.

    This does not establish ownership or make the bundle safe to install.
    Partial outputs are retained on failure.
    """
    if install_destination is not None:
        install_destination = os.fspath(install_destination)
    if (install_destination is not None and (not isinstance(install_destination, str) or not os.path.isabs(install_destination)
            or '\0' in install_destination
            or any(part == '..' for part in install_destination.split('/'))
            or Path(install_destination).name in ('', '.', '..'))):
        raise ValueError('配置先には正規の絶対パスが必要です')
    if forwarder_dir is not None:
        forwarder_dir = os.fspath(forwarder_dir)
    if (joint and ((install_destination is None) != (forwarder_dir is None))
            or (not joint and forwarder_dir is not None)
            or (forwarder_dir is not None and (not isinstance(forwarder_dir, str)
                or not os.path.isabs(forwarder_dir) or '\0' in forwarder_dir
                or any(part == '..' for part in forwarder_dir.split('/'))))):
        raise ValueError('転送ファイルの親には正規の絶対パスが必要です')
    source_root = Path(source_root)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        root = os.open(source_root, flags)
        stack.callback(os.close, root)
        files = []
        for source_name, output_name in [
            ('packaging/release/joint_entry.py' if joint else
             ('packaging/release/formal_entry.py' if formal else 'packaging/release/fixed_entry.py'),
             'dpane-entry'),
            *((source_path(name), name) for name in ENTRY_SUPPORT),
        ]:
            parent = os.dup(root)
            try:
                parts = Path(source_name).parts
                for component in parts[:-1]:
                    child = os.open(component, flags, dir_fd=parent)
                    os.close(parent)
                    parent = child
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=parent)
            finally:
                os.close(parent)
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f'配布元が通常ファイルではありません: {source_name}')
            files.append((fd, output_name))
        destination = Path(destination)
        destination.mkdir(mode=0o700)
        for fd, name in files:
            with os.fdopen(os.dup(fd), 'rb') as source:
                content = source.read()
            if name == 'dpane-entry':
                values = () if formal else ((b'PARENT = None', 'PARENT', install_destination),
                          (b'FORWARDER_DIR = None', 'FORWARDER_DIR', forwarder_dir)) if joint else (
                              (b'DESTINATION = None', 'DESTINATION', install_destination),)
                for marker, variable, value in values:
                    if content.count(marker) != 1:
                        raise ValueError('入口の設定位置が不正です')
                    if value is not None:
                        content = content.replace(marker, (variable + ' = ' + repr(value)).encode())
            target = destination / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open('xb') as output:
                output.write(content)
            os.chmod(target, 0o700 if name == 'dpane-entry' else 0o600)


def build_archive_candidate(output, *, source_root=ROOT, version='1.0.0'):
    """Create an archive candidate; release approval is a separate decision."""
    with tempfile.TemporaryDirectory(prefix='dpane-archive-') as temporary:
        root = Path(temporary)
        build_payload(root / 'runtime', source_root=source_root)
        write_candidate_requirements(root / 'runtime', version)
        build_entry_candidate(root / 'entry', None, source_root=source_root, formal=True)
        build_admin_candidate(root / 'admin', source_root=source_root)
        copy_archive_documents(root, source_root=source_root)
        # Exclusive creation preserves an existing archive. A failed build may
        # leave a partial new archive for inspection, never silently replace it.
        with open(output, 'xb') as stream, tarfile.open(fileobj=stream, mode='w:gz') as archive:
            for path in sorted(root.rglob('*')):
                relative = path.relative_to(root)
                info = archive.gettarinfo(str(path), arcname=str(Path('dpane-candidate') / relative))
                info.uid = info.gid = 0
                info.uname = info.gname = ''
                info.mtime = 0
                if info.isdir():
                    # The archive is later used as an install source.  Its
                    # private bundles must pass the same no-group-write path
                    # checks as a freshly built candidate.
                    info.mode = 0o700
                if info.isfile():
                    with path.open('rb') as source:
                        archive.addfile(info, source)
                elif info.isdir():
                    archive.addfile(info)
                else:
                    raise ValueError('配布候補に不正な項目があります')


def write_candidate_requirements(payload, version):
    """Emit the tested candidate requirements into a freshly built payload."""
    if (not isinstance(version, str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', version)
            or version.endswith('.staging')):
        raise ValueError('配布候補の版が不正です')
    requirements = {'schema': 1, 'entry_format': 1, 'record_format': 1,
                    'payload_abi': 1, 'admin_format': 1, 'version': version}
    target = Path(payload) / 'candidate-requirements.json'
    with target.open('x', encoding='utf-8') as output:
        json.dump(requirements, output, sort_keys=True, separators=(',', ':'))
        output.write('\n')
    os.chmod(target, 0o600)


def build_payload(destination, *, source_root=ROOT, config_directory=None):
    """Copy the explicit runtime inventory; never replace an existing output."""
    if config_directory is not None:
        config_directory = os.fspath(config_directory)
        if (not isinstance(config_directory, str) or not os.path.isabs(config_directory)
                or '\0' in config_directory or any(part == '..' for part in config_directory.split('/'))
                or Path(config_directory).name in ('', '.', '..')):
            raise ValueError('設定先には正規の絶対パスが必要です')
    source_root = Path(source_root)
    destination = Path(destination)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        root_fd = os.open(source_root, directory_flags)
        stack.callback(os.close, root_fd)
        sources = []
        for name in RUNTIME_FILES:
            relative = ('packaging/release/application_profile.py'
                        if name == 'application_profile.py' else source_path(name))
            parts = Path(relative).parts
            parent_fd = os.dup(root_fd)
            try:
                for component in parts[:-1]:
                    child = os.open(component, directory_flags, dir_fd=parent_fd)
                    os.close(parent_fd)
                    parent_fd = child
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f'配布元が通常ファイルではありません: {relative}')
            sources.append((fd, name))
        destination.mkdir(mode=0o700)
        for fd, name in sources:
            target = destination / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with os.fdopen(os.dup(fd), 'rb') as source, target.open('xb') as output:
                if name == 'application_profile.py' and config_directory is not None:
                    data = source.read()
                    marker = b'CONFIG_DIR = None'
                    if data.count(marker) != 1:
                        raise ValueError('設定先の埋込み位置が不正です')
                    output.write(data.replace(marker, ('CONFIG_DIR = ' + repr(config_directory)).encode()))
                else:
                    shutil.copyfileobj(source, output)
            os.chmod(target, 0o700 if name == 'dpane' else 0o600)


def bind_test_entry(destination, entry):
    """Bind a candidate to an absolute test entry before its manifest is made.

    This is an isolated-test helper, not a production entry installation.
    On interruption it preserves the partial candidate for inspection.
    """
    entry = os.fspath(entry)
    if (not isinstance(entry, str) or not os.path.isabs(entry) or '\0' in entry
            or any(part == '..' for part in entry.split('/'))):
        raise ValueError('試験用入口には絶対パスが必要です')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open(destination, flags)
    try:
        info = os.stat('dpane', dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('配布候補の起動ファイルが不正です')
        # link() refuses an existing name; do not replace an unknown file.
        os.link('dpane', 'dpane-main', src_dir_fd=directory, dst_dir_fd=directory,
                follow_symlinks=False)
        linked = os.stat('dpane-main', dir_fd=directory, follow_symlinks=False)
        current = os.stat('dpane', dir_fd=directory, follow_symlinks=False)
        if ((linked.st_dev, linked.st_ino) != (info.st_dev, info.st_ino)
                or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                or not stat.S_ISREG(linked.st_mode) or linked.st_nlink != 2):
            raise ValueError('起動ファイルが結合中に変更されました')
        os.unlink('dpane', dir_fd=directory)
        fd = os.open('dpane', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o700, dir_fd=directory)
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            output.write('#!/usr/bin/python3\nimport os, sys\n'
                         f'os.execv({entry!r}, [{entry!r}, *sys.argv[1:]])\n')
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-candidate', action='store_true',
                        help='判定前の配布候補tar.gzを作成する（正式リリースは別途判定）')
    parser.add_argument('--version', default='1.0.0', help='試験用配布候補の本体版')
    parser.add_argument('destination', help='新規作成する配布候補ディレクトリまたはtar.gz')
    args = parser.parse_args()
    try:
        if args.archive_candidate:
            build_archive_candidate(args.destination, version=args.version)
        else:
            build_payload(args.destination)
    except (OSError, ValueError) as error:
        parser.exit(1, f'配布候補を作成できません: {error}\n')


if __name__ == '__main__':
    main()
