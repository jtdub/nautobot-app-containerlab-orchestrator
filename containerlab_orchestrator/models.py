"""Models for the containerlab_orchestrator app."""

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, ObjectDoesNotExist, ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models.functions import Lower
from jinja2 import TemplateError, TemplateSyntaxError
from nautobot.apps.choices import SecretsGroupAccessTypeChoices
from nautobot.apps.constants import CHARFIELD_MAX_LENGTH
from nautobot.apps.models import (
    BaseModel,
    ChangeLoggedModel,
    CollateAsChar,
    LaxURLField,
    NaturalOrderingField,
    PrimaryModel,
    StatusField,
    extras_features,
    naturalize_interface,
)
from nautobot.apps.utils import validate_jinja2
from nautobot.extras.models import DynamicGroup, SecretsGroup, SecretsGroupAssociation, Status

from containerlab_orchestrator.choices import LabStatusChoices, NodeMappingConfigSourceChoices
from containerlab_orchestrator.config_sources import validate_config_source
from containerlab_orchestrator.constants import REQUIRED_HTTP_SECRET_TYPES
from containerlab_orchestrator.selection import NOT_DEVICE_GROUP_MESSAGE, validate_device_filter
from containerlab_orchestrator.validators import (
    subnet_node_room,
    validate_clab_api_url,
    validate_clab_kind,
    validate_clab_lab_name,
    validate_clab_memory,
    validate_container_interface_name,
    validate_image_reference,
    validate_ipv4_network,
    validate_json_object,
    validate_string_map,
    validate_trimmed_name,
)

LAB_JOB_FIELDS = frozenset({"status", "topology_yaml", "built_at", "last_inspect", "last_check"})
"""The lab fields that only the jobs write."""


def _saved_value(instance, field_name):
    """Return the value of the field in the saved row of the instance, or None for a new row."""
    return type(instance).objects.filter(pk=instance.pk).values_list(field_name, flat=True).first()


def _changed_config_source_messages(instance):
    """Return the errors of a config source that is not available and that differs from the saved value."""
    try:
        validate_config_source(instance.config_source)
    except ValidationError as error:
        if instance.config_source != _saved_value(instance, "config_source"):
            return error.messages
    return []


@extras_features("custom_links", "custom_validators", "export_templates", "graphql", "webhooks")
class ContainerlabHost(PrimaryModel):  # pylint: disable=too-many-ancestors
    """A containerlab host that runs clab-api-server."""

    name = models.CharField(max_length=CHARFIELD_MAX_LENGTH, unique=True)
    remote_url = LaxURLField(
        max_length=500,
        validators=[validate_clab_api_url],
        verbose_name="URL",
        help_text="The clab-api-server URL, for example https://clab01:8080.",
    )
    verify_ssl = models.BooleanField(default=True, verbose_name="Verify SSL")
    secrets_group = models.ForeignKey(
        to="extras.SecretsGroup",
        on_delete=models.PROTECT,
        related_name="containerlab_hosts",
        help_text="The Secrets Group with the HTTP(S) username and password for clab-api-server.",
    )
    description = models.CharField(max_length=CHARFIELD_MAX_LENGTH, blank=True)

    class Meta:
        """Meta attributes for ContainerlabHost."""

        ordering = ["name"]
        verbose_name = "Containerlab host"

    def __str__(self):
        """Return the host name."""
        return self.name

    def clean(self):
        """Reject a Secrets Group that has no HTTP(S) username secret or no HTTP(S) password secret."""
        super().clean()
        if self.secrets_group_id is None:
            return
        present_types = set(
            SecretsGroupAssociation.objects.filter(
                secrets_group_id=self.secrets_group_id,
                access_type=SecretsGroupAccessTypeChoices.TYPE_HTTP,
                secret_type__in=REQUIRED_HTTP_SECRET_TYPES,
            ).values_list("secret_type", flat=True)
        )
        missing_types = [secret_type for secret_type in REQUIRED_HTTP_SECRET_TYPES if secret_type not in present_types]
        if missing_types and SecretsGroup.objects.filter(pk=self.secrets_group_id).exists():
            missing_secrets = " and an ".join(f"HTTP(S) {secret_type} secret" for secret_type in missing_types)
            raise ValidationError({"secrets_group": f"The Secrets Group must have an {missing_secrets}."})


