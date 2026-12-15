import ast
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('release_payload_builder',
                                              ROOT / 'packaging/release/build_payload.py')
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


class ReleasePayloadTests(unittest.TestCase):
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
