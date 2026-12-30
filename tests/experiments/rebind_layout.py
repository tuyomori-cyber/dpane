"""Read-only formal-layout verification for isolated R/C/J operations."""
import os
import stat

import installation_entry
import installation_install
import installation_launch as launch
import installation_paths as paths
import installation_settings
from tests.experiments import rebind_journal as journal


class LayoutError(Exception):
    pass


def verify(record, parent_fd, forwarder_fd, *, update=None, prune=None):
    """Verify current known objects; operation adapter checks its partial target."""
    layout = paths.release_layout()
    if record.get('parent') != str(layout.parent) or record.get('forwarder_dir') != str(layout.forwarder_dir):
        raise LayoutError('固定配置先が一致しません')
    ref = record.get('mime_recovery')
    if isinstance(ref, dict):
        mime = dict(ref)
        mime.pop('seal', None)
        journal._validate_next(dict(record, mime_recovery=mime))
    else:
        import installation_operation
        installation_operation.validate(record, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    paths.verify_release_directory_path(layout.parent, parent_fd)
    paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
    installation_settings.validate_existing(record['config_directory'])
    installation_entry.validate_recorded_entry(layout.parent / 'entry', record['contract'])
    installation_install.FormalInstaller(layout.parent, layout.parent)._validate_forwarder(forwarder_fd, record['forwarder'])
    runtime = launch._directory(parent_fd, 'runtime')
    try:
        if launch._marker(runtime) != {'schema': 1, 'kind': 'isolated-install'}:
            raise LayoutError('稼働領域の記録が一致しません')
        allowed_runtime = {launch.MARKER, 'versions', 'current'} | ({'current.next'} if update else set())
        names = set(os.listdir(runtime))
        if not {launch.MARKER, 'versions', 'current'} <= names <= allowed_runtime:
            raise LayoutError('稼働領域に不明な項目があります')
        link = os.stat('current', dir_fd=runtime, follow_symlinks=False)
        if not stat.S_ISLNK(link.st_mode):
            raise LayoutError('稼働版リンクが不正です')
        allowed_targets = {'versions/' + record['contract']['version']}
        if update:
            allowed_targets.add('versions/' + update['version'])
            if 'current.next' in names:
                next_link = os.stat('current.next', dir_fd=runtime, follow_symlinks=False)
                if (not stat.S_ISLNK(next_link.st_mode)
                        or [next_link.st_dev, next_link.st_ino] != update['new_link']
                        or os.readlink('current.next', dir_fd=runtime) != 'versions/' + update['version']):
                    raise LayoutError('更新用リンクが一致しません')
        if os.readlink('current', dir_fd=runtime) not in allowed_targets:
            raise LayoutError('稼働版リンクが一致しません')
        versions = launch._directory(runtime, 'versions')
        try:
            known = {record['contract']['version']: record['runtime_files'], **record['retained']}
            found = set(os.listdir(versions))
            expected = set(known)
            if prune:
                if prune['version'] not in record['retained'] or known[prune['version']] != prune['files']:
                    raise LayoutError('整理対象が確定記録と一致しません')
                expected.discard(prune['version'])
                if prune['version'] in found:
                    expected.add(prune['version'])
            if update:
                for extra in (update['version'], update['version'] + '.staging'):
                    if extra in found:
                        expected.add(extra)
            if found != expected:
                raise LayoutError('保持版一覧に不明な項目があります')
            for name, files in known.items():
                if prune and name == prune['version']:
                    continue
                if launch._validate_version(versions, name) != files:
                    raise LayoutError('保持版の内容が一致しません')
            if found != set(os.listdir(versions)):
                raise LayoutError('保持版一覧が変更されました')
        finally:
            os.close(versions)
        if [os.fstat(runtime).st_dev, os.fstat(runtime).st_ino] != [
                os.stat('runtime', dir_fd=parent_fd, follow_symlinks=False).st_dev,
                os.stat('runtime', dir_fd=parent_fd, follow_symlinks=False).st_ino]:
            raise LayoutError('稼働領域が置換されました')
    finally:
        os.close(runtime)
    paths.verify_release_directory_path(layout.parent, parent_fd)
    paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
    return True
