"""Application identity for this development tree.

A future release build must provide its own profile module; runtime environment
variables do not select an identity.
"""
from dataclasses import dataclass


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
    application_id="local.dirgroup.webui.Development",
    config_name="dpane-dev",
    state_name="dpane-dev",
    cache_name="dpane-dev",
    validation_slots_name="dpane-dev-validation-slots",
    desktop_integration_allowed=False,
)
