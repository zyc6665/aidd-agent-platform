"""Resolve runtime-executable image and resource profile references for k8s_job."""

from __future__ import annotations

import re
from typing import Any


_IMMUTABLE_IMAGE_RE = re.compile(r"@sha256:[a-fA-F0-9]{64}$")

ALLOWED_RESOURCE_PROFILE_KEYS = frozenset(
    {
        "cpu",
        "memory_gb",
        "gpu_required",
        "gpu_memory_gb",
        "tier",
        "timeout_minutes",
        "parallelism",
        "id",
        "name",
    }
)


def has_immutable_k8s_job_image(config: Any) -> bool:
    """Return whether a k8s_job config pins an executable immutable sha256 image.

    Only inspects ``config["runtime"]["image"]`` and ``config["image"]``, which
    are the exact fields merged by ``KubernetesJobExecutor`` at runtime.
    Manifest-only primary artifact references are intentionally not accepted
    until materialized onto ``config["image"]``.
    """
    if not isinstance(config, dict):
        return False

    runtime = config.get("runtime")
    if isinstance(runtime, dict) and _is_immutable_image(runtime.get("image")):
        return True
    return _is_immutable_image(config.get("image"))


def resolve_k8s_job_resource_profile(
    config: Any,
) -> tuple[str | None, dict[str, Any] | None]:
    """Return the configured ``resource_profile`` string id or dict.

    Only inspects ``config["resource_profile"]``, which is the exact field
    consumed by ``build_resource_request()`` at dispatch time. Manifest
    ``variants[].resources`` are intentionally not accepted as a fallback
    because scheduling ignores them.
    """
    if not isinstance(config, dict):
        return None, None

    profile = config.get("resource_profile")
    if isinstance(profile, str) and profile.strip():
        return profile.strip(), None
    if isinstance(profile, dict) and profile:
        return None, profile
    return None, None


def unknown_k8s_job_resource_profile_keys(profile: dict[str, Any]) -> list[str]:
    """Return sorted keys in a dict resource_profile not recognized at runtime."""
    return sorted(
        str(key) for key in profile.keys() if key not in ALLOWED_RESOURCE_PROFILE_KEYS
    )


def _is_immutable_image(value: Any) -> bool:
    return isinstance(value, str) and bool(_IMMUTABLE_IMAGE_RE.search(value.strip()))
