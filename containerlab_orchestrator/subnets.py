"""Find a management subnet that no other lab on a containerlab host uses."""

import ipaddress

from django.core.exceptions import ImproperlyConfigured, ValidationError
from nautobot.apps.config import get_app_settings_or_config

from containerlab_orchestrator.constants import APP_NAME
from containerlab_orchestrator.models import Lab
from containerlab_orchestrator.validators import validate_ipv4_network

MGMT_SUBNET_PREFIX = 24
"""The prefix length of the subnet that `free_mgmt_subnet` gives."""

POOL_SETTING_MESSAGE = "The mgmt_subnet_pool setting must be an IPv4 network of /24 or larger."
"""The error for a mgmt_subnet_pool setting that is not valid."""

NO_FREE_SUBNET_MESSAGE = "No free /24 subnet in {pool} on host {host}."
"""The answer for a pool in which each /24 overlaps a lab on the host. It names no lab."""


def subnet_pool():
    """Return the mgmt_subnet_pool setting as a network.

    Raises:
        ImproperlyConfigured: If the setting is not a valid IPv4 network of /24 or larger.
    """
    pool = get_app_settings_or_config(APP_NAME, "mgmt_subnet_pool")
    try:
        validate_ipv4_network(pool)
    except ValidationError as error:
        raise ImproperlyConfigured(POOL_SETTING_MESSAGE) from error
    network = ipaddress.IPv4Network(pool)
    if network.prefixlen > MGMT_SUBNET_PREFIX:
        raise ImproperlyConfigured(POOL_SETTING_MESSAGE)
    return network


def _host_subnets(host):
    """Return the management subnets of all labs on the host, with no view limit.

    A stored value that is not an IPv4 network is skipped.
    """
    networks = []
    for value in Lab.objects.filter(host=host).values_list("mgmt_subnet", flat=True):
        try:
            networks.append(ipaddress.IPv4Network(value, strict=False))
        except (TypeError, ValueError):
            continue
    return networks


def overlapping_lab_count(host, subnet):
    """Return the number of labs on the host whose management subnet overlaps the subnet."""
    network = ipaddress.IPv4Network(subnet)
    return sum(network.overlaps(used) for used in _host_subnets(host))


def free_mgmt_subnet(host):
    """Return the first /24 of the pool, as text, that overlaps no lab on the host, else None.

    Raises:
        ImproperlyConfigured: If the mgmt_subnet_pool setting is not valid.
    """
    pool = subnet_pool()
    used_subnets = _host_subnets(host)
    for candidate in pool.subnets(new_prefix=MGMT_SUBNET_PREFIX):
        if not any(candidate.overlaps(used) for used in used_subnets):
            return str(candidate)
    return None
