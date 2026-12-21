"""Plugin capabilities registry and manifest-version compatibility.

Single source of truth for what a plugin can declare it needs (e.g.
``background_tasks``) and what manifest schema version it was written
against. Pure/stdlib only, with no Django or DB dependency, so it can be
imported by lightweight standalone tooling without pulling in Celery or
triggering ``PluginManager``'s discovery/leadership machinery.
"""
from typing import Any, Dict, List, Optional

from .version_utils import compare_versions

# Categories are ordered by severity in the confirmation UI. Keeping this
# metadata here avoids a divergent frontend classification.
CAPABILITY_GROUPS: Dict[str, Dict[str, Any]] = {
    "system": {"label": "System", "order": 0},
    "network": {"label": "Network", "order": 1},
    "storage": {"label": "Storage", "order": 2},
    "data": {"label": "Data", "order": 3},
    "other": {"label": "Other", "order": 99},
}

# Each capability a plugin can declare in its manifest's "capabilities" list.
# `requires_restart` marks capabilities that bind to infrastructure only
# started at container boot. Granting one of these to a plugin doesn't take
# effect until the celery/AIO container is restarted, unlike most other
# capabilities which are expected to be pure runtime permission checks.
KNOWN_CAPABILITIES: Dict[str, Dict[str, Any]] = {
    "plugin_frontend": {
        "group": "system",
        "label": "Run plugin pages",
        "description": "Runs plugin pages in a sandboxed browser frame that can request declared plugin actions.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "background_tasks": {
        "group": "system",
        "label": "Run background tasks",
        "description": "Runs long-running or scheduled work on Dispatcharr's shared background task queue.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "persistent_service": {
        "group": "system",
        "label": "Run a persistent background service",
        "description": "Elected as a cluster-wide leader to run a long-lived service ",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "network_listener": {
        "group": "network",
        "label": "Listen for network connections",
        "description": "Binds a socket or web server that accepts inbound network connections.",
        "requires_restart": True,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "subprocess": {
        "group": "system",
        "label": "Run host processes",
        "description": "Starts commands or processes on the Dispatcharr host.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "outbound_network": {
        "group": "network",
        "label": "Access external network services",
        "description": "Connects to remote hosts or makes outbound HTTP requests.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "filesystem_write": {
        "group": "storage",
        "label": "Write outside plugin storage",
        "description": "Writes files outside the plugin's code and persistent data directories.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "celery_dispatch": {
        "group": "system",
        "label": "Dispatch approved internal tasks",
        "description": "Queues explicitly approved Dispatcharr background tasks.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "proxy_internals": {
        "group": "data",
        "label": "Use live proxy internals",
        "description": "Uses Dispatcharr live-stream proxy implementation details.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "user_data": {
        "group": "data",
        "label": "Access user account data",
        "description": "Reads Dispatcharr user account data.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
    "external_dependencies": {
        "group": "system",
        "label": "Install external Python dependencies",
        "description": "Installs declared third-party Python packages for this plugin.",
        "requires_restart": False,
        "min_manifest_version": 1,
        "max_manifest_version": None,
    },
}

# Manifest schema compatibility and behavior. Absent manifest_version is 0.
# A null bound means the schema has no bound in that direction yet.
MANIFEST_SCHEMA_POLICIES: Dict[int, Dict[str, Any]] = {
    0: {
        "min_app_version": None,
        "max_app_version": None,
        "parses_capabilities": False,
        "enforces_sandbox": False,
        "frontend_contract": None,
    },
    1: {
        "min_app_version": "0.34.0",
        "max_app_version": None,
        "parses_capabilities": True,
        "enforces_sandbox": False,
        "frontend_contract": 1,
    },
    2: {
        "min_app_version": "0.34.0",
        "max_app_version": None,
        "parses_capabilities": True,
        "enforces_sandbox": True,
        "frontend_contract": 1,
    },
}

def frontend_contract_for_manifest_version(manifest_version: int) -> Optional[int]:
    """Return the supported frontend contract, or None for unknown versions."""
    return MANIFEST_SCHEMA_POLICIES.get(manifest_version, {}).get("frontend_contract")


def capability_supported_by_manifest_version(capability_id: str, manifest_version: int) -> bool:
    """Whether a known capability can be parsed for a manifest version.

    Unknown capability ids are retained so manifests from newer Dispatcharr
    releases continue to degrade gracefully.
    """
    if not manifest_version_parses_capabilities(manifest_version):
        return False

    policy = KNOWN_CAPABILITIES.get(capability_id)
    if policy is None:
        return True

    min_manifest_version = policy["min_manifest_version"]
    max_manifest_version = policy["max_manifest_version"]
    return (
        (min_manifest_version is None or manifest_version >= min_manifest_version)
        and (max_manifest_version is None or manifest_version <= max_manifest_version)
    )


def compute_effective_capabilities(manifest: Dict[str, Any]) -> List[str]:
    """Return the sorted, deduplicated set of capabilities a plugin needs.

    Uses each capability's manifest-version bounds, then infers capabilities
    for asynchronous actions and declared plugin frontend code.
    """
    manifest_version = parse_manifest_version(manifest)
    declared = manifest.get("capabilities")
    caps = (
        set(
            capability_id
            for capability_id in declared
            if isinstance(capability_id, str)
            and capability_supported_by_manifest_version(capability_id, manifest_version)
        )
        if isinstance(declared, list)
        else set()
    )

    actions = manifest.get("actions")
    if isinstance(actions, list) and any(
        isinstance(a, dict) and a.get("async") for a in actions
    ):
        if capability_supported_by_manifest_version("background_tasks", manifest_version):
            caps.add("background_tasks")

    if isinstance(manifest.get("frontend"), dict) and frontend_contract_for_manifest_version(manifest_version) is not None:
        caps.add("plugin_frontend")

    return sorted(caps)


def capability_requires_restart(capability_id: str) -> bool:
    return bool(KNOWN_CAPABILITIES.get(capability_id, {}).get("requires_restart", False))


def describe_capabilities(capability_ids: List[str]) -> List[Dict[str, Any]]:
    """Expand capability ids into {id, label, description, requires_restart}
    dicts for the API/frontend, so the label/description/restart-requirement
    only needs to live in one place (KNOWN_CAPABILITIES above). Unknown ids
    (e.g. declared by a plugin built against a newer Dispatcharr than this
    one) get a generic "Custom capability" label instead of being dropped,
    so newer plugins degrade gracefully on older frontends.
    """
    described = []
    for capability_id in capability_ids:
        info = KNOWN_CAPABILITIES.get(capability_id)
        if info:
            group = CAPABILITY_GROUPS[info["group"]]
            described.append({
                "id": capability_id,
                "group": {"id": info["group"], **group},
                "label": info["label"],
                "description": info["description"],
                "requires_restart": bool(info.get("requires_restart", False)),
                "known": True,
            })
        else:
            group = CAPABILITY_GROUPS["other"]
            described.append({
                "id": capability_id,
                "group": {"id": "other", **group},
                "label": f"Custom capability: {capability_id}",
                "description": "",
                "requires_restart": False,
                "known": False,
            })
    return described


def parse_manifest_version(manifest: Dict[str, Any]) -> int:
    """Parse manifest["manifest_version"], defaulting to 0 (legacy/implicit).

    Falls back to 0 for invalid input. Callers deciding whether to execute a
    plugin must also check ``manifest_version_declared_valid``.
    """
    raw = manifest.get("manifest_version", 0)
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    return value if value >= 0 else 0


def manifest_version_declared_valid(manifest: Dict[str, Any]) -> bool:
    """An absent version is legacy v0; an explicit invalid version is not."""
    if "manifest_version" not in manifest:
        return True
    raw = manifest["manifest_version"]
    if type(raw) is int:
        return raw >= 0
    return isinstance(raw, str) and len(raw.strip()) <= 10 and raw.strip().isascii() and raw.strip().isdigit()


def manifest_schema_policy(manifest_version: int) -> Dict[str, Any]:
    """Return the policy for a manifest version.

    Unknown versions use the latest policy for conservative metadata handling.
    This fallback does not authorize execution: ``manifest_supported`` rejects
    versions that do not have an explicit policy.
    """
    if manifest_version in MANIFEST_SCHEMA_POLICIES:
        return MANIFEST_SCHEMA_POLICIES[manifest_version]
    return MANIFEST_SCHEMA_POLICIES[max(MANIFEST_SCHEMA_POLICIES)]


def manifest_version_enforces_sandbox(manifest_version: int) -> bool:
    """Whether a manifest version must satisfy capability sandbox gates.

    Version 0 is legacy and version 1 is the open-ended capabilities
    transition period. Future versions remain enforcing so a newer manifest
    does not lose protection when parsed best-effort by this build.
    """
    return bool(manifest_schema_policy(manifest_version)["enforces_sandbox"])


def manifest_version_parses_capabilities(manifest_version: int) -> bool:
    """Whether the manifest schema supports capability declarations."""
    return bool(manifest_schema_policy(manifest_version)["parses_capabilities"])


def min_app_version_for_manifest_version(manifest_version: int) -> Optional[str]:
    """Return the optional lower Dispatcharr compatibility bound."""
    return manifest_schema_policy(manifest_version)["min_app_version"]


def max_app_version_for_manifest_version(manifest_version: int) -> Optional[str]:
    """Return the optional upper Dispatcharr compatibility bound."""
    return manifest_schema_policy(manifest_version)["max_app_version"]


def _parse_numeric_version(version: str) -> Optional[tuple[int, int, int]]:
    if not isinstance(version, str):
        return None
    parts = version.removeprefix("v").split(".")
    if len(parts) != 3 or any(not part.isdigit() for part in parts):
        return None
    return tuple(map(int, parts))


def _development_target_version(
    app_version: str, min_version: Optional[str]
) -> Optional[str]:
    """Return the immediate unreleased version targeted by a dev build."""
    current = _parse_numeric_version(app_version)
    if current is None:
        return None
    major, minor, patch = current
    candidates = {
        (major, minor, patch + 1),
        (major, minor + 1, 0),
        (major + 1, 0, 0),
    }
    if min_version is None:
        target = (major, minor, patch + 1)
    else:
        target = _parse_numeric_version(min_version)
        if target is None:
            return None
        if target <= current:
            target = (major, minor, patch + 1)
        elif target not in candidates:
            return None
    return ".".join(map(str, target))


def app_version_meets_minimum(app_version: str, min_version: Optional[str], *, is_dev_build: bool = False) -> bool:
    if min_version is None:
        return True
    if is_dev_build:
        return _development_target_version(app_version, min_version) is not None
    return compare_versions(app_version, min_version) >= 0


def app_version_meets_maximum(
    app_version: str,
    max_version: Optional[str],
    *,
    min_version: Optional[str] = None,
    is_dev_build: bool = False,
) -> bool:
    if max_version is None:
        return True
    if is_dev_build:
        target_version = _development_target_version(app_version, min_version)
        return target_version is not None and compare_versions(target_version, max_version) <= 0
    return compare_versions(app_version, max_version) <= 0


def manifest_version_supported(manifest_version: int, app_version: str, *, is_dev_build: bool = False) -> bool:
    """True if `app_version` is within the manifest compatibility bounds.

    Timestamped dev images represent an immediate unreleased patch, minor, or
    major successor. Their bounds are evaluated against that successor.
    """
    if manifest_version not in MANIFEST_SCHEMA_POLICIES:
        return False
    min_app_version = min_app_version_for_manifest_version(manifest_version)
    max_app_version = max_app_version_for_manifest_version(manifest_version)
    return (
        app_version_meets_minimum(app_version, min_app_version, is_dev_build=is_dev_build)
        and app_version_meets_maximum(
            app_version,
            max_app_version,
            min_version=min_app_version,
            is_dev_build=is_dev_build,
        )
    )


def manifest_supported(manifest: Dict[str, Any], app_version: str, *, is_dev_build: bool = False) -> bool:
    """Whether an explicitly declared schema is valid and supported."""
    return manifest_version_declared_valid(manifest) and manifest_version_supported(
        parse_manifest_version(manifest), app_version, is_dev_build=is_dev_build,
    )