@extras_features("custom_links", "custom_validators", "export_templates", "graphql", "webhooks")
class NodeMapping(PrimaryModel):  # pylint: disable=too-many-ancestors
    """The containerlab kind, image, and node settings for one Device Type or one Platform."""

    device_type = models.OneToOneField(
        to="dcim.DeviceType",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="node_mapping",
    )
    platform = models.OneToOneField(
        to="dcim.Platform",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="node_mapping",
    )
    kind = models.CharField(
        max_length=CHARFIELD_MAX_LENGTH,
        validators=[validate_clab_kind],
        help_text="The containerlab kind, for example ceos or nokia_srlinux.",
    )
    image = models.CharField(
        max_length=CHARFIELD_MAX_LENGTH,
        validators=[validate_image_reference],
        help_text="The container image, for example ceos:4.32.0F.",
    )
    node_type = models.CharField(
        max_length=CHARFIELD_MAX_LENGTH,
        blank=True,
        verbose_name="Type",
        help_text="The containerlab node type, if the kind needs one.",
    )
    env = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Environment variables",
        help_text=(
            "Environment variables for the node. These values are not secret. "
            "The REST API, GraphQL, the change log, and webhooks show them."
        ),
    )
    cpu = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
        verbose_name="CPU",
    )
    memory = models.CharField(
        max_length=32,
        blank=True,
        validators=[validate_clab_memory],
        help_text="For example 512mb or 1Gb.",
    )
    overrides = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Containerlab node keys to deep-merge into the node. "
            "WARNING: Some keys, for example binds and exec, run on the containerlab host. "
            "Add only keys that you trust."
        ),
    )
    config_source = models.CharField(
        max_length=50,
        choices=NodeMappingConfigSourceChoices,
        blank=True,
        default="",
        verbose_name="Config source",
        help_text="Leave empty to use the lab default.",
    )
    config_template = models.TextField(
        blank=True,
        verbose_name="Config template",
        help_text=(
            "A Jinja2 template for the startup config. WARNING: The template can read Nautobot data. "
            "Each user who can view the lab can see the result."
        ),
    )
    rename_interfaces = models.BooleanField(
        default=True,
        verbose_name="Rename interfaces",
        help_text=(
            "Change the physical interface names in a Golden Config text to the container names. "
            "Clear this for a kind, such as ceos, that uses the physical names in its config."
        ),
    )

    natural_key_field_names = ["device_type", "platform"]

    class Meta:
        """Meta attributes for NodeMapping."""

        ordering = ["device_type", "platform"]
        verbose_name = "Node mapping"
        constraints = [
            models.CheckConstraint(
                name="containerlab_orchestrator_nodemapping_not_both",
                condition=models.Q(device_type__isnull=True) | models.Q(platform__isnull=True),
                violation_error_message="Set a Device Type or a Platform, but not both.",
            )
        ]

    def __str__(self):
        """Return the Device Type or the Platform of the mapping."""
        if self.device_type is not None:
            return f"Device Type: {self.device_type.display}"
        if self.platform is not None:
            return f"Platform: {self.platform.name}"
        return "Node mapping"

    def clean(self):
        """Reject a mapping with no target, a bad env or overrides object, and a missing or bad config template.

        The database constraint rejects only both targets, because a MySQL cascade delete first sets a target to NULL.
        The JSON checks are here and not on the fields, because Django skips field validators for an empty value.
        A Golden Config source that is not available fails only when it is new or changed.
        """
        super().clean()
        errors = {}
        if self.device_type_id is None and self.platform_id is None:
            errors[NON_FIELD_ERRORS] = ["Set a Device Type or a Platform."]
        for field_name, validator in (("env", validate_string_map), ("overrides", validate_json_object)):
            try:
                validator(getattr(self, field_name))
            except ValidationError as error:
                errors[field_name] = error.messages
        source_messages = _changed_config_source_messages(self)
        if source_messages:
            errors["config_source"] = source_messages
        if self.config_source == NodeMappingConfigSourceChoices.JINJA2 and not self.config_template:
            errors["config_template"] = ["Enter a template when the config source is Jinja2."]
        if self.config_template:
            try:
                validate_jinja2(self.config_template)
            except TemplateSyntaxError as error:
                errors["config_template"] = [f"Template syntax error on line {error.lineno}: {error.message}"]
            except TemplateError as error:
                errors["config_template"] = [f"Template error: {error}"]
        if errors:
            raise ValidationError(errors)


