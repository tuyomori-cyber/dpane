#!/usr/bin/python3
"""Isolated relocation probe; this is not an installer."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
FILES = ("dpane", "app.py", "application_profile.py", "bookmarks.py", "error_log.py", "external_batch_validation.py",
         "external_cli.py", "external_requests.py", "external_targets.py", "file_icons.py",
         "file_operations.py", "keybindings.py", "path_completion.py", "validation_slots.py",
         "validation_worker.py", "desktop_launch.py")


def copy_runtime(source: Path, destination: Path) -> None:
    destination.mkdir()
    for name in FILES:
        shutil.copy2((source / "src" / name) if source == ROOT else (source / name), destination / name)
    for name in ("ui", "icon"):
        shutil.copytree(source / name, destination / name, ignore=shutil.ignore_patterns("__pycache__"))


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="dpane-install-probe-") as tmp:
        base = Path(tmp)
        source = base / "開発 tree"
        source.mkdir()
        for name in FILES:
            shutil.copy2(ROOT / "src" / name, source / name)
        for name in ("ui", "icon"):
            shutil.copytree(ROOT / name, source / name)
        installed = base / "設置 tree"
        copy_runtime(source, installed)
        source.rename(base / "移動済 tree")
        env = os.environ.copy()
        env.update({"HOME": str(base), "XDG_DATA_HOME": str(base / "data"),
                    "XDG_CONFIG_HOME": str(base / "config"), "XDG_STATE_HOME": str(base / "state"),
                    "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1"})
        result = subprocess.run([str(installed / "dpane"), "--invalid-option"], cwd=base,
                                env=env, text=True, capture_output=True, timeout=15)
        if result.returncode != 2 or "--invalid-option" not in result.stderr:
            raise RuntimeError(f"unexpected CLI result: {result.returncode}: {result.stderr}")
        check = "import app; assert app.UI_FILE.is_file(); assert app.MINIMAL_UI_FILE.is_file(); assert all(p.is_file() for p in app.ICON_FILES)"
        result = subprocess.run(["/usr/bin/python3", "-c", check], cwd=installed, env=env,
                                text=True, capture_output=True, timeout=15)
        if result.returncode:
            raise RuntimeError(f"runtime resource check failed: {result.stderr}")
        for name in ("data", "config", "state"):
            if (base / name).exists():
                raise RuntimeError(f"unexpected XDG write: {name}")
        print("PASS: copied runtime, relocated source, CLI rejection, imports and resources; no XDG writes")


if __name__ == "__main__":
    main()
