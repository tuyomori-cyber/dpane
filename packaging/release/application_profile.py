"""Application identity template for a future release artifact.

A release artifact must copy this file as application_profile.py. Runtime
environment variables do not select an identity.
"""
from dataclasses import dataclass
import os

# A future installer binds this before computing the payload inventory.
# The release builder may bind this before calculating its inventory.  When it
# is unbound, the verified formal entry supplies the committed value.
CONFIG_DIR = None
if CONFIG_DIR is None:
    CONFIG_DIR = os.environ.get("DPANE_FORMAL_CONFIG_DIRECTORY")


@dataclass(frozen=True)
class ApplicationProfile:
    application_id: str
    config_name: str
    state_name: str
    cache_name: str
    validation_slots_name: str
    desktop_integration_allowed: bool
    config_directory: str | None = None


PROFILE = ApplicationProfile(
    application_id="local.dirgroup.webui",
    config_name="dpane",
    state_name="dpane",
    cache_name="dpane",
    validation_slots_name="dpane-validation-slots",
    desktop_integration_allowed=True,
    config_directory=CONFIG_DIR,
)