@extras_features("graphql")
class InterfaceMapping(BaseModel, ChangeLoggedModel):
    """One physical interface name of a node mapping and the container interface name that takes its place."""

    node_mapping = models.ForeignKey(
        to="containerlab_orchestrator.NodeMapping",
        on_delete=models.CASCADE,
        related_name="interface_mappings",
    )
    physical_name = models.CharField(
        max_length=CHARFIELD_MAX_LENGTH,
        validators=[validate_trimmed_name],
        verbose_name="Physical name",
        help_text="The interface name on the device, for example GigabitEthernet0/0/1.",
    )
    _physical_name = NaturalOrderingField(
        target_field="physical_name",
        naturalize_function=naturalize_interface,
        max_length=CHARFIELD_MAX_LENGTH,
        blank=True,
        db_index=True,
    )
    container_name = models.CharField(
        max_length=CHARFIELD_MAX_LENGTH,
        validators=[validate_container_interface_name],
        verbose_name="Container name",
        help_text="The interface name in the containerlab node, for example eth1 or Ethernet1.",
    )

    class Meta:
        """Meta attributes for InterfaceMapping."""

        ordering = ("node_mapping", CollateAsChar("_physical_name"))
        verbose_name = "Interface mapping"
        constraints = [
            models.UniqueConstraint(
                fields=["node_mapping", "physical_name"],
                name="containerlab_orchestrator_interfacemapping_physical_unique",
            ),
            models.UniqueConstraint(
                fields=["node_mapping", "container_name"],
                name="containerlab_orchestrator_interfacemapping_container_unique",
            ),
        ]

    def __str__(self):
        """Return the physical name and the container name."""
        return f"{self.physical_name} → {self.container_name}"

    def get_absolute_url(self, api=False):
        """Return the REST API URL of the row, or the node mapping page, because a row has no page of its own."""
        if api:
            return super().get_absolute_url(api=True)
        return self.node_mapping.get_absolute_url()

    def to_objectchange(self, action, **kwargs):
        """Return a new ObjectChange that relates the row change to its node mapping, if the mapping still exists."""
        if "related_object" in kwargs:
            return super().to_objectchange(action, **kwargs)
        try:
            node_mapping = self.node_mapping
        except ObjectDoesNotExist:
            node_mapping = None
        return super().to_objectchange(action, related_object=node_mapping, **kwargs)


