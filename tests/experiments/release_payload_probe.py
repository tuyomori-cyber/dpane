"""Build the release runtime candidate for isolated tests only."""
import importlib.util

from tests.experiments.install_tree_probe import ROOT

spec = importlib.util.spec_from_file_location('dpane_release_builder', ROOT / 'packaging/release/build_payload.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

build_payload = builder.build_payload
bind_test_entry = builder.bind_test_entry
