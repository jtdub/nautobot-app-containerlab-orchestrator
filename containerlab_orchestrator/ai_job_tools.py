"""Write an AI Tool record of kind job for each lab Job, so that a nautobot-ai-models agent can start it.

Only register_ai_integration connects write_job_tools, and only when enable_ai_integration is True.
"""

import logging

from django.apps import apps as global_apps
from django.utils import timezone
from nautobot.apps.config import get_app_settings_or_config
from nautobot_ai_models.app_settings import NEW_TOOLS_ENABLED
from nautobot_ai_models.choices import AIToolKindChoices

from containerlab_orchestrator.ai_integration import AI_MODELS_APP
from containerlab_orchestrator.jobs import REPLACE_HELP
from containerlab_orchestrator.sync import LAB_JOBS_MODULE

logger = logging.getLogger(__name__)

JOB_TOOLS = {
    "BuildLabTopology": ("clab_build_lab_topology", False),
    "InspectLab": ("clab_inspect_lab", False),
    "DeployLab": ("clab_deploy_lab", True),
    "RedeployLab": ("clab_redeploy_lab", True),
    "DestroyLab": ("clab_destroy_lab", True),
}
"""The tool name and the writable value of each lab Job class. A writable Job changes a containerlab host."""

ARGUMENT_SHAPE = 'Send arguments as {"lab": "<lab ID from clab_list_labs>"}.'
"""The text that tells the model how to send the lab to a Job tool."""

JOB_NOTES = {"DeployLab": REPLACE_HELP}
"""More text for the record description of a Job class."""

MISSING_JOB_WARNING = "No Job %s in the database. No AI Tool record %s is written."
"""The warning for a lab Job that has no Job row yet."""

OTHER_RECORD_WARNING = "AI Tool %s is not a Job tool of its lab Job. The record stays unchanged."
"""The warning for a record with the tool name and another kind or another Job."""


def write_job_tools(sender, *, apps=global_apps, **kwargs):  # pylint: disable=unused-argument
    """Create the missing AI Tool record of each lab Job, and leave each record that exists unchanged.

    A writable record starts disabled. A read-only record starts with the new_tools_enabled setting of nautobot-ai-models.
    Do nothing when the migration state has no AITool model, as after a rollback of nautobot-ai-models.
    """
    Job = apps.get_model("extras", "Job")  # pylint: disable=invalid-name
    try:
        AITool = apps.get_model(AI_MODELS_APP, "AITool")  # pylint: disable=invalid-name
    except LookupError:
        return
    new_tools_enabled = get_app_settings_or_config(AI_MODELS_APP, NEW_TOOLS_ENABLED)
    for job_class_name, (tool_name, writable) in JOB_TOOLS.items():
        job = Job.objects.filter(module_name=LAB_JOBS_MODULE, job_class_name=job_class_name).first()
        if job is None:
            logger.warning(MISSING_JOB_WARNING, job_class_name, tool_name)
            continue
        existing = AITool.objects.filter(name=tool_name).first()
        if existing is not None:
            if existing.kind != AIToolKindChoices.JOB or existing.job_id != job.pk:
                logger.warning(OTHER_RECORD_WARNING, tool_name)
            continue
        AITool.objects.create(
            name=tool_name,
            kind=AIToolKindChoices.JOB,
            job=job,
            description=" ".join(filter(None, (job.description, ARGUMENT_SHAPE, JOB_NOTES.get(job_class_name)))),
            argument_schema={},
            module=LAB_JOBS_MODULE,
            writable=writable,
            advertised_read_only=not writable,
            enabled=False if writable else new_tools_enabled,
            definition_fingerprint="",
            last_seen_at=timezone.now(),
        )
