"""Give the lab tools and the lab Job records to nautobot-ai-models when enable_ai_integration is True.

This module does not import nautobot_ai_models, so the app starts without it.
"""

import logging
from importlib import import_module

from django.apps import apps
from nautobot.apps import nautobot_database_ready
from nautobot.apps.config import get_app_settings_or_config

from containerlab_orchestrator.constants import APP_NAME

logger = logging.getLogger(__name__)

AI_MODELS_APP = "nautobot_ai_models"
"""The app name of nautobot-ai-models, which is an optional dependency."""

ENABLE_AI_INTEGRATION = "enable_ai_integration"
"""The app setting that turns on the AI integration. Only the value True turns it on."""

AI_TOOLS_MODULE = "containerlab_orchestrator.ai_tools"
"""The module that registers the read-only lab tools when it is imported."""

AI_PLANNER_MODULE = "containerlab_orchestrator.ai_planner"
"""The module that registers the Plan Lab From Request Job when it is imported."""

AI_CHECKER_MODULE = "containerlab_orchestrator.ai_checker"
"""The module that registers the Check Lab Against Intent Job when it is imported."""

AI_JOB_TOOLS_MODULE = "containerlab_orchestrator.ai_job_tools"
"""The module that writes the AI Tool records of the lab Jobs."""

NOT_INSTALLED_WARNING = (
    "The enable_ai_integration setting is True, but nautobot_ai_models is not installed. "
    "The app registers no AI tools."
)
"""The warning for the setting True when nautobot-ai-models is not installed."""


def register_ai_integration(app_config):
    """Register the lab tools and the agent Jobs if enable_ai_integration is True and nautobot-ai-models is installed.

    Then connect the handler that writes the lab Job records at each migrate. With any other value of the setting,
    do nothing. With the setting True and no nautobot-ai-models, log a warning.
    """
    if get_app_settings_or_config(APP_NAME, ENABLE_AI_INTEGRATION) is not True:
        return
    if not apps.is_installed(AI_MODELS_APP):
        logger.warning(NOT_INSTALLED_WARNING)
        return
    import_module(AI_TOOLS_MODULE)
    import_module(AI_PLANNER_MODULE)
    import_module(AI_CHECKER_MODULE)
    nautobot_database_ready.connect(import_module(AI_JOB_TOOLS_MODULE).write_job_tools, sender=app_config)
