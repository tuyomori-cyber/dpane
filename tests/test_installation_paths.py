import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import installation_paths as paths


def _compete_for_foundation(home, barrier, release, results):
    import installation_foundation as foundation
    real_fstat, real_stat = os.fstat, os.stat
    mapped_uid = real_stat('/').st_uid
    def normalize(info):
        if mapped_uid != 0 and mapped_uid != os.getuid() and info.st_uid == mapped_uid:
            values = list(info)
            values[4] = 0
            return os.stat_result(values)
        return info
    try:
        with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=home)), \
             patch.object(paths.os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd))), \
             patch.object(paths.os, 'stat', side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw))):
            fd = paths.prepare_shared_directories(home, ['.local', 'state'])
            identity = (os.fstat(fd).st_dev, os.fstat(fd).st_ino)
            os.close(fd)
            barrier.wait(timeout=10)
            try:
                fd = foundation.initialize()
            except foundation.FoundationError:
                results.put(('rejected', identity))
            else:
                try:
                    results.put(('initialized', identity))
                    if not release.wait(timeout=10):
                        raise RuntimeError('release timed out')
                finally:
                    os.close(fd)
    except BaseException as error:
        results.put(('error', repr(error)))


class InstallationPathsTests(unittest.TestCase):
    def test_account_home_ignores_environment(self):
        with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir='/home/test user')), \
             patch.dict(os.environ, {'HOME': '/tmp/other', 'XDG_STATE_HOME': '/tmp/custom'}):
            self.assertEqual(paths.management_directory(), Path('/home/test user/.local/state/dpane-installation'))

    def test_missing_or_invalid_home_fails(self):
        with patch.object(paths.pwd, 'getpwuid', side_effect=KeyError):
            with self.assertRaises(paths.InstallationPathError):
                paths.management_directory()
        for home in ('', 'relative', '/tmp/\0bad', '/tmp/../other'):
            with self.subTest(home=home), patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=home)):
                with self.assertRaises(paths.InstallationPathError):
                    paths.management_directory()

    def test_release_layout_uses_account_home_and_does_not_create_paths(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / 'account home'
            with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))), \
                 patch.dict(os.environ, {'HOME': '/different', 'XDG_STATE_HOME': '/other'}):
                layout = paths.release_layout()
            self.assertEqual(layout.home, home)
            self.assertEqual(layout.parent, home / '.local/lib/dpane')
            self.assertEqual(layout.forwarder_dir, home / '.local/bin')
            self.assertEqual(layout.management, home / '.local/state/dpane-installation')
            self.assertFalse(home.exists())

    def test_initial_config_uses_absolute_xdg_or_account_home_once(self):
        with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir='/home/account')), \
             patch.dict(os.environ, {'HOME': '/other', 'XDG_CONFIG_HOME': '/tmp/設定'}, clear=True):
            self.assertEqual(paths.initial_config_directory(), Path('/tmp/設定/dpane'))
            os.environ['XDG_CONFIG_HOME'] = 'relative'
            self.assertEqual(paths.initial_config_directory(), Path('/home/account/.config/dpane'))
            os.environ['XDG_CONFIG_HOME'] = ''
            self.assertEqual(paths.initial_config_directory(), Path('/home/account/.config/dpane'))
            os.environ['XDG_CONFIG_HOME'] = '/tmp/../unsafe'
            with self.assertRaises(paths.InstallationPathError):
                paths.initial_config_directory()


class ExistingManagementDirectoryTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.directory = self.home / '.local/state/dpane-installation'
        self.directory.mkdir(parents=True, mode=0o700)
        (self.home / '.local').chmod(0o700)
        (self.home / '.local/state').chmod(0o700)
        self.directory.chmod(0o700)
        self.account = patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(self.home)))
        self.account.start()
        self.addCleanup(self.account.stop)

    def test_opens_fixed_directory_ignoring_environment(self):
        with patch.dict(os.environ, {'HOME': '/elsewhere', 'XDG_STATE_HOME': '/elsewhere/state'}):
            fd = paths.open_management_directory()
        try:
            self.assertEqual(os.fstat(fd).st_ino, self.directory.stat().st_ino)
        finally:
            os.close(fd)

    def test_rejects_links_permissions_and_missing_directory(self):
        self.directory.chmod(0o755)
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()
        self.directory.chmod(0o700)
        (self.home / '.local').chmod(0o722)
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()
        (self.home / '.local').chmod(0o700)
        self.directory.rmdir()
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()
        self.directory.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()
        self.directory.unlink()
        state = self.home / '.local/state'
        state.rmdir()
        state.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()


