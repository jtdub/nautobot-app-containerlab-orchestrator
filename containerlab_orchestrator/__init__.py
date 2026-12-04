"""App declaration for containerlab_orchestrator."""

# Metadata is inherited from Nautobot. If not including Nautobot in the environment, this should be added
from importlib import metadata

from nautobot.apps import NautobotAppConfig

from containerlab_orchestrator.ai_integration import register_ai_integration

__version__ = metadata.version("nautobot-containerlab-orchestrator")


class ContainerlabOrchestratorConfig(NautobotAppConfig):
    """App configuration for the containerlab_orchestrator app."""

    name = "containerlab_orchestrator"
    verbose_name = "Containerlab Orchestrator"
    version = __version__
    author = "Network to Code, LLC"
    description = "Containerlab Orchestrator."
    base_url = "containerlab-orchestrator"
    min_version = "3.2.8"
    required_settings = []
    default_settings = {
        "default_node_mapping": {"kind": "linux", "image": "alpine:latest"},
        "enable_ai_integration": False,
        "extra_show_commands": {},
        "max_check_nodes": 20,
        "max_lab_devices": 100,
        "mgmt_subnet_pool": "172.20.0.0/16",
        "request_timeout": 300,
        "stub_node_image": "alpine:latest",
    }
    docs_view_name = "plugins:containerlab_orchestrator:docs"
    searchable_models = ["containerlabhost", "lab"]

    def ready(self):
        """Load the app, then give the lab tools to nautobot-ai-models if the setting turns them on."""
        super().ready()
        register_ai_integration(self)


config = ContainerlabOrchestratorConfig  # pylint:disable=invalid-name
