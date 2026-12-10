"""Jenkins-selectable RGW config profiles for continuous regression.

Profiles are chosen via ``--custom-config rgw_config_profile=<name>``
(Manual Executor ``CUSTOM_CONFIG``).

- ``qe_configuration`` (default): no-op; suite keeps normal CephCI defaults.
- ``custom-config-1``: apply the locked non-default RGW/object config set
  (reuse ``tests.rgw.scale.custom_conf``), then restart all RGW services.

Do not put customer names in profile ids or log tags.
"""

from __future__ import annotations

import secrets
from typing import Any, Dict, Optional

from tests.rgw.scale import custom_conf
from utility.log import Log
from utility.utils import parse_custom_config_list

log = Log(__name__)

DEFAULT_PROFILE = "qe_configuration"
PROFILE_KEY = "rgw_config_profile"

# Best-effort: log and continue if the build rejects these options.
SOFT_FAIL_OPTION_NAMES = (
    "rgw_sts_backward_compatibility_7_1",
)


def resolve_profile_name(test_data: Optional[Dict[str, Any]] = None) -> str:
    """Return the active profile name from run.py test_data custom-config."""
    test_data = test_data or {}
    custom_dict = test_data.get("custom_config_dict") or {}
    if not custom_dict and test_data.get("custom-config"):
        custom_dict = parse_custom_config_list(test_data.get("custom-config"))
    name = (custom_dict.get(PROFILE_KEY) or DEFAULT_PROFILE).strip()
    return name or DEFAULT_PROFILE


def apply_rgw_config_profile(cluster, test_data: Optional[Dict[str, Any]] = None) -> int:
    """Apply the selected RGW config profile. Returns 0 on success, 1 on hard failure."""
    profile = resolve_profile_name(test_data)
    log.info(f"RGW config profile selected: {profile}")

    if profile == DEFAULT_PROFILE:
        log.info("qe_configuration profile: leaving cluster defaults unchanged")
        return 0

    if profile == "custom-config-1":
        return _apply_custom_config_1(cluster)

    log.error(
        f"Unknown rgw_config_profile={profile!r}. "
        f"Supported: {DEFAULT_PROFILE}, custom-config-1"
    )
    return 1


def _apply_custom_config_1(cluster) -> int:
    """Apply locked custom-config-1 set and restart RGW services."""
    sts_key = secrets.token_hex(8)
    apply_cfg = {
        # Lab-only STS key; never use a production dump key.
        # mon_data_size_warn is in the locked paste list (not full memory targets).
        "overrides": {
            "global": {
                "mon_data_size_warn": "53687091200",
            },
            "client.rgw": {
                "rgw_sts_key": sts_key,
                "rgw_sts_backward_compatibility_7_1": "true",
            },
        },
    }

    log.info("custom-config-1: applying dump-based RGW/object configuration")
    report = custom_conf.apply_custom_config(cluster, apply_cfg)
    log.info(f"custom-config-1 apply report: {report}")

    hard_failures = []
    soft_failures = []
    for item in report.get("failed") or []:
        if any(opt in item for opt in SOFT_FAIL_OPTION_NAMES):
            soft_failures.append(item)
        else:
            hard_failures.append(item)

    for item in soft_failures:
        log.warning(f"custom-config-1 soft-fail (continuing): {item}")

    if hard_failures:
        log.error(f"custom-config-1 hard failures: {hard_failures}")
        return 1

    log.info("custom-config-1: restarting all RGW services")
    custom_conf.restart_rgw_services(cluster)
    log.info("custom-config-1: apply + RGW restart complete")
    return 0