@extras_features("custom_links", "custom_validators", "export_templates", "graphql", "statuses", "webhooks")
class Lab(PrimaryModel):  # pylint: disable=too-many-ancestors
    """A saved selection of devices on one containerlab host, with a management subnet and a status.

    Code that makes a lab calls `set_create_defaults()` or sets a status before `validated_save()`.
    """

    name = models.CharField(
        max_length=CHARFIELD_MAX_LENGTH,
        validators=[validate_clab_lab_name],
        help_text="The containerlab lab name, for example dc1-fabric.",
    )
    host = models.ForeignKey(
        to="containerlab_orchestrator.ContainerlabHost",
        on_delete=models.PROTECT,
        related_name="labs",
    )
    owner = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="labs",
    )
    status = StatusField(editable=False)
    device_filter = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Device filter",
        help_text='Device filter parameters, for example {"role": ["leaf"]}.',
    )
    dynamic_group = models.ForeignKey(
        to="extras.DynamicGroup",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="labs",
        verbose_name="Dynamic Group",
    )
    devices = models.ManyToManyField(to="dcim.Device", blank=True, related_name="labs")
    config_source = models.CharField(
        max_length=50,
        choices=NodeMappingConfigSourceChoices,
        default=NodeMappingConfigSourceChoices.NONE,
        verbose_name="Default config source",
        help_text="The startup config source of a node whose mapping has no config source.",
    )
    mgmt_subnet = models.CharField(
        max_length=CHARFIELD_MAX_LENGTH,
        validators=[validate_ipv4_network],
        verbose_name="Management subnet",
        help_text=(
            "The IPv4 management network, for example 172.20.21.0/24. The gateway is .1 and the nodes start at .2."
        ),
    )
    topology_yaml = models.TextField(blank=True, editable=False, verbose_name="Topology YAML")
    built_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name="Built at")
    last_inspect = models.JSONField(default=dict, blank=True, editable=False, verbose_name="Last inspect")
    last_check = models.JSONField(default=dict, blank=True, editable=False, verbose_name="Last check")

    class Meta:
        """Meta attributes for Lab.

        The first constraint gives the natural key. The second one stops a name that differs only in case.
        """

        ordering = ["host", "name"]
        verbose_name = "Lab"
        constraints = [
            models.UniqueConstraint(fields=["host", "name"], name="containerlab_orchestrator_lab_host_name_unique"),
            models.UniqueConstraint(
                Lower("name"),
                "host",
                name="containerlab_orchestrator_lab_host_name_ci_unique",
                violation_error_message="A lab with this name already exists on this host.",
            ),
        ]

    def __str__(self):
        """Return the lab name."""
        return self.name

    def to_objectchange(self, action, **kwargs):
        """Return a new ObjectChange without topology_yaml, because the field can hold device configs.

        Webhooks and job hooks read the same change data, so they also do not get the field.
        """
        change = super().to_objectchange(action, **kwargs)
        for data in (change.object_data, change.object_data_v2):
            data.pop("topology_yaml", None)
        return change

    def save(self, *args, job_fields=False, **kwargs):
        """Save the lab, and keep the job fields of an existing row unless job_fields is True.

        The save first loads the saved job fields into the lab, so the change log shows the values of the row. A call
        with positional arguments or an explicit update_fields keeps the Django rule.

        Raises:
            Lab.DoesNotExist: If the row of an existing lab is gone.
        """
        if args or not self.present_in_database or job_fields or kwargs.get("update_fields") is not None:
            super().save(*args, **kwargs)
            return
        kwargs["update_fields"] = [
            field.name
            for field in self._meta.concrete_fields
            if not field.primary_key and field.name not in LAB_JOB_FIELDS
        ]
        with transaction.atomic():
            self.refresh_from_db(fields=sorted(LAB_JOB_FIELDS), from_queryset=Lab.objects.select_for_update())
            super().save(**kwargs)

    def clean(self):
        """Reject a duplicate name, a bad device filter, a group of other objects, and a subnet too small for the nodes.

        The name check ignores case. The subnet check counts the saved node rows only. A Golden Config source that is
        not available fails only when it is new or changed.
        """
        super().clean()
        errors = {}
        if (
            self.name
            and self.host_id
            and Lab.objects.filter(host_id=self.host_id, name__iexact=self.name).exclude(pk=self.pk).exists()
        ):
            errors["name"] = ["A lab with this name already exists on this host."]
        try:
            validate_json_object(self.device_filter)
        except ValidationError as error:
            errors["device_filter"] = error.messages
        else:
            filter_messages = self._changed_device_filter_messages()
            if filter_messages:
                errors["device_filter"] = filter_messages
        if self.dynamic_group_id is not None:
            group_content_type = (
                DynamicGroup.objects.filter(pk=self.dynamic_group_id)
                .values_list("content_type__app_label", "content_type__model")
                .first()
            )
            if group_content_type is not None and group_content_type != ("dcim", "device"):
                errors["dynamic_group"] = [NOT_DEVICE_GROUP_MESSAGE]
        subnet_message = self._subnet_room_message()
        if subnet_message:
            errors["mgmt_subnet"] = [subnet_message]
        source_messages = _changed_config_source_messages(self)
        if source_messages:
            errors["config_source"] = source_messages
        if errors:
            raise ValidationError(errors)

    def _changed_device_filter_messages(self):
        """Return the errors of a device filter that is new or that differs from the saved value."""
        if not self.device_filter or (self.present_in_database and self.device_filter == self._saved_device_filter()):
            return []
        try:
            validate_device_filter(self.device_filter)
        except ValidationError as error:
            return error.message_dict["device_filter"]
        return []

    def _saved_device_filter(self):
        """Return the device filter of the saved row of this lab."""
        return _saved_value(self, "device_filter")

    def _subnet_room_message(self):
        """Return an error when the saved node rows do not fit in a valid subnet, else an empty string."""
        if not self.present_in_database:
            return ""
        try:
            validate_ipv4_network(self.mgmt_subnet)
        except ValidationError:
            return ""
        room = subnet_node_room(self.mgmt_subnet)
        count = self.lab_nodes.count()
        if count <= room:
            return ""
        return f"Node addresses in the subnet: {room}. Nodes in the lab: {count}. Use a larger subnet."

    def set_create_defaults(self, user):
        """Make the user the owner and set the Planned status.

        Raises:
            ValidationError: If the Planned status is not available for labs.
        """
        self.owner = user
        try:
            self.status = Status.objects.get_for_model(Lab).get(name=LabStatusChoices.PLANNED)
        except Status.DoesNotExist as error:
            raise ValidationError(
                "The Planned status is not available for labs. Ask an administrator to add it."
            ) from error


