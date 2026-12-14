import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ProfileTests(unittest.TestCase):
    def test_development_identity_and_paths(self):
        from application_profile import PROFILE
        import app
        import external_cli
        self.assertEqual(external_cli.BUS_NAME, PROFILE.application_id)
        self.assertEqual(app.settings_path().parent.name, "dpane-dev")
        self.assertEqual(app.error_log_path().parent.name, "dpane-dev")
        self.assertFalse(PROFILE.desktop_integration_allowed)

    def test_release_template_is_distinct(self):
        from application_profile import PROFILE
        import runpy
        release = runpy.run_path(str(ROOT / "packaging/release/application_profile.py"))["PROFILE"]
        self.assertNotEqual(PROFILE.application_id, release.application_id)
        self.assertNotEqual(PROFILE.config_name, release.config_name)
        self.assertNotEqual(PROFILE.state_name, release.state_name)
        self.assertNotEqual(PROFILE.cache_name, release.cache_name)
        self.assertNotEqual(PROFILE.validation_slots_name, release.validation_slots_name)
        self.assertEqual(release.config_name, "dpane")

    def test_environment_cannot_select_formal_identity(self):
        env = dict(os.environ, DPANE_PROFILE="release")
        result = subprocess.run(
            ["/usr/bin/python3", "-c", "from application_profile import PROFILE; print(PROFILE.application_id)"],
            cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "local.dirgroup.webui.Development")

    def test_slots_do_not_collide_with_legacy_directory(self):
        import validation_slots
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("XDG_RUNTIME_DIR")
            os.environ["XDG_RUNTIME_DIR"] = tmp
            try:
                fd = validation_slots.acquire_slot()
                os.close(fd)
                self.assertTrue((Path(tmp) / "dpane-dev-validation-slots").is_dir())
                self.assertFalse((Path(tmp) / "dpane-validation-slots").exists())
            finally:
                if old is None:
                    del os.environ["XDG_RUNTIME_DIR"]
                else:
                    os.environ["XDG_RUNTIME_DIR"] = old


if __name__ == "__main__":
    unittest.main()
