import ast
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('release_payload_builder',
                                              ROOT / 'packaging/release/build_payload.py')
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


class ReleasePayloadTests(unittest.TestCase):
    def test_unverified_mime_commands_refuse_without_touching_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / 'admin'
            builder.build_admin_candidate(bundle)
            for command in ('begin-default-file-manager-change',
                            'capture-default-file-manager-change',
                            'restore-default-file-manager'):
                with self.subTest(command=command):
                    result = subprocess.run([str(bundle / 'dpane-admin'), command],
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 3)
                    self.assertIn('使用できません', result.stderr)

    def test_archive_candidate_contains_formal_entry_and_independent_admin(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'dpane.tar.gz'
            builder.build_archive_candidate(target)
            with tarfile.open(target, 'r:gz') as archive:
                members = archive.getmembers()
                names = {m.name for m in members}
                self.assertTrue(all(m.isfile() or m.isdir() for m in members))
                self.assertEqual(len(members), len(names))
                self.assertIn('dpane-candidate/runtime/dpane', names)
                self.assertIn('dpane-candidate/admin/dpane-admin', names)
                self.assertIn('dpane-candidate/entry/installation_launch.py', names)
                self.assertIn('dpane-candidate/entry/installation_operation.py', names)
                entry = archive.extractfile('dpane-candidate/entry/dpane-entry').read()
            self.assertIn(b'release_layout', entry)
            self.assertIn(b'operation.committed', entry)
            original = target.read_bytes()
            with self.assertRaises(FileExistsError):
                builder.build_archive_candidate(target)
            self.assertEqual(target.read_bytes(), original)

    def test_admin_candidate_is_independent_and_refuses_existing_output(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / 'admin'
            builder.build_admin_candidate(bundle)
            self.assertEqual({p.name for p in bundle.iterdir()},
                             {'dpane-admin', *builder.ADMIN_SUPPORT})
            self.assertEqual((bundle / 'dpane-admin').stat().st_mode & 0o777, 0o700)
            with self.assertRaises(FileExistsError):
                builder.build_admin_candidate(bundle)
            self.assertTrue((bundle / 'dpane-admin').is_file())

    def test_archive_admin_installs_from_its_sibling_payload_without_source_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive = base / 'dpane.tar.gz'
            builder.build_archive_candidate(archive)
            with tarfile.open(archive, 'r:gz') as source:
                source.extractall(base / 'unpacked', filter='data')
            for directory in [base / 'unpacked', *(path for path in (base / 'unpacked').rglob('*')
                                                   if path.is_dir())]:
                directory.chmod(0o700)
            bundle = base / 'unpacked/dpane-candidate'
            home = base / 'home'
            home.mkdir(mode=0o700)
            admin = bundle / 'admin/dpane-admin'
            script = admin.read_text()
            setup = ("import installation_paths, os\nfrom types import SimpleNamespace\n"
                     f"installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(home)!r})\n"
                     "real_stat, real_fstat = os.stat, os.fstat\n"
                     "mapped_uid = real_stat('/').st_uid\n"
                     "def normalize(info):\n"
                     "    if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:\n"
                     "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                     "    return info\n"
                     "os.stat = lambda *a, **kw: normalize(real_stat(*a, **kw))\n"
                     "os.fstat = lambda fd: normalize(real_fstat(fd))\n")
            admin.write_text(script.replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
            result = subprocess.run([str(admin), 'install', '--version', '1.0'], cwd=base,
                                    env=dict(os.environ, HOME='/unused', PYTHONPATH=''),
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((home / '.local/lib/dpane/entry/dpane-entry').is_file())
            self.assertTrue((home / '.local/bin/dpane').is_file())

    def test_entry_candidate_is_self_contained_and_fixes_destination(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            destination = base / "本体 ' $"
            bundle = base / 'entry'
            builder.build_entry_candidate(bundle, destination)
            self.assertEqual({p.name for p in bundle.iterdir()},
                             {'dpane-entry', *builder.ENTRY_SUPPORT})
            tree = ast.parse((bundle / 'dpane-entry').read_text())
            setting = next(node for node in tree.body if isinstance(node, ast.Assign)
                           and any(isinstance(t, ast.Name) and t.id == 'DESTINATION'
                                   for t in node.targets))
            self.assertEqual(ast.literal_eval(setting.value), str(destination))
            for name in builder.ENTRY_SUPPORT:
                tree = ast.parse((bundle / name).read_text())
                local_imports = {n.module.split('.')[0] for n in ast.walk(tree)
                                 if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module}
                local_imports.update(alias.name.split('.')[0] for n in ast.walk(tree)
                                     if isinstance(n, ast.Import) for alias in n.names)
                local_modules = {p.stem for p in ROOT.glob('*.py')}
                self.assertFalse((local_imports & local_modules)
                                 - {Path(p).stem for p in builder.ENTRY_SUPPORT})
            self.assertEqual((bundle / 'dpane-entry').stat().st_mode & 0o777, 0o700)
            self.assertTrue(all((bundle / name).stat().st_mode & 0o777 == 0o600
                                for name in builder.ENTRY_SUPPORT))

    def test_joint_entry_candidate_binds_paths_and_has_no_test_package_dependency(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            bundle = base / 'entry'
            install = base / "lib ' space"
            bin_dir = base / 'bin'
            builder.build_entry_candidate(bundle, install, joint=True, forwarder_dir=bin_dir)
            tree = ast.parse((bundle / 'dpane-entry').read_text())
            values = {target.id: ast.literal_eval(node.value)
                      for node in tree.body if isinstance(node, ast.Assign)
                      for target in node.targets if isinstance(target, ast.Name)
                      and target.id in ('PARENT', 'FORWARDER_DIR')}
            self.assertEqual(values, {'PARENT': str(install), 'FORWARDER_DIR': str(bin_dir)})
            for path in bundle.iterdir():
                tree = ast.parse(path.read_text())
                imports = {node.module.split('.')[0] for node in ast.walk(tree)
                           if isinstance(node, ast.ImportFrom) and node.module}
                imports.update(alias.name.split('.')[0] for node in ast.walk(tree)
                               if isinstance(node, ast.Import) for alias in node.names)
                self.assertNotIn('tests', imports)
            unconfigured = base / 'unconfigured'
            builder.build_entry_candidate(unconfigured, None, joint=True)
            result = subprocess.run([str(unconfigured / 'dpane-entry')], capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 3)
            self.assertIn('未設定', result.stderr)

    def test_unconfigured_entry_cannot_start(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / 'entry'
            builder.build_entry_candidate(bundle, None)
            result = subprocess.run([str(bundle / 'dpane-entry')], capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 3)
            self.assertIn('未設定', result.stderr)

    def test_entry_candidate_refuses_existing_output_invalid_paths_and_source_links(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            output = base / 'entry'
            output.mkdir()
            (output / 'keep').write_text('keep')
            with self.assertRaises(FileExistsError):
                builder.build_entry_candidate(output, base / 'install')
            self.assertEqual((output / 'keep').read_text(), 'keep')
            for invalid in ('relative', '/tmp/../bad', '/tmp/\0bad'):
                with self.assertRaises(ValueError):
                    builder.build_entry_candidate(base / 'new', invalid)
            source = base / 'source'
            (source / 'packaging/release').mkdir(parents=True)
            shutil.copyfile(ROOT / 'packaging/release/fixed_entry.py',
                            source / 'packaging/release/fixed_entry.py')
            for name in builder.ENTRY_SUPPORT:
                shutil.copyfile(ROOT / name, source / name)
            (source / builder.ENTRY_SUPPORT[0]).unlink()
            (source / builder.ENTRY_SUPPORT[0]).symlink_to(ROOT / builder.ENTRY_SUPPORT[0])
            with self.assertRaises(OSError):
                builder.build_entry_candidate(base / 'new', base / 'install', source_root=source)
            self.assertFalse((base / 'new').exists())

    def test_entry_forwards_arguments_while_verifier_context_is_active(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            bundle = base / 'entry'
            runtime = base / 'runtime'
            runtime.mkdir()
            builder.build_entry_candidate(bundle, base / 'install')
            # Replace only the verifier in this isolated test so no account
            # installation or user state is accessed.
            (bundle / 'installation_launch.py').write_text(
                'from contextlib import contextmanager\n'
                'from pathlib import Path\n'
                'class LaunchError(Exception): pass\n'
                '@contextmanager\n'
                'def verified_runtime(destination):\n'
                f'    assert str(destination) == {str(base / "install")!r}\n'
                f'    marker = Path({str(base / "locked")!r})\n'
                '    marker.touch()\n'
                '    try:\n'
                f'        yield Path({str(runtime)!r})\n'
                '    finally:\n'
                '        marker.unlink()\n')
            (runtime / 'helper.py').write_text('VALUE = 1\n')
            (runtime / 'dpane-main').write_text(
                'import sys\nimport helper\nfrom pathlib import Path\n'
                f'assert Path({str(base / "locked")!r}).exists()\n'
                'print(repr(sys.argv[1:]))\n')
            hostile = base / 'hostile'
            hostile.mkdir()
            (hostile / 'installation_launch.py').write_text('raise RuntimeError("wrong import")\n')
            result = subprocess.run([str(bundle / 'dpane-entry'), '空 白', "quote'"],
                                    cwd=hostile, env=dict(os.environ, PYTHONPATH=str(hostile)),
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), repr(['空 白', "quote'"]))
            self.assertFalse((base / 'locked').exists())
            self.assertFalse((runtime / '__pycache__').exists())
            self.assertFalse((bundle / '__pycache__').exists())

    def test_inventory_includes_local_python_imports(self):
        local_modules = {path.stem for path in ROOT.glob('*.py')}
        included = {Path(name).stem for name in builder.RUNTIME_FILES if name.endswith('.py')}
        for name in builder.RUNTIME_FILES:
            if not name.endswith('.py') and name != 'dpane':
                continue
            source = (ROOT / 'packaging/release/application_profile.py'
                      if name == 'application_profile.py' else ROOT / name)
            tree = ast.parse(source.read_text(encoding='utf-8'), filename=name)
            imports = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name.split('.')[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imports.add(node.module.split('.')[0])
            self.assertFalse((imports & local_modules) - included,
                             f'{name} imports local modules missing from the inventory')

    def test_candidate_uses_release_profile_and_runs_without_development_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            payload = base / '配布 候補'
            builder.build_payload(payload)
            actual = {str(path.relative_to(payload)) for path in payload.rglob('*') if path.is_file()}
            self.assertEqual(actual, set(builder.RUNTIME_FILES))
            env = dict(os.environ, PYTHONPATH='', PYTHONDONTWRITEBYTECODE='1', HOME=temp,
                       XDG_CONFIG_HOME=str(base / 'config'), XDG_STATE_HOME=str(base / 'state'))
            code = ('import app, application_profile; '
                    'assert application_profile.PROFILE.config_name == "dpane"; '
                    'assert app.UI_FILE.is_file() and app.MINIMAL_UI_FILE.is_file(); '
                    'assert all(p.is_file() for p in app.ICON_FILES)')
            result = subprocess.run(['/usr/bin/python3', '-c', code], cwd=payload, env=env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([str(payload / 'dpane'), '--invalid-option'], cwd=base, env=env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse((base / 'config').exists())
            self.assertFalse((base / 'state').exists())

    def test_existing_destination_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'existing'
            target.mkdir()
            marker = target / 'keep'
            marker.write_text('keep')
            with self.assertRaises(FileExistsError):
                builder.build_payload(target)
            self.assertEqual(marker.read_text(), 'keep')
            self.assertEqual(list(target.iterdir()), [marker])

    def test_bound_config_directory_is_not_changed_by_runtime_xdg(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            payload = base / 'payload'
            configured = base / "設定 ' fixed" / 'dpane'
            builder.build_payload(payload, config_directory=configured)
            command = ['/usr/bin/python3', '-c', 'import app; print(app.settings_path())']
            for name in ('first', 'second'):
                env = dict(os.environ, HOME=str(base / name), XDG_CONFIG_HOME=str(base / name / 'config'),
                           PYTHONPATH='', PYTHONDONTWRITEBYTECODE='1')
                result = subprocess.run(command, cwd=payload, env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(configured / 'settings.json'))
            self.assertFalse(configured.exists())

    def test_config_directory_binding_refuses_relative_or_parent_paths_before_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'payload'
            for invalid in ('relative', '/tmp/../unsafe', '/tmp/\0unsafe'):
                with self.subTest(value=invalid), self.assertRaises(ValueError):
                    builder.build_payload(target, config_directory=invalid)
                self.assertFalse(target.exists())

    def test_test_entry_forwards_arguments_and_refuses_existing_main(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            payload = base / 'payload'
            builder.build_payload(payload)
            entry = base / "入口 ' name"
            entry.write_text('#!/usr/bin/python3\nimport sys\nprint(repr(sys.argv[1:]))\n')
            entry.chmod(0o700)
            builder.bind_test_entry(payload, entry)
            result = subprocess.run([str(payload / 'dpane'), 'one', '空 白'], capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), repr(['one', '空 白']))
            original = (payload / 'dpane-main').read_bytes()
            with self.assertRaises(FileExistsError):
                builder.bind_test_entry(payload, entry)
            self.assertEqual((payload / 'dpane-main').read_bytes(), original)

    def test_source_link_is_rejected_before_output_creation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'source'
            shutil.copytree(ROOT / 'ui', root / 'ui')
            for name in builder.RUNTIME_FILES:
                source = ('packaging/release/application_profile.py'
                          if name == 'application_profile.py' else name)
                target = root / source
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / source, target)
            (root / 'ui/app.js').unlink()
            (root / 'ui/app.js').symlink_to(ROOT / 'ui/app.js')
            output = Path(temp) / 'output'
            with self.assertRaises(OSError):
                builder.build_payload(output, source_root=root)
            self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