class SecureDirectoryTests(unittest.TestCase):
    def setUp(self):
        # Some sandboxes map system-owned ancestors to the unprivileged
        # overflow UID. Simulate the usual root ownership without weakening
        # the path policy for an actual filesystem.
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid != 0 and info.st_uid == mapped_uid:
                values = list(info)
                values[4] = 0
                return os.stat_result(values)
            return info
        fstat = patch.object(paths.os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd)))
        stat_patch = patch.object(paths.os, 'stat', side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw)))
        fstat.start()
        stat_patch.start()
        self.addCleanup(fstat.stop)
        self.addCleanup(stat_patch.stop)

    def test_existing_path_without_links(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / '空白 日本語'
            directory.mkdir(mode=0o700)
            fd = paths.open_existing_directory(directory)
            try:
                self.assertEqual(os.fstat(fd).st_ino, directory.stat().st_ino)
            finally:
                os.close(fd)

    def test_shared_parent_requires_explicit_opt_in_and_private_group(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / 'shared'
            shared.mkdir(mode=0o700)
            shared.chmod(0o775)
            with self.assertRaises(paths.InstallationPathError):
                paths.open_existing_directory(shared)
            fd = paths.open_existing_directory(shared, shared_paths=(str(shared),))
            os.close(fd)
            other = SimpleNamespace(pw_gid=shared.stat().st_gid, pw_uid=os.getuid() + 1)
            with patch.object(paths.pwd, 'getpwall', return_value=[other]):
                with self.assertRaises(paths.InstallationPathError):
                    paths.open_existing_directory(shared, shared_paths=(str(shared),))
            with patch.object(paths.grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=['other'])), \
                    patch.object(paths.pwd, 'getpwnam', return_value=other):
                with self.assertRaises(paths.InstallationPathError):
                    paths.open_existing_directory(shared, shared_paths=(str(shared),))
            shared.chmod(0o777)
            with self.assertRaises(paths.InstallationPathError):
                paths.open_existing_directory(shared, shared_paths=(str(shared),))

    def test_shared_parent_rejects_extended_acl_and_symlink(self):
        import errno
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / 'shared'
            shared.mkdir(mode=0o700)
            shared.chmod(0o775)
            subprocess.run(['setfacl', '-m', f'u:{os.getuid()}:rwx', str(shared)], check=True)
            with self.assertRaises(paths.InstallationPathError):
                paths.open_existing_directory(shared, shared_paths=(str(shared),))
            subprocess.run(['setfacl', '-b', str(shared)], check=True)
            with patch.object(paths.os, 'getxattr', side_effect=OSError(errno.EOPNOTSUPP, 'unsupported')):
                with self.assertRaises(paths.InstallationPathError):
                    paths.open_existing_directory(shared, shared_paths=(str(shared),))
            link = Path(temp) / 'link'
            link.symlink_to(shared, target_is_directory=True)
            with self.assertRaises(paths.InstallationPathError):
                paths.open_existing_directory(link, shared_paths=(str(link),))

    def test_shared_child_creation_is_explicit_and_keeps_private_mode(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / 'shared'
            shared.mkdir(mode=0o700)
            shared.chmod(0o775)
            fd = paths.open_existing_directory(shared, shared_paths=(str(shared),))
            self.addCleanup(os.close, fd)
            with self.assertRaises(paths.InstallationPathError):
                paths.create_child_directory(fd, 'private')
            child, created = paths.create_child_directory(fd, 'private', shared_parent=True)
            try:
                self.assertTrue(created)
                self.assertEqual(os.fstat(child).st_mode & 0o777, 0o700)
            finally:
                os.close(child)
            (shared / 'existing').mkdir(mode=0o700)
            (shared / 'existing').chmod(0o775)
            with self.assertRaises(paths.InstallationPathError):
                paths.create_child_directory(fd, 'existing', allow_existing=True, shared_parent=True)
            child, created = paths.create_child_directory(fd, 'existing', allow_existing=True,
                                                           shared_parent=True, shared_child=True)
            os.close(child)
            self.assertFalse(created)

    def test_prepare_shared_path_preserves_existing_mode_and_neighbors(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            local = base / '.local'
            local.mkdir(mode=0o700)
            local.chmod(0o775)
            lib = local / 'lib'
            lib.mkdir(mode=0o700)
            lib.chmod(0o775)
            neighbor = lib / 'other-app'
            neighbor.write_text('keep')
            shared = (str(local), str(lib))
            fd = paths.prepare_shared_directories(base, ('.local', 'lib', 'dpane'),
                                                  shared_paths=shared)
            try:
                self.assertEqual(os.fstat(fd).st_mode & 0o777, 0o700)
            finally:
                os.close(fd)
            self.assertEqual(lib.stat().st_mode & 0o777, 0o775)
            self.assertEqual(neighbor.read_text(), 'keep')

    def test_shared_creation_preserves_child_with_inherited_extended_acl(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / 'shared'
            shared.mkdir(mode=0o700)
            shared.chmod(0o775)
            subprocess.run(['setfacl', '-m', f'd:u:{os.getuid()}:rwx', str(shared)], check=True)
            fd = paths.open_existing_directory(shared, shared_paths=(str(shared),))
            try:
                with self.assertRaises(paths.InstallationPathError):
                    paths.create_child_directory(fd, 'private', shared_parent=True)
            finally:
                os.close(fd)
            self.assertTrue((shared / 'private').is_dir())

    def test_shared_parent_permission_change_during_check_stops(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / 'shared'
            shared.mkdir(mode=0o700)
            shared.chmod(0o775)
            real_accounts = paths.pwd.getpwall
            def change_during_lookup():
                accounts = real_accounts()
                shared.chmod(0o777)
                return accounts
            with patch.object(paths.pwd, 'getpwall', side_effect=change_during_lookup):
                with self.assertRaises(paths.InstallationPathError):
                    paths.open_existing_directory(shared, shared_paths=(str(shared),))
            self.assertEqual(shared.stat().st_mode & 0o777, 0o777)

    def test_rejects_relative_parent_traversal_link_and_unsafe_permissions(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            directory = base / 'private'
            directory.mkdir(mode=0o700)
            link = base / 'link'
            link.symlink_to(directory, target_is_directory=True)
            for value in ('relative', f'{temp}/private/../private', str(link), str(base / 'missing')):
                with self.subTest(path=value), self.assertRaises(paths.InstallationPathError):
                    paths.open_existing_directory(value)
            directory.chmod(0o777)
            with self.assertRaises(paths.InstallationPathError):
                paths.open_existing_directory(directory)

    def test_create_child_requires_explicit_existing_and_preserves_failed_creation(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            parent = paths.open_existing_directory(temp)
            self.addCleanup(os.close, parent)
            child, created = paths.create_child_directory(parent, 'new')
            os.close(child)
            self.assertTrue(created)
            with self.assertRaises(paths.InstallationPathError):
                paths.create_child_directory(parent, 'new')
            child, created = paths.create_child_directory(parent, 'new', allow_existing=True)
            os.close(child)
            self.assertFalse(created)
            with patch.object(paths.os, 'fsync', side_effect=OSError('injected')):
                with self.assertRaises(paths.InstallationPathError):
                    paths.create_child_directory(parent, 'interrupted')
            self.assertTrue((Path(temp) / 'interrupted').is_dir())
            with self.assertRaises(paths.InstallationPathError):
                paths.create_child_directory(parent, 'interrupted')
            (Path(temp) / 'link').symlink_to(Path(temp) / 'new', target_is_directory=True)
            with self.assertRaises(paths.InstallationPathError):
                paths.create_child_directory(parent, 'link', allow_existing=True)

    def test_prepare_shared_ancestors_preserves_other_application_data(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            fd = paths.prepare_shared_directories(temp, ['.local', 'share'])
            os.close(fd)
            other = Path(temp) / '.local/share/other-app'
            other.write_text('keep')
            fd = paths.prepare_shared_directories(temp, ['.local', 'share'])
            os.close(fd)
            self.assertEqual(other.read_text(), 'keep')

    def test_release_parents_are_pinned_and_foreign_contents_are_preserved(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=temp)):
                parent, bin_dir = paths.prepare_release_parents()
                try:
                    layout = paths.release_layout()
                    self.assertEqual(os.fstat(parent).st_ino, layout.parent.stat().st_ino)
                    self.assertEqual(os.fstat(bin_dir).st_ino, layout.forwarder_dir.stat().st_ino)
                    (layout.parent / 'foreign').write_text('keep')
                finally:
                    os.close(parent)
                    os.close(bin_dir)
                parent, bin_dir = paths.prepare_release_parents()
                os.close(parent)
                os.close(bin_dir)
                self.assertEqual((layout.parent / 'foreign').read_text(), 'keep')

    def test_release_parent_rejects_existing_link_without_changing_target(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / '.local/lib').mkdir(parents=True, mode=0o700)
            target = home / 'foreign'
            target.mkdir()
            (target / 'keep').write_text('keep')
            (home / '.local/lib/dpane').symlink_to(target, target_is_directory=True)
            with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=temp)):
                with self.assertRaises(paths.InstallationPathError):
                    paths.prepare_release_parents()
            self.assertEqual((target / 'keep').read_text(), 'keep')

    def test_shared_bootstrap_sync_failure_retains_and_can_reuse_ancestor(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(paths.os, 'fsync', side_effect=OSError('injected')):
                with self.assertRaises(paths.InstallationPathError):
                    paths.prepare_shared_directories(temp, ['.local', 'state'])
            self.assertTrue((Path(temp) / '.local').is_dir())
            fd = paths.prepare_shared_directories(temp, ['.local', 'state'])
            os.close(fd)
            self.assertTrue((Path(temp) / '.local/state').is_dir())

    def test_shared_bootstrap_rejects_link_and_invalid_names_before_creation(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / 'link').symlink_to(temp, target_is_directory=True)
            for names in (['link', 'child'], ['new', '..'], ['new', 'a/b']):
                with self.subTest(names=names), self.assertRaises(paths.InstallationPathError):
                    paths.prepare_shared_directories(temp, names)
            self.assertFalse((Path(temp) / 'new').exists())
            self.assertFalse((Path(temp) / 'child').exists())

    def test_concurrent_shared_bootstrap(self):
        import concurrent.futures
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            def prepare():
                fd = paths.prepare_shared_directories(temp, ['.local', 'state'])
                try:
                    return os.fstat(fd).st_ino
                finally:
                    os.close(fd)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                first, second = list(pool.map(lambda _: prepare(), range(2)))
            self.assertEqual(first, second)

    def test_processes_prepare_shared_parents_and_compete_for_foundation(self):
        import multiprocessing
        import queue
        import tempfile
        import installation_foundation as foundation
        with tempfile.TemporaryDirectory() as temp:
            context = multiprocessing.get_context('spawn')
            barrier = context.Barrier(2)
            release = context.Event()
            results = context.Queue()

            processes = [context.Process(target=_compete_for_foundation,
                                         args=(temp, barrier, release, results)) for _ in range(2)]
            for process in processes:
                process.start()
            try:
                observed = [results.get(timeout=15), results.get(timeout=15)]
            except queue.Empty:
                self.fail('initialization processes did not report in time')
            finally:
                release.set()
                for process in processes:
                    process.join(timeout=15)
                    if process.is_alive():
                        process.terminate()
                        process.join()
            self.assertEqual(sorted(result[0] for result in observed), ['initialized', 'rejected'], observed)
            self.assertEqual(observed[0][1], observed[1][1])
            self.assertTrue(all(process.exitcode == 0 for process in processes))
            with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=temp)):
                fd = foundation.acquire(exclusive=True)
                os.close(fd)

    def test_shared_bootstrap_detects_parent_replacement_before_next_child(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            replacement = base / 'replacement'
            replacement.mkdir(mode=0o700)
            original_verify = paths.verify_directory_path
            def replace_after_first_child(path, fd):
                if Path(path) == base / '.local' and not (base / 'old').exists():
                    (base / '.local').rename(base / 'old')
                    replacement.rename(base / '.local')
                return original_verify(path, fd)
            with patch.object(paths, 'verify_directory_path', side_effect=replace_after_first_child):
                with self.assertRaises(paths.InstallationPathError):
                    paths.prepare_shared_directories(temp, ['.local', 'state'])
            self.assertFalse((base / '.local/state').exists())
            self.assertFalse((base / 'old/state').exists())

    def test_shared_bootstrap_each_sync_failure_can_be_retried(self):
        import tempfile
        real_fsync = os.fsync
        for point in range(1, 9):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as temp:
                count = 0
                def fail_at_point(fd):
                    nonlocal count
                    count += 1
                    if count == point:
                        raise OSError('injected sync failure')
                    return real_fsync(fd)
                with patch.object(paths.os, 'fsync', side_effect=fail_at_point):
                    with self.assertRaises(paths.InstallationPathError):
                        paths.prepare_shared_directories(temp, ['.local', 'state'])
                fd = paths.prepare_shared_directories(temp, ['.local', 'state'])
                os.close(fd)

    def test_shared_bootstrap_process_exit_after_each_sync_can_be_retried(self):
        import subprocess
        import sys
        import tempfile
        script = '''
import os, sys
import installation_paths as paths
real_fstat, real_stat, real_fsync = os.fstat, os.stat, os.fsync
mapped_uid = real_stat('/').st_uid
def normalize(info):
    if mapped_uid != 0 and mapped_uid != os.getuid() and info.st_uid == mapped_uid:
        values = list(info)
        values[4] = 0
        return os.stat_result(values)
    return info
os.fstat = lambda fd: normalize(real_fstat(fd))
os.stat = lambda *a, **kw: normalize(real_stat(*a, **kw))
count = 0
def exit_after_sync(fd):
    global count
    real_fsync(fd)
    count += 1
    if count == int(sys.argv[2]):
        os._exit(42)
os.fsync = exit_after_sync
paths.prepare_shared_directories(sys.argv[1], ['.local', 'state'])
'''
        for point in range(1, 9):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as temp:
                result = subprocess.run([sys.executable, '-c', script, temp, str(point)],
                                        check=False, capture_output=True, text=True)
                self.assertEqual(result.returncode, 42, result.stderr)
                fd = paths.prepare_shared_directories(temp, ['.local', 'state'])
                os.close(fd)

    def test_shared_bootstrap_then_isolated_install_preserves_shared_parents(self):
        import tempfile
        import installation_foundation as foundation
        import installation_registry as registry
        from tests.experiments.bound_installation_probe import BoundInstallation
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / 'home'
            home.mkdir(mode=0o700)
            for names in (['.local', 'state'], ['.local', 'share']):
                fd = paths.prepare_shared_directories(home, names)
                os.close(fd)
            other = home / '.local/share/other-app'
            other.write_text('keep')
            source = home / 'source'
            source.mkdir(mode=0o700)
            (source / 'file').write_text('payload')
            with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
                lock = foundation.initialize()
                os.close(lock)
                with registry.initialize():
                    pass
                installation = BoundInstallation(source, home / '.local/share/dpane')
                installation.install('1.0')
                installation.uninstall()
            self.assertEqual(other.read_text(), 'keep')
            self.assertTrue((home / '.local/state').is_dir())
            self.assertTrue((home / '.local/share').is_dir())


if __name__ == '__main__':
    unittest.main()
