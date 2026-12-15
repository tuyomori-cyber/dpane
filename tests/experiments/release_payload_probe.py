"""Build a release-profile runtime candidate for isolated tests only."""
from pathlib import Path
import shutil

from tests.experiments.install_tree_probe import FILES, ROOT


def build_payload(destination: Path) -> None:
    """Copy the known runtime files and substitute the release profile."""
    destination.mkdir()
    for name in FILES:
        source = (ROOT / "packaging/release/application_profile.py"
                  if name == "application_profile.py" else ROOT / name)
        shutil.copy2(source, destination / name)
    for name in ("ui", "icon"):
        shutil.copytree(ROOT / name, destination / name,
                        ignore=shutil.ignore_patterns("__pycache__"))
