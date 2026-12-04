"""Constants for the containerlab_orchestrator app."""

from nautobot.apps.choices import SecretsGroupSecretTypeChoices

APP_NAME = "containerlab_orchestrator"
"""The name of this app in PLUGINS_CONFIG."""

TEXT_LIMIT = 20000
"""The most characters of topology, inspect, or command text that an AI tool returns."""

AI_TOOL_READ_TIMEOUT = 30
"""Seconds that the login and the request of a host tool wait for a response."""

HOST_TIMEOUT_MESSAGE = f"Host {{host}} did not answer in {AI_TOOL_READ_TIMEOUT} seconds."
"""The answer for a host that sends no response in time."""

REQUIRED_HTTP_SECRET_TYPES = (
    SecretsGroupSecretTypeChoices.TYPE_USERNAME,
    SecretsGroupSecretTypeChoices.TYPE_PASSWORD,
)
"""Secret types that a host Secrets Group must hold with the HTTP(S) access type."""
