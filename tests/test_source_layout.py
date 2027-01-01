"""Verify development and release paths after organizing the source tree."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('source_layout_builder', ROOT / 'packaging/release/build_payload.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class SourceLayoutTests(unittest.TestCase):
    def test_development_entry_and_resources(self):
        import app
        import desktop_launch
        import external_cli
        self.assertEqual(app.UI_FILE, ROOT / 'ui/index.html')
        self.assertEqual(desktop_launch.DPANE, ROOT / 'dpane')
        self.assertEqual(external_cli.DPANE, ROOT / 'dpane')
        result = subprocess.run([sys.executable, str(ROOT / 'dpane'), '--invalid-option'],
                                capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=''))
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_release_directory_named_src_uses_its_own_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = base / 'src'
            builder.build_payload(runtime)
            (base / 'ui').mkdir()
            code = ("import sys; from pathlib import Path; "
                    "sys.path.insert(0, sys.argv[1]); import app, desktop_launch, external_cli; "
                    "assert app.UI_FILE == Path(sys.argv[1]) / 'ui/index.html'; "
                    "assert desktop_launch.DPANE == Path(sys.argv[1]) / 'dpane'; "
                    "assert external_cli.DPANE == Path(sys.argv[1]) / 'dpane'")
            result = subprocess.run([sys.executable, '-c', code, str(runtime)],
                                    capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=''))
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
