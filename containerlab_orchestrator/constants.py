"""Constants for the containerlab_orchestrator app."""

from nautobot.apps.choices import SecretsGroupSecretTypeChoices

APP_NAME = "containerlab_orchestrator"
"""The name of this app in PLUGINS_CONFIG."""

TEXT_LIMIT = 20000
"""The most characters of topology, inspect, or command text that an AI tool returns."""

REQUIRED_HTTP_SECRET_TYPES = (
    SecretsGroupSecretTypeChoices.TYPE_USERNAME,
    SecretsGroupSecretTypeChoices.TYPE_PASSWORD,
)
"""Secret types that a host Secrets Group must hold with the HTTP(S) access type."""