@extras_features("graphql")
class LabNode(BaseModel):
    """One containerlab node of a lab. The Build and Inspect jobs write the rows, so the model has no change log."""

    lab = models.ForeignKey(
        to="containerlab_orchestrator.Lab",
        on_delete=models.CASCADE,
        related_name="lab_nodes",
    )
    device = models.ForeignKey(
        to="dcim.Device",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="lab_nodes",
    )
    node_name = models.CharField(max_length=CHARFIELD_MAX_LENGTH, verbose_name="Node name")
    is_stub = models.BooleanField(default=False, verbose_name="Stub")
    kind = models.CharField(max_length=CHARFIELD_MAX_LENGTH, validators=[validate_clab_kind])
    image = models.CharField(max_length=CHARFIELD_MAX_LENGTH, validators=[validate_image_reference])
    mgmt_ipv4 = models.GenericIPAddressField(protocol="IPv4", null=True, blank=True, verbose_name="Management IPv4")
    state = models.CharField(max_length=CHARFIELD_MAX_LENGTH, blank=True)
    container_id = models.CharField(max_length=CHARFIELD_MAX_LENGTH, blank=True, verbose_name="Container ID")

    class Meta:
        """Meta attributes for LabNode."""

        ordering = ["lab", "node_name"]
        verbose_name = "Lab node"
        constraints = [
            models.UniqueConstraint(fields=["lab", "node_name"], name="containerlab_orchestrator_labnode_name_unique")
        ]

    def __str__(self):
        """Return the node name."""
        return self.node_name

    def clean(self):
        """Reject a stub node with a device."""
        super().clean()
        if self.is_stub and self.device_id is not None:
            raise ValidationError({"device": "A stub node has no device."})

    def get_absolute_url(self, api=False):
        """Return the REST API URL of the row, or the lab page, because a row has no page of its own."""
        if api:
            return super().get_absolute_url(api=True)
        return self.lab.get_absolute_url()
