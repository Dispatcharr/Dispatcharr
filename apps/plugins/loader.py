import contextlib
import copy
import fcntl
import hashlib
import importlib
import importlib.machinery
import importlib.util
import inspect
import json
import logging
import os
import re
import socket
import sys
import threading
import tempfile
import time
import types
import uuid
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from django.db import close_old_connections, connection, transaction
from django.db.models import Case, DateTimeField, Value, When
from django.utils import timezone
from dispatcharr.safe_mode import plugins_allowed, require_plugins_allowed, unloaded_plugin_status

from .capabilities import (
    compute_effective_capabilities,
    describe_capabilities,
    frontend_contract_for_manifest_version,
    manifest_supported,
    manifest_version_enforces_sandbox,
    manifest_version_parses_capabilities,
    parse_manifest_version,
)
from .context import running_as_plugin
from .database import protect_page_transactions
from .field_versions import FIELD_ATTRIBUTE_VERSIONS, FIELD_TYPE_VERSIONS, feature_supported
from .keys import normalize_plugin_key
from .sandbox import plugin_builtins, stable_plugin_data_path
from .service_runner import PluginServiceRunner
from .models import PluginConfig
from .version_utils import get_plugin_status
from version import __timestamp__, __version__

logger = logging.getLogger(__name__)
_manager_lock_type = threading.Lock


class PluginRefreshError(OSError):
    """Shared plugin refresh coordination is unavailable."""


class PluginReloadLockError(PluginRefreshError):
    """A plugin's shared reload lock cannot be opened or acquired."""


_FRONTEND_PAGE_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_MAX_FRONTEND_PAGES = 20


def normalize_frontend(manifest, manifest_version):
    """Return validated frontend metadata, or None if absent or invalid.

    Validation describes supported source, not the behavior of plugin code.
    """
    if frontend_contract_for_manifest_version(manifest_version) is None or not isinstance(manifest, dict):
        return None
    frontend = manifest.get("frontend")
    if not isinstance(frontend, dict):
        return None
    entry = frontend.get("entry")
    pages = frontend.get("pages")
    if not isinstance(entry, str) or not entry or len(entry) > 255 or "\\" in entry or "\x00" in entry:
        return None
    path = PurePosixPath(entry)
    if path.is_absolute() or any(part in (".", "..") for part in entry.split("/")) or path.suffix != ".jsx":
        return None
    if not isinstance(pages, list) or not 1 <= len(pages) <= _MAX_FRONTEND_PAGES:
        return None
    normalized = []
    ids = set()
    for page in pages:
        if not isinstance(page, dict):
            return None
        page_id, label = page.get("id"), page.get("label")
        if (not isinstance(page_id, str) or len(page_id) > 64 or not _FRONTEND_PAGE_ID.fullmatch(page_id)
                or page_id in ids or not isinstance(label, str) or not label.strip() or len(label) > 100):
            return None
        ids.add(page_id)
        normalized_page = {"id": page_id, "label": label.strip()}
        icon = page.get("icon")
        if icon is not None:
            if not isinstance(icon, str) or len(icon) > 64 or not _FRONTEND_PAGE_ID.fullmatch(icon):
                return None
            normalized_page["icon"] = icon
        category = page.get("category")
        if category is not None:
            if not isinstance(category, str) or not category.strip() or len(category) > 60:
                return None
            normalized_page["category"] = category.strip()
        normalized.append(normalized_page)
    return {"entry": entry, "pages": normalized}


def public_frontend_metadata(plugin, config, *, plugins_enabled):
    """Return page metadata only when executable frontend access is enabled."""
    contract = frontend_contract_for_manifest_version(plugin.manifest_schema_version)
    if not (plugins_enabled and plugin.manifest_compatible and contract is not None and plugin.frontend and config
            and config.enabled and "plugin_frontend" in (config.acknowledged_capabilities or [])):
        return None
    return {"pages": plugin.frontend["pages"], "contract": contract}


@contextlib.contextmanager
def _plugin_reload_lock(
    plugins_dir: str, key: str, *, shared: bool = False, wait: bool = True,
    namespace: str = "plugin-reload",
):
    """Coordinate actions and explicit reloads of one plugin across workers."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    lock_path = os.path.join(plugins_dir, f".{namespace}-{digest}.lock")
    try:
        os.makedirs(plugins_dir, exist_ok=True)
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o644)
        except FileExistsError:
            fd = None
        if fd is not None:
            # Only change a file we just created. Existing lock inodes and
            # administrator-selected permissions must remain untouched.
            try:
                os.fchmod(fd, 0o644)
                lock_file = os.fdopen(fd, "a", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
        else:
            try:
                lock_file = open(lock_path, "a", encoding="utf-8")
            except PermissionError:
                # Linux flock permits exclusive locks on readable descriptors.
                lock_file = open(lock_path, "r", encoding="utf-8")
    except OSError as exc:
        raise PluginReloadLockError(
            f"Cannot access the reload lock for plugin '{key}'. Check that all "
            "web and Celery processes can read the lock and access the plugin directory."
        ) from exc
    with lock_file:
        while True:
            try:
                mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                fcntl.flock(lock_file.fileno(), mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait:
                    raise
                from gevent import sleep

                sleep(0.01)
            except OSError as exc:
                raise PluginReloadLockError(
                    f"Cannot acquire the reload lock for plugin '{key}'. "
                    "Check that the plugin filesystem supports flock."
                ) from exc
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


_plugin_module_contexts: Dict[str, Tuple[str, str, str, Sequence[str], int]] = {}


def _register_plugin_module_context(
    plugin_key: str,
    plugin_path: str,
    storage_key: str,
    capabilities: Sequence[str],
    manifest_schema_version: int,
) -> None:
    _plugin_module_contexts[os.path.abspath(plugin_path)] = (
        plugin_key,
        os.path.abspath(plugin_path),
        storage_key,
        capabilities,
        manifest_schema_version,
    )


def _plugin_module_context(path: str):
    path = os.path.abspath(path)
    for root, context in _plugin_module_contexts.items():
        if path.startswith(f"{root}{os.sep}"):
            return context
    return None


class _PluginSourceLoader(importlib.machinery.SourceFileLoader):
    def get_code(self, fullname):
        return self.source_to_code(self.get_data(self.path), self.path)

    def exec_module(self, module):
        context = _plugin_module_context(self.path)
        if context is None:
            return super().exec_module(module)
        plugin_key, plugin_path, storage_key, capabilities, manifest_schema_version = context
        module.__builtins__ = plugin_builtins(plugin_key, plugin_path, storage_key)
        with running_as_plugin(
            plugin_key,
            capabilities=capabilities,
            manifest_schema_version=manifest_schema_version,
        ):
            return super().exec_module(module)


def _use_plugin_sources(path):
    # Same-size edits within one timestamp tick can leave valid-looking bytecode.
    # Keep source-only finders for lazy imports too, without changing bytecode
    # files or requiring write access to user-managed plugin files.
    for directory, subdirs, _ in os.walk(os.path.abspath(path)):
        subdirs[:] = [name for name in subdirs if name != "__pycache__"]
        sys.path_importer_cache[directory] = importlib.machinery.FileFinder(
            directory,
            (importlib.machinery.ExtensionFileLoader, importlib.machinery.EXTENSION_SUFFIXES),
            (_PluginSourceLoader, importlib.machinery.SOURCE_SUFFIXES),
            (importlib.machinery.SourcelessFileLoader, importlib.machinery.BYTECODE_SUFFIXES),
        )


def read_plugin_manifest(path: str) -> tuple[Optional[Dict[str, Any]], bool]:
    """Read and parse <path>/plugin.json, if present.

    Module-level (no PluginManager instance needed) so lightweight tooling
    can read manifests without booting the full plugin discovery/leadership
    machinery.
    """
    manifest_path = os.path.join(path, "plugin.json")
    if not os.path.isfile(manifest_path):
        return None, False
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        logger.warning("Invalid plugin.json for plugin at %s", path)
        return None, False
    if not isinstance(data, dict):
        logger.warning("plugin.json must be an object for plugin at %s", path)
        return None, False
    return data, True


@dataclass
class LoadedPlugin:
    key: str
    name: str
    version: str = ""
    description: str = ""
    author: str = ""
    help_url: str = ""
    module: Any = None
    instance: Any = None
    fields: List[Dict[str, Any]] = field(default_factory=list)
    actions: List[Dict[str, Any]] = field(default_factory=list)
    capabilities: List[str] = field(default_factory=list)
    frontend: Optional[Dict[str, Any]] = None
    dynamic_fields: bool = False
    manifest_schema_version: int = 0
    manifest_compatible: bool = True
    trusted: bool = False
    loaded: bool = False
    path: Optional[str] = None
    folder_name: Optional[str] = None
    legacy: bool = False
    data_dir: str = ""
    # Snapshot of merged settings taken at discovery time, used only to build
    # the lightweight context passed to on_leader_acquired/on_leader_lost --
    # the leadership tick loop must not hit the DB on every tick (see
    # PluginManager._leadership_tick), so it can't call _build_context()'s
    # live PluginConfig lookup like run_action()/stop_plugin() do.
    cached_settings: Dict[str, Any] = field(default_factory=dict)


class PluginManager:
    """Singleton manager that discovers and runs plugins from /data/plugins."""

    _instance: Optional["PluginManager"] = None
    _instance_lock = _manager_lock_type()

    # Leader-election tuning (see apps/plugins/loader.py leadership methods
    # below). 30s TTL / 10s renewal mirrors apps/proxy/live_proxy/server.py's
    # ProxyServer channel-ownership lease, which uses the same tradeoff.
    LEADER_LEASE_TTL = 30
    LEADER_RENEW_INTERVAL = 10

    # Minimum seconds between report_progress writes for a given task, unless
    # it's the completion call or percent jumped a lot, avoiding a plugin's
    # tight progress loop hammering the websocket + several Redis calls.
    PROGRESS_MIN_INTERVAL = 0.3
    PROGRESS_MIN_PERCENT_JUMP = 10

    @classmethod
    def get(cls) -> "PluginManager":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def _after_fork_child(cls) -> None:
        # Never release the parent's lease or stop its services from the child.
        # A lock held by another parent thread cannot be reused after fork.
        cls._instance = None
        cls._instance_lock = _manager_lock_type()

    def __init__(self) -> None:
        self.plugins_dir = os.environ.get("DISPATCHARR_PLUGINS_DIR", "/data/plugins")
        self._registry: Dict[str, LoadedPlugin] = {}
        self._package_names: Dict[str, str] = {}
        self._alias_names: Dict[str, str] = {}
        self._reload_token_path = os.path.join(self.plugins_dir, ".reload_token")
        self._last_reload_token = 0.0
        self._discovery_completed = False
        self._lock = threading.RLock()
        self._discovery_lock = threading.RLock()
        self._lifecycle_locks = {}
        self._reload_state_path = os.path.join(self.plugins_dir, ".reload_state.json")
        self._applied_reload_state = None
        self._configs_available = False
        self._transaction_refresh_keys = set()

        # Leader-election state, all process-local. `_leadership_state` maps
        # plugin_key -> "leader"/"follower"; only keys with a value are
        # tracked at all, and only plugins defining on_leader_acquired ever
        # get an entry. The instance token prevents two managers in the same
        # process from mistaking one another's Redis lease for their own.
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        self._leadership_state: Dict[str, str] = {}
        self._leadership_lock = threading.RLock()
        self._leadership_thread_started = False
        self._service_runner = PluginServiceRunner(logger)
        self._service_failures = {}
        self._service_retry_at = {}
        # Keys already warned about missing the persistent_service capability,
        # so _leadership_tick logs once per plugin instead of every tick.
        self._leadership_capability_warned: set = set()

        # Ensure plugins directory exists
        os.makedirs(self.plugins_dir, exist_ok=True)
        if self.plugins_dir not in sys.path:
            sys.path.append(self.plugins_dir)

        self._ensure_leadership_loop_started()

    def discover_plugins(
        self,
        *,
        sync_db: bool = True,
        force_reload: bool = False,
        use_cache: bool = False,
        release_connections: bool = True,
        changed_keys: Optional[Sequence[str]] = None,
        wait_for_reload: bool = True,
        stop_keys: Sequence[str] = (),
    ) -> Dict[str, LoadedPlugin]:
        if not plugins_allowed():
            return {}
        discovered = False
        try:
            with self._discovery_lock:
                if force_reload or changed_keys is not None:
                    if changed_keys is not None and not force_reload and connection.in_atomic_block:
                        pending = tuple(changed_keys)
                        # Peer workers must not consume uncommitted configuration.
                        # Recheck locally after either commit or rollback as well.
                        self._transaction_refresh_keys.update(pending)
                        transaction.on_commit(lambda: self._touch_reload_token(keys=pending))
                    else:
                        self._touch_reload_token(keys=changed_keys if not force_reload else None)
                state = self._read_reload_state()
                if state is None:
                    # Repair lost/invalid state with a new full-discovery epoch.
                    # One repair converges instead of restarting services on
                    # every subsequent check of the same broken state.
                    self._touch_reload_token()
                    state = self._read_reload_state()
                token = self._get_reload_token()
                previous = self._applied_reload_state
                # Revisions are the source of truth, not notification mtimes.
                # Tombstones remain in the map so arbitrarily late workers see deletions.
                full = force_reload or state is None or previous is None or (
                    previous is not None and state["epoch"] != previous["epoch"]
                )
                changed = set()
                if state is not None:
                    old = previous["plugins"] if previous else {}
                    changed = {key for key in old.keys() | state["plugins"].keys()
                               if old.get(key) != state["plugins"].get(key)}
                changed.update(changed_keys or ())
                if not connection.in_atomic_block:
                    changed.update(self._transaction_refresh_keys)
                if use_cache and self._discovery_completed and not full and not changed:
                    return self._registry
                with self._lock:
                    previous_packages = dict(self._package_names)
                    previous_aliases = dict(self._alias_names)
                    previous_paths = {key: lp.path for key, lp in self._registry.items() if lp.path}
                    affected = set(self._registry) if full else changed
                # Order: discovery, filesystem reload locks, per-key lifecycle,
                # registry. Actions never discover while holding a shared lock.
                with contextlib.ExitStack() as stack:
                    for key in sorted(affected):
                        stack.enter_context(_plugin_reload_lock(self.plugins_dir, key, wait=wait_for_reload))
                        lifecycle = self._lifecycle_lock(key)
                        if not lifecycle.acquire(blocking=wait_for_reload):
                            raise BlockingIOError("Plugin lifecycle is busy")
                        stack.callback(lifecycle.release)
                    discovered = True
                    result = self._discover_plugins_impl(
                        sync_db=sync_db, force_reload=full,
                        previous_packages=previous_packages, previous_aliases=previous_aliases,
                        previous_paths=previous_paths, token=token, changed_keys=changed,
                        stop_keys=stop_keys,
                    )
                    if self._configs_available:
                        self._applied_reload_state = state
                        if not connection.in_atomic_block:
                            self._transaction_refresh_keys.difference_update(changed)
                    return result
        finally:
            # Discovery runs outside Django's request/task cycle (boot, worker_ready).
            if release_connections and discovered:
                close_old_connections()

    def _discover_plugins_impl(
        self,
        *,
        sync_db: bool,
        force_reload: bool,
        previous_packages: Dict[str, str],
        previous_aliases: Dict[str, str],
        previous_paths: Dict[str, str],
        token: int,
        changed_keys=None,
        stop_keys=(),
    ) -> Dict[str, LoadedPlugin]:
        try:
            changed_keys = set(changed_keys or ())
            with self._lock:
                previous_registry = dict(self._registry)
            configs: Optional[Dict[str, PluginConfig]] = None
            try:
                configs = {c.key: c for c in PluginConfig.objects.all()}
            except Exception:
                logger.warning("Plugin configuration unavailable; deferring refresh", exc_info=True)
            self._configs_available = configs is not None
            if configs is None and previous_registry:
                self._discovery_completed = False
                return self._registry
            released_leader_keys = set()
            for key in set(stop_keys) & previous_registry.keys():
                self.stop_plugin(key, reason="reload")
                released_leader_keys.add(key)
            if force_reload or changed_keys:
                # The old instance owns the service it started. Tear it down
                # before unloading its module or replacing it in the registry.
                with self._lock:
                    previous_registry = dict(self._registry)
                with self._leadership_lock:
                    leader_keys = [
                        key for key, state in self._leadership_state.items() if state == "leader"
                    ]
                for key in leader_keys:
                    if key in released_leader_keys:
                        continue
                    if not force_reload and key not in changed_keys:
                        continue
                    self._release_plugin_leadership(key, previous_registry.get(key))
                    released_leader_keys.add(key)

            new_registry: Dict[str, LoadedPlugin] = {}
            new_packages: Dict[str, str] = {}
            new_aliases: Dict[str, str] = {}
            for entry in sorted(os.listdir(self.plugins_dir)):
                if entry == "_data":
                    continue
                path = os.path.join(self.plugins_dir, entry)
                if not os.path.isdir(path):
                    continue

                has_pkg = os.path.exists(os.path.join(path, "__init__.py"))
                has_pluginpy = os.path.exists(os.path.join(path, "plugin.py"))
                if not (has_pkg or has_pluginpy):
                    continue

                plugin_key = normalize_plugin_key(entry)

                if not force_reload and plugin_key not in changed_keys and plugin_key in previous_registry:
                    new_registry[plugin_key] = previous_registry[plugin_key]
                    if plugin_key in previous_packages:
                        new_packages[plugin_key] = previous_packages[plugin_key]
                    if plugin_key in previous_aliases:
                        new_aliases[plugin_key] = previous_aliases[plugin_key]
                    continue

                reload_entry = force_reload or plugin_key in changed_keys
                if reload_entry:
                    prev_alias = previous_aliases.get(plugin_key)
                    if prev_alias:
                        self._unload_alias(prev_alias)
                    prev_path = previous_paths.get(plugin_key)
                    if prev_path:
                        self._unload_path_modules(prev_path)

                cfg = configs.get(plugin_key) if configs else None
                lp, package_name, alias_name = self._load_and_merge_plugin_entry(
                    plugin_key,
                    entry,
                    path,
                    cfg=cfg,
                    force_reload=reload_entry,
                    previous_package=previous_packages.get(plugin_key),
                )
                if reload_entry:
                    self._service_failures.pop(plugin_key, None)
                    self._service_retry_at.pop(plugin_key, None)
                new_registry[plugin_key] = lp
                if package_name:
                    new_packages[plugin_key] = package_name
                if alias_name:
                    new_aliases[plugin_key] = alias_name

            if force_reload or changed_keys:
                # Remove stale modules for plugins that no longer exist
                removed_keys = (set(previous_packages) | set(previous_paths)) - set(new_registry)
                for key in removed_keys:
                    # Release synchronously rather than waiting on TTL expiry.
                    if key not in released_leader_keys:
                        self._release_plugin_leadership(key)
                    prev_package = previous_packages.get(key)
                    if prev_package:
                        self._unload_package(prev_package)
                    prev_alias = previous_aliases.get(key)
                    if prev_alias:
                        self._unload_alias(prev_alias)
                    prev_path = previous_paths.get(key)
                    if prev_path:
                        self._unload_path_modules(prev_path)

            retirement_results = []
            retirement_count = 0
            registered_paths = self._registered_plugin_paths()
            if configs is not None:
                # Retained Task objects survive failed discovery and rolled-back cleanup.
                paths = set(previous_paths.items()) | registered_paths
                for key, path in paths:
                    if key not in configs and not os.path.exists(path):
                        retirement_count += 1

                        def retire(key=key, path=path):
                            retirement_results.append(self._retire_missing_plugin_tasks(key, path))

                        transaction.on_commit(retire)

            with self._lock:
                self._registry = new_registry
                self._package_names = new_packages
                self._alias_names = new_aliases
                complete = (
                    (configs is not None or not (new_registry or registered_paths))
                    and len(retirement_results) == retirement_count
                    and all(retirement_results)
                )
                if complete:
                    self._last_reload_token = token
                self._discovery_completed = complete

            for plugin_key, lp in new_registry.items():
                if lp.loaded:
                    self._record_owned_tasks(plugin_key, configs.get(plugin_key) if configs else None)

            (logger.info if new_registry else logger.debug)(
                f"Discovered {len(new_registry)} plugin(s)"
            )
        except FileNotFoundError:
            logger.warning(f"Plugins directory not found: {self.plugins_dir}")

        # Sync DB records (optional)
        if sync_db:
            try:
                self._sync_db_with_registry(new_registry if 'new_registry' in locals() else None)
            except Exception:
                # Defer sync if database is not ready (e.g., first startup before migrate)
                logger.exception("Deferring plugin DB sync; database not ready yet")
        return self._registry

    def iter_actions_for_event(self, event_name: str) -> Iterator[Tuple[str, str]]:
        """Yield (plugin_key, action_id) pairs from the in-memory registry."""
        with self._lock:
            registry = list(self._registry.items())
        for key, lp in registry:
            for action in lp.actions or []:
                if not isinstance(action, dict):
                    continue
                action_id = action.get("id")
                events = action.get("events")
                if (
                    action_id
                    and isinstance(events, (list, tuple))
                    and event_name in events
                ):
                    yield key, action_id

    def _own_alias(self, key: str) -> Optional[str]:
        """The plugin's folder name, if sys.modules holds a package rooted in this plugin's directory."""
        with self._lock:
            lp = self._registry.get(key)
        if not lp or not lp.folder_name or not lp.path or not self._is_valid_identifier(lp.folder_name):
            return None
        module = sys.modules.get(lp.folder_name)
        plugin_dir = os.path.abspath(lp.path)
        if any(os.path.abspath(entry) == plugin_dir for entry in getattr(module, "__path__", None) or ()):
            return lp.folder_name
        return None

    def _registered_task_names(self, key: str) -> set:
        """Celery tasks whose callable is defined in this plugin's directory."""
        # Different folder names can resolve to the same internal package name.
        return self._task_names_from_path(self.get_plugin_path(key))

    def _record_owned_tasks(self, key: str, cfg: Optional[PluginConfig]) -> None:
        if cfg is None:
            return
        try:
            registered = self._registered_task_names(key)
            stored = PluginConfig.objects.filter(key=key).values_list("owned_tasks", flat=True).first()
            if registered <= set(stored or []):
                return
            # Re-read under the lock: other processes may have recorded different names since the read above.
            with transaction.atomic():
                locked = PluginConfig.objects.select_for_update().filter(key=key).first()
                if locked is None:
                    return
                names = sorted(set(locked.owned_tasks or []) | registered)
                PluginConfig.objects.filter(pk=locked.pk).update(owned_tasks=names)
        except Exception:
            logger.exception("Could not record Celery tasks owned by plugin '%s'", key)

    def _owned_task_names(self, cfg: PluginConfig, *, path: Optional[str] = None) -> set:
        from dispatcharr.celery import app as celery_app

        names = set(cfg.owned_tasks or [])
        root = os.path.abspath(path or self.get_plugin_path(cfg.key))
        try:
            names |= self._task_names_from_path(root)
        except Exception:
            logger.exception("Could not read registered Celery tasks for plugin '%s'", cfg.key)
        for name in list(names):
            task = celery_app.tasks.get(name)
            source = self._task_source_path(task) if task is not None else None
            # A current callable outside the plugin overrides recorded ownership.
            if source and not os.path.abspath(source).startswith(f"{root}{os.sep}"):
                names.discard(name)
        return names

    @staticmethod
    def _task_source_path(task):
        run = inspect.unwrap(task.run)
        return getattr(run, "__globals__", {}).get("__file__")

    def _task_names_from_path(self, path: str) -> set:
        from dispatcharr.celery import app as celery_app

        root = os.path.abspath(path)
        names = set()
        for name, task in celery_app.tasks.copy().items():
            source = self._task_source_path(task)
            if source and os.path.abspath(source).startswith(f"{root}{os.sep}"):
                names.add(name)
        return names

    def _unregister_tasks_from_path(self, path: str) -> None:
        from dispatcharr.celery import app as celery_app

        with self._lock:
            for name in self._task_names_from_path(path):
                celery_app.tasks.pop(name, None)

    def _registered_plugin_paths(self) -> set:
        from dispatcharr.celery import app as celery_app

        root = os.path.abspath(self.plugins_dir)
        paths = set()
        for task in celery_app.tasks.copy().values():
            source = self._task_source_path(task)
            if not source or not os.path.abspath(source).startswith(f"{root}{os.sep}"):
                continue
            folder, separator, _ = os.path.relpath(os.path.abspath(source), root).partition(os.sep)
            if separator:
                paths.add((folder.replace(" ", "_").lower(), os.path.join(root, folder)))
        return paths

    def _retire_missing_plugin_tasks(self, key: str, path: str) -> bool:
        try:
            if PluginConfig.objects.filter(key=key).exists() or os.path.exists(path):
                return True
            self._unregister_tasks_from_path(path)
            return True
        except Exception:
            with self._lock:
                self._discovery_completed = False
            logger.exception("Could not retire Celery tasks for removed plugin '%s'", key)
            return False

    def refresh_task_ownership(self) -> None:
        with self._lock:
            warm_registry = bool(self._registry)
        # A cold process can clean recorded history without importing enabled code.
        if warm_registry or self._registered_plugin_paths():
            self.discover_plugins(sync_db=False, use_cache=True)

    def _load_current_task_names(self, cfg: PluginConfig) -> set:
        """Load only this plugin before deciding which schedules can resume."""
        require_plugins_allowed()
        from dispatcharr.celery import app as celery_app

        with self._lock:
            path = self.get_plugin_path(cfg.key)
            manifest, has_manifest = self._read_manifest(path)
            if has_manifest and not manifest_supported(manifest, __version__, is_dev_build=__timestamp__ is not None):
                raise ValueError(f"Plugin '{cfg.key}' has an unsupported manifest version")
            manifest_version = parse_manifest_version(manifest) if has_manifest else 0
            capabilities = compute_effective_capabilities(manifest) if has_manifest else ()
            folder = os.path.basename(path)
            package = self._resolve_package_name(cfg.key)
            previous = self._registry.get(cfg.key)
            old_tasks = {
                name: celery_app.tasks[name]
                for name in self._task_names_from_path(path)
            }
            # Callable globals retain the source path after alias modules unload.
            # Remove only this plugin's task objects before importing current code.
            for name in old_tasks:
                celery_app.tasks.pop(name, None)
            self._unload_package(package)
            self._unload_path_modules(path)
            try:
                loaded, package = self._load_plugin(
                    cfg.key, path, folder_name=folder, force_reload=True,
                    previous_package=package,
                    storage_key=cfg.slug or cfg.key,
                    capabilities=capabilities,
                    manifest_schema_version=manifest_version,
                    saved_settings=cfg.settings or {},
                )
                if loaded is None:
                    raise ValueError(f"Plugin '{cfg.key}' could not be loaded")
            except Exception:
                celery_app.tasks.update(old_tasks)
                raise
            loaded.loaded = True
            loaded.trusted = True
            loaded.frontend = normalize_frontend(manifest, manifest_version) if has_manifest else None
            loaded.dynamic_fields = manifest.get("dynamic_fields") is True if has_manifest else False
            self._registry[cfg.key] = loaded
            self._package_names[cfg.key] = package
            alias = self._own_alias(cfg.key)
            if alias:
                self._alias_names[cfg.key] = alias
            else:
                self._alias_names.pop(cfg.key, None)
            names = self._task_names_from_path(path)
            cfg.owned_tasks = sorted(set(cfg.owned_tasks or []) | names)
            cfg.save(update_fields=["owned_tasks", "updated_at"])
            return names

    def suspend_schedules(self, cfg: PluginConfig) -> int:
        """Disable the plugin's enabled PeriodicTask rows and record their pks.

        `cfg` must be row-locked by the caller's transaction.
        """
        from django_celery_beat.models import PeriodicTask, PeriodicTasks

        with transaction.atomic():
            names = self._owned_task_names(cfg)
            pks = list(
                PeriodicTask.objects.select_for_update().filter(
                    task__in=names, enabled=True
                ).order_by("pk").values_list("pk", flat=True)
            )
            if not pks:
                return 0
            PeriodicTask.objects.filter(pk__in=pks, task__in=names, enabled=True).update(
                enabled=False, last_run_at=None, date_changed=timezone.now()
            )
            PeriodicTasks.update_changed()
            cfg.suspended_schedules = sorted(set(cfg.suspended_schedules or []) | set(pks))
            cfg.save(update_fields=["suspended_schedules", "updated_at"])
        return len(pks)

    def restore_schedules(self, cfg: PluginConfig) -> int:
        """Re-enable suspended rows that still run one of the plugin's tasks.

        `cfg` must be row-locked by the caller's transaction.
        """
        from django_celery_beat.models import PeriodicTask, PeriodicTasks

        pks = list(cfg.suspended_schedules or [])
        if not pks:
            return 0
        with transaction.atomic():
            names = self._load_current_task_names(cfg)
            now = timezone.now()
            # Beat backdates an unset last_run_at when start_time is set, making the row
            # due at once. Leave it unset only for rows that have not reached start_time.
            restored = PeriodicTask.objects.filter(
                pk__in=pks, task__in=names, enabled=False
            ).update(
                enabled=True,
                last_run_at=Case(
                    When(start_time__gt=now, then=None),
                    default=Value(now),
                    output_field=DateTimeField(),
                ),
                date_changed=now,
            )
            PeriodicTasks.update_changed()
            cfg.suspended_schedules = []
            cfg.save(update_fields=["suspended_schedules", "updated_at"])
        return restored

    def delete_plugin_periodic_tasks(self, key: str, *, path: Optional[str] = None) -> int:
        """Delete the PeriodicTask rows of a plugin being removed.

        Rows are matched only by exact Celery task name, from the names recorded
        while the plugin was enabled plus those registered in this process. Must
        run before its PluginConfig row is deleted.
        """
        from django_celery_beat.models import PeriodicTask

        cfg = PluginConfig.objects.filter(key=key).first()
        names = (
            self._owned_task_names(cfg, path=path) if cfg
            else self._task_names_from_path(path or self.get_plugin_path(key))
        )
        if not names:
            logger.info("No Celery tasks recorded for plugin '%s'; its schedules are left untouched", key)
            return 0
        with transaction.atomic():
            pks = list(
                PeriodicTask.objects.select_for_update().filter(
                    task__in=names
                ).order_by("pk").values_list("pk", flat=True)
            )
            # Schedule definitions may be shared with a concurrent task writer.
            # Remove only these tasks; leave interval and crontab rows intact.
            _, deleted = PeriodicTask.objects.filter(pk__in=pks, task__in=names).delete()
        return deleted.get(PeriodicTask._meta.label, 0)
    def _load_and_merge_plugin_entry(
        self,
        plugin_key: str,
        entry: str,
        path: str,
        *,
        cfg: Optional[PluginConfig],
        force_reload: bool,
        previous_package: Optional[str],
    ) -> Tuple[LoadedPlugin, Optional[str], Optional[str]]:
        """Load one plugin directory entry and merge in its plugin.json manifest.

        Shared by the full-directory scan in `_discover_plugins_impl` and by
        `reload_plugin` (single-plugin reload), so the two paths can't drift.
        Returns (loaded_plugin_or_placeholder, package_name, alias_name).
        """
        alias_name = self._resolve_alias_name(entry, path)
        enabled = bool(cfg and cfg.enabled)
        trusted = bool(cfg and (cfg.ever_enabled or cfg.enabled))

        manifest, has_manifest = self._read_manifest(path)
        legacy = not has_manifest
        manifest_name = None
        manifest_version = None
        manifest_description = None
        manifest_author = None
        manifest_help_url = None
        manifest_fields: List[Dict[str, Any]] = []
        manifest_actions: List[Dict[str, Any]] = []
        manifest_capabilities: List[str] = []
        manifest_frontend = None
        manifest_schema_version = 0
        manifest_compatible = True
        if has_manifest and isinstance(manifest, dict):
            manifest_name = manifest.get("name") if isinstance(manifest.get("name"), str) else None
            manifest_version = manifest.get("version") if isinstance(manifest.get("version"), str) else None
            manifest_description = manifest.get("description") if isinstance(manifest.get("description"), str) else None
            manifest_author = manifest.get("author") if isinstance(manifest.get("author"), str) else None
            manifest_help_url = manifest.get("help_url") if isinstance(manifest.get("help_url"), str) else None
            manifest_schema_version = parse_manifest_version(manifest)
            manifest_fields = self._normalize_fields(manifest.get("fields", []), manifest_schema_version)
            manifest_actions = self._normalize_actions(manifest.get("actions", []))
            manifest_capabilities = compute_effective_capabilities(manifest)
            manifest_frontend = normalize_frontend(manifest, manifest_schema_version)
            manifest_compatible = manifest_supported(manifest, __version__, is_dev_build=__timestamp__ is not None)
            if not manifest_compatible:
                logger.warning(
                    "Plugin '%s' declares an invalid or unsupported manifest_version=%r (running Dispatcharr %s); refusing to load it.",
                    plugin_key,
                    manifest.get("manifest_version"),
                    __version__,
                )

        display_name = manifest_name or entry
        display_version = manifest_version if manifest_version is not None else (cfg.version if cfg else "")
        display_description = manifest_description if manifest_description is not None else (cfg.description if cfg else "")

        def _make_placeholder() -> LoadedPlugin:
            return LoadedPlugin(
                key=plugin_key,
                name=display_name,
                version=display_version,
                description=display_description,
                author=manifest_author or "",
                help_url=manifest_help_url or "",
                fields=manifest_fields if has_manifest else [],
                actions=manifest_actions if has_manifest else [],
                capabilities=manifest_capabilities if has_manifest else [],
                frontend=manifest_frontend,
                dynamic_fields=manifest.get("dynamic_fields") is True if has_manifest else False,
                manifest_schema_version=manifest_schema_version,
                manifest_compatible=manifest_compatible,
                trusted=trusted,
                loaded=False,
                path=path,
                folder_name=entry,
                legacy=legacy,
            )

        if not enabled or not manifest_compatible:
            return _make_placeholder(), None, None

        try:
            lp, package_name = self._load_plugin(
                plugin_key,
                path,
                folder_name=entry,
                force_reload=force_reload,
                previous_package=previous_package,
                storage_key=cfg.slug if cfg and cfg.slug else plugin_key,
                capabilities=manifest_capabilities,
                manifest_schema_version=manifest_schema_version,
                saved_settings=cfg.settings or {},
            )
            if not lp:
                return _make_placeholder(), None, None

            if manifest_name and (not lp.name or lp.name == plugin_key):
                lp.name = manifest_name
            if manifest_version is not None and not lp.version:
                lp.version = manifest_version
            if manifest_description is not None and not lp.description:
                lp.description = manifest_description
            if manifest_author is not None and not lp.author:
                lp.author = manifest_author
            if manifest_help_url is not None and not lp.help_url:
                lp.help_url = manifest_help_url
            if manifest_fields and not lp.fields:
                lp.fields = manifest_fields
            if manifest_version_enforces_sandbox(manifest_schema_version):
                # Version-2 manifests are the authority for executable action
                # metadata. Loading an undeclared Python action would let it
                # request async dispatch without appearing in the capability
                # confirmation shown while the plugin is still disabled.
                lp.actions = manifest_actions
            elif manifest_actions and not lp.actions:
                lp.actions = manifest_actions
            if (
                manifest_version_parses_capabilities(manifest_schema_version)
                and any(action.get("async") for action in lp.actions if isinstance(action, dict))
            ):
                manifest_capabilities = sorted(
                    set(manifest_capabilities) | {"background_tasks"}
                )
            lp.capabilities = manifest_capabilities
            lp.frontend = manifest_frontend
            lp.dynamic_fields = manifest.get("dynamic_fields") is True if has_manifest else False
            lp.manifest_schema_version = manifest_schema_version
            lp.trusted = trusted
            lp.loaded = True
            lp.path = path
            lp.folder_name = entry
            lp.legacy = legacy
            lp.cached_settings = self._merge_settings_with_defaults(
                cfg.settings if cfg else {}, lp.fields or []
            )
            return lp, package_name, alias_name
        except Exception:
            logger.exception(f"Failed to load plugin '{plugin_key}' from {path}")
            return _make_placeholder(), None, None

    def _load_plugin(
        self,
        key: str,
        path: str,
        *,
        folder_name: str,
        force_reload: bool,
        previous_package: Optional[str],
        storage_key: str,
        capabilities: Sequence[str] = (),
        manifest_schema_version: int = 0,
        saved_settings: Optional[Dict[str, Any]] = None,
    ) -> tuple[Optional[LoadedPlugin], Optional[str]]:
        require_plugins_allowed()
        path = os.path.abspath(path)
        manifest, has_manifest = self._read_manifest(path)
        if has_manifest and (
            not manifest_supported(manifest, __version__, is_dev_build=__timestamp__ is not None)
            or parse_manifest_version(manifest) != manifest_schema_version
        ):
            logger.warning("Refusing to load plugin '%s' with an unsupported manifest version", key)
            return None, None
        # Plugin can be a package and/or contain plugin.py. Prefer plugin.py when present.
        has_pkg = os.path.exists(os.path.join(path, "__init__.py"))
        has_pluginpy = os.path.exists(os.path.join(path, "plugin.py"))
        if not (has_pkg or has_pluginpy):
            logger.debug(f"Skipping {path}: no plugin.py or package")
            return None, None

        _use_plugin_sources(path)
        _register_plugin_module_context(
            key,
            path,
            storage_key,
            capabilities,
            manifest_schema_version,
        )
        data_dir = stable_plugin_data_path(key, path, storage_key)

        package_name = self._resolve_package_name(key)
        alias_name = self._resolve_alias_name(folder_name, path)

        if force_reload and previous_package:
            self._unload_package(previous_package)

        module = None
        plugin_cls = None
        last_error = None

        # Ensure a package context exists for plugin.py (even without __init__.py)
        if has_pluginpy:
            self._ensure_namespace_package(package_name, path, alias=alias_name)

            module_name = f"{package_name}.plugin"
            plugin_path = os.path.join(path, "plugin.py")
            try:
                logger.debug(f"Importing plugin module {module_name} from {plugin_path}")
                module = self._load_module_from_path(
                    module_name,
                    plugin_path,
                    is_package=False,
                    plugin_key=key,
                    plugin_path=path,
                    storage_key=storage_key,
                    capabilities=capabilities,
                    manifest_schema_version=manifest_schema_version,
                )
                if alias_name:
                    self._register_alias_module(f"{alias_name}.plugin", module, path)
                plugin_cls = getattr(module, "Plugin", None)
                if plugin_cls is None:
                    logger.warning(f"Module {module_name} has no Plugin class")
            except Exception as e:
                last_error = e
                logger.exception(f"Error importing module {module_name}")

        if plugin_cls is None and has_pkg:
            module_name = package_name
            init_path = os.path.join(path, "__init__.py")
            try:
                logger.debug(f"Importing plugin package {module_name} from {init_path}")
                module = self._load_module_from_path(
                    module_name,
                    init_path,
                    is_package=True,
                    plugin_key=key,
                    plugin_path=path,
                    storage_key=storage_key,
                    capabilities=capabilities,
                    manifest_schema_version=manifest_schema_version,
                )
                self._register_alias_module(alias_name, module, path)
                plugin_cls = getattr(module, "Plugin", None)
                if plugin_cls is None:
                    logger.warning(f"Module {module_name} has no Plugin class")
            except Exception as e:
                last_error = e
                logger.exception(f"Error importing module {module_name}")

        if plugin_cls is None:
            if last_error:
                raise last_error
            logger.warning(f"No Plugin class found for {key}; skipping")
            return None, package_name

        with running_as_plugin(
            key,
            capabilities=capabilities,
            manifest_schema_version=manifest_schema_version,
        ):
            instance = plugin_cls()

        name = getattr(instance, "name", key)
        version = getattr(instance, "version", "")
        description = getattr(instance, "description", "")
        author = getattr(instance, "author", "")
        help_url = getattr(instance, "help_url", "")
        fields = self._plugin_fields(instance, key, data_dir, path, capabilities, manifest_schema_version, saved_settings)
        actions = getattr(instance, "actions", [])
        fields = self._normalize_fields(fields, manifest_schema_version)
        actions = self._normalize_actions(actions)

        lp = LoadedPlugin(
            key=key,
            name=name,
            version=version,
            description=description,
            author=author or "",
            help_url=help_url or "",
            module=module,
            instance=instance,
            fields=fields,
            actions=actions,
            path=path,
            folder_name=folder_name,
            data_dir=data_dir,
        )
        return lp, package_name

    def _sync_db_with_registry(self, registry: Optional[Dict[str, LoadedPlugin]] = None):
        if registry is None:
            with self._lock:
                registry = dict(self._registry)
        with transaction.atomic():
            for key, lp in registry.items():
                obj, _ = PluginConfig.objects.get_or_create(
                    key=key,
                    defaults={
                        "name": lp.name,
                        "version": lp.version,
                        "description": lp.description,
                        "settings": {},
                    },
                )
                # Update meta if changed
                changed = False
                if obj.name != lp.name:
                    obj.name = lp.name
                    changed = True
                if obj.version != lp.version:
                    obj.version = lp.version
                    changed = True
                if obj.description != lp.description:
                    obj.description = lp.description
                    changed = True
                if changed:
                    obj.save(update_fields=["name", "version", "description", "updated_at"])

    def _plugin_fields(self, instance, key, data_dir, path, capabilities, manifest_version, settings):
        get_fields = getattr(instance, "get_fields", None)
        if not callable(get_fields):
            return getattr(instance, "fields", [])
        active = [True]

        def authorize_discovery(shared):
            if not active[0]:
                raise PermissionError("Plugin discovery context has expired")
            if shared and manifest_version_enforces_sandbox(manifest_version) and "filesystem_write" not in capabilities:
                raise PermissionError(f"Plugin '{key}' requires the 'filesystem_write' capability")

        from .filesystem import make_filesystem_context
        context = {
            "settings": copy.deepcopy(settings or {}), "data_dir": data_dir,
            "code_dir": path, "logger": logger,
            "dispatcharr": make_filesystem_context(data_dir, authorize_discovery),
        }
        try:
            with running_as_plugin(key, capabilities=capabilities, manifest_schema_version=manifest_version):
                return get_fields(context)
        finally:
            active[0] = False

    def list_plugins(self) -> List[Dict[str, Any]]:
        from .models import PluginConfig, PluginRepo

        plugins: List[Dict[str, Any]] = []
        with self._lock:
            registry_snapshot = dict(self._registry)
        try:
            configs = {c.key: c for c in PluginConfig.objects.select_related("source_repo").all()}
        except Exception as e:
            # Database might not be migrated yet; fall back to registry only
            logger.warning("PluginConfig table unavailable; listing registry only: %s", e)
            configs = {}

        # Build repo latest-version lookup from cached manifests
        repo_latest = {}  # slug -> latest_version
        try:
            for repo in PluginRepo.objects.filter(enabled=True):
                manifest_data = repo.cached_manifest or {}
                manifest = manifest_data.get("manifest", manifest_data)
                for rp in manifest.get("plugins", []):
                    s = rp.get("slug", "")
                    if s:
                        repo_latest[s] = rp.get("latest_version", "")
        except Exception:
            pass

        frontend_allowed = plugins_allowed()
        # First, include all discovered plugins
        for key, lp in registry_snapshot.items():
            conf = configs.get(key)
            conf_slug = conf.slug if conf else ""
            trusted = bool(conf and (conf.ever_enabled or conf.enabled))
            fields = lp.fields or []
            if (lp.dynamic_fields and frontend_allowed and conf and conf.enabled and lp.loaded and lp.manifest_compatible
                    and callable(getattr(lp.instance, "get_fields", None))):
                try:
                    refreshed = self._normalize_fields(self._plugin_fields(
                        lp.instance, key, lp.data_dir, lp.path, lp.capabilities,
                        lp.manifest_schema_version, conf.settings,
                    ), lp.manifest_schema_version)
                    if refreshed:
                        fields = refreshed
                except Exception:
                    logger.exception("Failed to refresh dynamic fields for plugin '%s'", key)
            logo_url = self._get_logo_url(key, path=lp.path)
            plugin_status = get_plugin_status(
                lp.version,
                repo_latest.get(conf_slug, ""),
                is_prerelease=bool(conf and conf.installed_version_is_prerelease),
                is_managed=bool(conf_slug and conf and conf.source_repo_id),
            )
            plugins.append(
                {
                    "key": key,
                    "name": lp.name,
                    "version": lp.version,
                    "description": lp.description,
                    "author": getattr(lp, "author", "") or "",
                    "help_url": getattr(lp, "help_url", "") or "",
                    "enabled": conf.enabled if conf else False,
                    "ever_enabled": conf.ever_enabled if conf else False,
                    "acknowledged_capabilities": conf.acknowledged_capabilities if conf else [],
                    "fields": fields,
                    "settings": (conf.settings if conf else {}),
                    "actions": lp.actions or [],
                    "capabilities": describe_capabilities(lp.capabilities or []),
                    "manifest_version": lp.manifest_schema_version,
                    "manifest_compatible": lp.manifest_compatible,
                    "frontend": public_frontend_metadata(lp, conf, plugins_enabled=frontend_allowed),
                    "missing": False,
                    "trusted": trusted,
                    "loaded": bool(lp.loaded),
                    "legacy": bool(getattr(lp, "legacy", False)),
                    "logo_url": logo_url,
                    "source_repo": conf.source_repo_id if conf else None,
                    "source_repo_name": conf.source_repo.name if conf and conf.source_repo else None,
                    "source_repo_url": conf.source_repo.registry_url if conf and conf.source_repo else None,
                    "is_official_repo": bool(conf and conf.source_repo and conf.source_repo.is_official),
                    "slug": conf_slug,
                    "is_managed": bool(conf and conf.source_repo_id),
                    "installed_version_is_prerelease": bool(
                        conf and conf.installed_version_is_prerelease
                    ),
                    "install_status": plugin_status,
                    "update_available": plugin_status == "update_available",
                    "latest_version": repo_latest.get(conf_slug, ""),
                    "deprecated": conf.deprecated if conf else False,
                }
            )

        # Then, include any DB-only configs (files missing or failed to load)
        discovered_keys = set(registry_snapshot.keys())
        for key, conf in configs.items():
            if key in discovered_keys:
                continue
            path = self.get_plugin_path(key) if not plugins_allowed() else None
            unloaded_status = unloaded_plugin_status(path)
            plugin_status = get_plugin_status(
                conf.version,
                repo_latest.get(conf.slug or "", ""),
                is_prerelease=bool(conf.installed_version_is_prerelease),
                is_managed=bool(conf.slug and conf.source_repo_id),
            )
            plugins.append(
                {
                    "key": key,
                    "name": conf.name,
                    "version": conf.version,
                    "description": conf.description,
                    "author": "",
                    "help_url": "",
                    "enabled": conf.enabled,
                    "ever_enabled": getattr(conf, "ever_enabled", False),
                    "acknowledged_capabilities": getattr(conf, "acknowledged_capabilities", []) or [],
                    "fields": [],
                    "settings": conf.settings or {},
                    "actions": [],
                    "capabilities": [],
                    "manifest_version": 0,
                    **unloaded_status,
                    "trusted": bool(conf.ever_enabled or conf.enabled),
                    "loaded": False,
                    "legacy": False,
                    "logo_url": self._get_logo_url(key),
                    "source_repo": conf.source_repo_id,
                    "source_repo_name": conf.source_repo.name if conf.source_repo else None,
                    "source_repo_url": conf.source_repo.registry_url if conf.source_repo else None,
                    "is_official_repo": bool(conf.source_repo and conf.source_repo.is_official),
                    "slug": conf.slug,
                    "is_managed": bool(conf.source_repo_id),
                    "installed_version_is_prerelease": bool(
                        conf.installed_version_is_prerelease
                    ),
                    "install_status": plugin_status,
                    "update_available": plugin_status == "update_available",
                    "latest_version": repo_latest.get(conf.slug or "", ""),
                    "deprecated": conf.deprecated,
                }
            )

        return plugins

    def get_plugin(self, key: str) -> Optional[LoadedPlugin]:
        with self._lock:
            return self._registry.get(key)

    def get_plugin_path(self, key: str) -> str:
        with self._lock:
            plugin = self._registry.get(key)
            if plugin and plugin.path:
                return plugin.path
        path = os.path.join(self.plugins_dir, key)
        for entry in sorted(os.listdir(self.plugins_dir)):
            candidate = os.path.join(self.plugins_dir, entry)
            if entry.replace(" ", "_").lower() == key and os.path.isdir(candidate):
                path = candidate
        if os.path.isdir(path):
            return path

        # A failed cleanup can remove files before its database transaction rolls back.
        with self._lock:
            candidates = {path for owner, path in self._registered_plugin_paths() if owner == key}
        if len(candidates) == 1:
            return candidates.pop()
        return path

    def update_settings(self, key: str, settings: Dict[str, Any]) -> Dict[str, Any]:
        settings = settings or {}
        lp = self.get_plugin(key)
        fields = (lp.fields if lp else None) or []
        # Ignore unknown submitted keys, but preserve existing plugin-managed
        # settings that are not represented by the native settings form.
        known_ids = {f.get("id") for f in fields if f.get("id")}
        if known_ids:
            settings = {k: v for k, v in settings.items() if k in known_ids}
        for field_def in fields:
            if field_def.get("type") == "table" and field_def.get("id") in settings:
                self._validate_table_value(field_def, settings[field_def["id"]])
            elif field_def.get("type") == "multiselect" and field_def.get("id") in settings:
                self._validate_multiselect_value(field_def, settings[field_def["id"]])

        with transaction.atomic():
            cfg = PluginConfig.objects.select_for_update().get(key=key)
            if known_ids:
                preserved = {k: v for k, v in (cfg.settings or {}).items() if k not in known_ids}
                cfg.settings = {**preserved, **settings}
            else:
                cfg.settings = settings
            cfg.save(update_fields=["settings", "updated_at"])
            return cfg.settings

    def _validate_multiselect_value(self, field_def: Dict[str, Any], value: Any) -> None:
        """Validate a submitted 'multiselect' field value against declared options."""
        field_id = field_def.get("id")
        if not isinstance(value, list):
            raise ValueError(f"Field '{field_id}' must be a list of values")
        allowed = {o.get("value") for o in field_def.get("options") or []}
        for v in value:
            if str(v) not in allowed:
                raise ValueError(
                    f"Field '{field_id}' contains invalid option '{v}'; must be one of {sorted(allowed)}"
                )

    def run_ui_request(self, key: str, command: str, params: Dict[str, Any]) -> Any:
        """Execute a page command under the same reload lock and capability context as actions."""
        if not isinstance(command, str) or not command.strip() or len(command) > 128 or not isinstance(params, dict):
            raise ValueError("Invalid plugin command")
        with protect_page_transactions():
            try:
                while True:
                    require_plugins_allowed()
                    self.discover_plugins(sync_db=False, use_cache=True, release_connections=False)
                    if not self._configs_available:
                        raise RuntimeError("Cannot refresh plugin pages while plugin configuration is unavailable")
                    with _plugin_reload_lock(self.plugins_dir, key, shared=True):
                        if not self._plugin_revision_current(key):
                            continue
                        require_plugins_allowed()
                        lp = self.get_plugin(key)
                        cfg = PluginConfig.objects.get(key=key)
                        if not (lp and lp.loaded and lp.instance and lp.manifest_compatible and cfg.enabled
                                and public_frontend_metadata(lp, cfg, plugins_enabled=True)):
                            raise PermissionError("Plugin frontend unavailable")
                        handler = getattr(lp.instance, "handle_ui_request", None)
                        if not callable(handler):
                            raise ValueError("Plugin does not support page commands")
                        context = self._build_context(lp, cfg)
                        with running_as_plugin(key, capabilities=lp.capabilities, manifest_schema_version=lp.manifest_schema_version):
                            return handler(command, params, context)
            finally:
                close_old_connections()

    def run_action(
        self,
        key: str,
        action_id: str,
        params: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        action_started = False
        try:
            while True:
                self.discover_plugins(sync_db=False, use_cache=True, release_connections=False)
                if not self._configs_available:
                    raise RuntimeError("Cannot refresh plugin actions while plugin configuration is unavailable")
                with _plugin_reload_lock(self.plugins_dir, key, shared=True):
                    if not self._plugin_revision_current(key):
                        continue
                    action_started = True
                    return self._run_action(key, action_id, params, task_id)
        finally:
            if not action_started:
                close_old_connections()

    def _run_action(
        self,
        key: str,
        action_id: str,
        params: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            lp = self.get_plugin(key)
            if not lp or not lp.instance:
                raise ValueError(f"Plugin '{key}' not found")

            cfg = PluginConfig.objects.get(key=key)
            if not cfg.enabled:
                raise PermissionError(f"Plugin '{key}' is disabled")
            params = params or {}
            if lp.manifest_schema_version >= 2 and action_id not in {
                action.get("id") for action in (lp.actions or []) if isinstance(action, dict)
            }:
                raise ValueError(f"Plugin '{key}' has no declared action '{action_id}'")

            context = self._build_context(lp, cfg, task_id=task_id)

            run_method = getattr(lp.instance, "run", None)
            if not callable(run_method):
                raise ValueError(f"Plugin '{key}' has no runnable 'run' method")

            try:
                with running_as_plugin(
                    key,
                    capabilities=lp.capabilities,
                    manifest_schema_version=lp.manifest_schema_version,
                ):
                    result = run_method(action_id, params, context)
            except Exception:
                logger.exception(f"Plugin '{key}' action '{action_id}' failed")
                raise

            if isinstance(result, dict):
                return result
            return {"status": "ok", "result": result}
        finally:
            # Return geventpool checkouts for this greenlet/thread after every action,
            # including Connect event hooks and manual UI runs.
            close_old_connections()

    def stop_plugin(
        self,
        key: str,
        reason: Optional[str] = None,
        *,
        release_leadership: bool = True,
    ) -> bool:
        try:
            # Tear down any persistent service this process leads for this
            # plugin synchronously: disable/reload must not leave a server
            # running headless under a lease the (about to be replaced or
            # disabled) instance no longer knows about, and must not wait on
            # TTL expiry for another process to notice.
            if release_leadership:
                self._release_plugin_leadership(key)

            lp = self.get_plugin(key)
            if not lp or not lp.instance:
                return False
            try:
                cfg = PluginConfig.objects.get(key=key)
            except PluginConfig.DoesNotExist:
                return False
            if not cfg.enabled:
                return False

            context = self._build_context(lp, cfg)
            if reason:
                context["reason"] = reason

            # A savepoint keeps a database error in plugin code from aborting the caller's transaction.
            savepoint = transaction.atomic if connection.in_atomic_block else contextlib.nullcontext

            stop_method = getattr(lp.instance, "stop", None)
            if callable(stop_method):
                try:
                    with savepoint():
                        with running_as_plugin(
                            key,
                            capabilities=lp.capabilities,
                            manifest_schema_version=lp.manifest_schema_version,
                        ):
                            stop_method(context)
                    return True
                except TypeError:
                    try:
                        with savepoint():
                            with running_as_plugin(
                                key,
                                capabilities=lp.capabilities,
                                manifest_schema_version=lp.manifest_schema_version,
                            ):
                                stop_method()
                        return True
                    except Exception:
                        logger.exception("Plugin '%s' stop() failed", key)
                        return False
                except Exception:
                    logger.exception("Plugin '%s' stop() failed", key)
                    return False

            run_method = getattr(lp.instance, "run", None)
            if callable(run_method):
                actions = {a.get("id") for a in (lp.actions or []) if isinstance(a, dict)}
                if "stop" in actions:
                    try:
                        with savepoint():
                            with running_as_plugin(
                                key,
                                capabilities=lp.capabilities,
                                manifest_schema_version=lp.manifest_schema_version,
                            ):
                                run_method("stop", {}, context)
                        return True
                    except Exception:
                        logger.exception("Plugin '%s' stop action failed", key)
                        return False
            return False
        finally:
            # Closing the connection inside an atomic block would abort the caller's transaction.
            if not connection.in_atomic_block:
                close_old_connections()

    def stop_all_plugins(self, reason: Optional[str] = None) -> int:
        stopped = 0
        with self._lock:
            registry_snapshot = dict(self._registry)
        for key in registry_snapshot.keys():
            if self.stop_plugin(key, reason=reason):
                stopped += 1
        return stopped

    # ------------------------------------------------------------------
    # Leader election for persistent plugin services.
    #
    # discover_plugins() instantiates every enabled plugin in every process
    # that touches the app, so a plugin starting its own server in __init__
    # collides across processes. on_leader_acquired/on_leader_lost run in
    # exactly one process cluster-wide instead, via a Redis lease mirroring
    # ProxyServer's channel-ownership pattern in apps/proxy/live_proxy/server.py
    # (try_acquire_ownership/extend_ownership/release_ownership). Plugins
    # that don't define on_leader_acquired are never touched by this.
    # ------------------------------------------------------------------

    def _leader_redis_client(self):
        try:
            from core.utils import RedisClient
            return RedisClient.get_client()
        except Exception:
            logger.warning("Leader election: Redis unavailable", exc_info=True)
            return None

    @staticmethod
    def _leader_key(plugin_key: str) -> str:
        return f"plugin:{plugin_key}:leader"

    def try_acquire_leadership(self, plugin_key: str, ttl: Optional[int] = None) -> bool:
        """Acquire a shared lease. Without Redis, no worker may claim leadership."""
        ttl = ttl or self.LEADER_LEASE_TTL
        client = self._leader_redis_client()
        if client is None:
            return False
        try:
            lock_key = self._leader_key(plugin_key)
            acquired = client.set(lock_key, self.worker_id, nx=True, ex=ttl)
            if acquired:
                return True
            return self.extend_leadership(plugin_key, ttl)
        except Exception:
            logger.warning("Leader election: acquire failed for '%s'", plugin_key, exc_info=True)
            return False

    def extend_leadership(self, plugin_key: str, ttl: Optional[int] = None) -> bool:
        """Renew this process's lease. Returns False if leadership was lost
        (another process now holds the key) so the caller can transition."""
        ttl = ttl or self.LEADER_LEASE_TTL
        client = self._leader_redis_client()
        if client is None:
            return False
        try:
            lock_key = self._leader_key(plugin_key)
            renewed = client.eval(
                """
                if redis.call('GET', KEYS[1]) == ARGV[1] then
                    return redis.call('EXPIRE', KEYS[1], ARGV[2])
                end
                return 0
                """,
                1,
                lock_key,
                self.worker_id,
                ttl,
            )
            if renewed:
                return True
            # The lease may have expired before this tick. NX makes the
            # reacquisition safe if another worker wins that race.
            return bool(client.set(lock_key, self.worker_id, nx=True, ex=ttl))
        except Exception:
            logger.warning("Leader election: renew failed for '%s'", plugin_key, exc_info=True)
            return False

    def release_leadership(self, plugin_key: str) -> None:
        client = self._leader_redis_client()
        if client is None:
            return
        try:
            lock_key = self._leader_key(plugin_key)
            client.eval(
                """
                if redis.call('GET', KEYS[1]) == ARGV[1] then
                    return redis.call('DEL', KEYS[1])
                end
                return 0
                """,
                1,
                lock_key,
                self.worker_id,
            )
        except Exception:
            logger.warning("Leader election: release failed for '%s'", plugin_key, exc_info=True)

    def _build_leadership_context(self, lp: LoadedPlugin) -> Dict[str, Any]:
        # Deliberately does not call _build_context()'s live PluginConfig
        # lookup, since the tick loop runs in every process and must not touch
        # the DB every LEADER_RENEW_INTERVAL seconds. Uses the settings
        # snapshot taken at discovery time instead (see LoadedPlugin.cached_settings).
        # report_progress is a no-op here (no task_id), since there's no active
        # task backing a persistent service's calls.
        if lp.data_dir:
            os.makedirs(lp.data_dir, exist_ok=True)
        return {
            "settings": lp.cached_settings,
            "get_settings": self._make_settings_accessor(lp),
            "data_dir": lp.data_dir,
            "code_dir": lp.path or "",
            "dispatcharr": self._plugin_filesystem_context(lp),
            "logger": logger,
            "actions": {a.get("id"): a for a in (lp.actions or [])},
            "report_progress": self._make_progress_reporter(lp.key, task_id=None),
            "dispatch_task": self._make_task_dispatcher(lp),
            "dispatch_scheduled_task": self._make_task_dispatcher(lp, trigger="schedule"),
            "dispatch_internal_task": self._make_internal_task_dispatcher(lp),
            "start_service": self._make_service_starter(lp),
        }

    def _make_service_starter(self, lp: LoadedPlugin):
        """Return the host-owned runner for this plugin's leader hook only."""
        def start_service(target, *, name=None):
            with self._lifecycle_lock(lp.key):
                with self._leadership_lock:
                    is_leader = self._leadership_state.get(lp.key) == "leader"
                if not is_leader or self.get_plugin(lp.key) is not lp:
                    raise RuntimeError(
                        f"Plugin '{lp.key}' cannot start a persistent service without leadership"
                    )
                return self._service_runner.start(lp.key, target, name=name)
        return start_service

    def _transition_to_leader(self, key: str, lp: LoadedPlugin) -> None:
        hook = getattr(lp.instance, "on_leader_acquired", None)
        if not callable(hook):
            return
        with self._leadership_lock:
            self._leadership_state[key] = "leader"
        try:
            with running_as_plugin(
                key,
                capabilities=lp.capabilities,
                manifest_schema_version=lp.manifest_schema_version,
            ):
                hook(self._build_leadership_context(lp))
        except Exception:
            self._transition_to_follower(key, lp)
            logger.exception(
                "Plugin '%s' on_leader_acquired() failed; releasing leadership so "
                "another process can take over", key,
            )
            failures = self._service_failures.get(key, 0) + 1
            self._service_failures[key] = failures
            self._service_retry_at[key] = time.monotonic() + min(300, 10 * 2 ** min(failures - 1, 5))
            self.release_leadership(key)

    def _transition_to_follower(self, key: str, lp: Optional[LoadedPlugin]) -> None:
        with self._leadership_lock:
            was_leader = self._leadership_state.get(key) == "leader"
            self._leadership_state[key] = "follower"
        self._service_runner.stop(key)
        if not was_leader:
            return
        if lp is not None and lp.instance is not None:
            hook = getattr(lp.instance, "on_leader_lost", None)
            if callable(hook):
                try:
                    with running_as_plugin(
                        key,
                        capabilities=lp.capabilities,
                        manifest_schema_version=lp.manifest_schema_version,
                    ):
                        hook(self._build_leadership_context(lp))
                except Exception:
                    logger.exception("Plugin '%s' on_leader_lost() failed", key)

    def _release_plugin_leadership(self, key: str, lp: Optional[LoadedPlugin] = None) -> None:
        """Synchronous teardown for disable/reload/removal; do not wait for
        TTL expiry. Safe to call for a plugin that was never a leader."""
        with self._lifecycle_lock(key):
            if lp is None:
                lp = self.get_plugin(key)
            try:
                self._transition_to_follower(key, lp)
            finally:
                self.release_leadership(key)

    def release_all_leaderships(self) -> None:
        """Best-effort graceful teardown on process shutdown (see
        dispatcharr/celery.py worker_shutdown hook). Not the only safety net;
        lease TTL expiry covers hard kills where this never runs."""
        with self._leadership_lock:
            keys = [k for k, v in self._leadership_state.items() if v == "leader"]
        for key in keys:
            try:
                self._release_plugin_leadership(key)
            except Exception:
                logger.exception("Failed to release leadership for '%s' on shutdown", key)
        # A partially initialized leader may have registered a service before
        # its state was recorded. Never leave it behind during graceful exit.
        self._service_runner.stop_all()

    def _leadership_tick(self) -> None:
        with self._lock:
            pre_refresh_registry = dict(self._registry)

        # An action or replacement of one plugin must not hold up unrelated
        # lease renewals. The next tick retries refresh if discovery is busy.
        if self._discovery_lock.acquire(blocking=False):
            try:
                self.discover_plugins(sync_db=False, use_cache=True, wait_for_reload=False)
            except BlockingIOError:
                pass
            except PluginRefreshError:
                logger.warning("Deferring plugin refresh; continuing unrelated lease renewals", exc_info=True)
            finally:
                self._discovery_lock.release()

        with self._lock:
            registry_snapshot = list(self._registry.items())

        live_keys = {key for key, lp in registry_snapshot if lp.instance}
        with self._leadership_lock:
            leader_keys = [k for k, v in self._leadership_state.items() if v == "leader"]
        for key in leader_keys:
            if key in live_keys:
                continue
            # Use the pre-refresh lp: a disabled/removed plugin's current
            # entry is an instance-less placeholder.
            try:
                self._transition_to_follower(key, pre_refresh_registry.get(key))
                self.release_leadership(key)
            except Exception:
                logger.exception("Leader election teardown failed for plugin '%s'", key)

        for key, lp in registry_snapshot:
            if not lp.instance:
                continue
            hook = getattr(lp.instance, "on_leader_acquired", None)
            if not callable(hook):
                continue
            if (
                manifest_version_enforces_sandbox(lp.manifest_schema_version)
                and "persistent_service" not in (lp.capabilities or [])
            ):
                if key not in self._leadership_capability_warned:
                    self._leadership_capability_warned.add(key)
                    logger.warning(
                        "Plugin '%s' uses manifest_version=%s and defines "
                        "on_leader_acquired() without declaring the persistent_service "
                        "capability; skipping leader election for it.",
                        key,
                        lp.manifest_schema_version,
                    )
                continue
            try:
                with _plugin_reload_lock(self.plugins_dir, key, shared=True, wait=False):
                    lifecycle = self._lifecycle_lock(key)
                    if not lifecycle.acquire(blocking=False):
                        continue
                    try:
                        if self.get_plugin(key) is not lp or not self._plugin_revision_current(key):
                            continue
                        self._tick_plugin_leadership(key, lp)
                    finally:
                        lifecycle.release()
            except BlockingIOError:
                continue
            except Exception:
                # One plugin's bug must not stop leadership handling for
                # every other plugin on this tick.
                logger.exception("Leader election tick failed for plugin '%s'", key)

    def _tick_plugin_leadership(self, key, lp):
        with self._leadership_lock:
            currently_leader = self._leadership_state.get(key) == "leader"
        if currently_leader:
            service_state = self._service_runner.state(key)
            if service_state:
                from .service_health import publish_service_health
                failures = self._service_failures.get(key, 0) + (service_state in ("failed", "exited"))
                publish_service_health(self._leader_redis_client(), key, self.worker_id, service_state,
                                       failures, self.LEADER_LEASE_TTL * 2)
            if service_state in ("failed", "exited"):
                failures = self._service_failures.get(key, 0) + 1
                self._service_failures[key] = failures
                self._service_retry_at[key] = time.monotonic() + min(300, 10 * 2 ** min(failures - 1, 5))
                self._release_plugin_leadership(key, lp)
                return
            if not self.extend_leadership(key):
                self._transition_to_follower(key, lp)
        elif (time.monotonic() >= self._service_retry_at.get(key, 0)
              and self._service_runner.state(key) != "stopping"):
            if self.try_acquire_leadership(key):
                self._transition_to_leader(key, lp)

    def _leadership_loop(self) -> None:
        # Genuine OS thread regardless of gevent monkey-patching (see
        # _ensure_leadership_loop_started); time.sleep() here blocks only
        # this dedicated thread, never the gevent hub or any request/task.
        while True:
            try:
                self._leadership_tick()
            except Exception:
                logger.exception("Leader election tick loop iteration failed")
            time.sleep(self.LEADER_RENEW_INTERVAL)

    def _ensure_leadership_loop_started(self) -> None:
        with self._leadership_lock:
            if self._leadership_thread_started:
                return
            self._leadership_thread_started = True

        try:
            from django.conf import settings
            if getattr(settings, "TESTING", False):
                return
        except Exception:
            pass

        # Always use a genuine OS thread, never a greenlet: if gevent has
        # monkey-patched `threading`, grab the original pre-patch Thread
        # class via gevent.monkey.get_original(). This sidesteps needing to
        # detect whether a gevent hub is actively driving this process (a
        # known-hard problem here, see core/utils.py's
        # _should_use_sync_websocket_send() docstring for the same class of
        # issue with gevent.spawn in Celery prefork workers): a real OS
        # thread runs and sleeps on its own regardless of whether anything
        # else ever yields to a gevent hub in this process.
        thread_cls = threading.Thread
        try:
            import gevent.monkey
            if gevent.monkey.is_module_patched("threading"):
                thread_cls = gevent.monkey.get_original("threading", "Thread")
        except Exception:
            pass

        thread = thread_cls(target=self._leadership_loop, daemon=True)
        thread.name = "plugin-leader-election"
        thread.start()

    def reload_plugin(self, key: str) -> bool:
        """Reload a single plugin's Python code in isolation.

        Unlike `discover_plugins(force_reload=True)`, this does not stop or
        re-import any other plugin locally. A successful reload broadcasts
        through the shared token so other worker processes converge on their
        next cached discovery.
        Explicit reloads wait for active actions and other explicit reloads.
        """
        if not plugins_allowed():
            return False
        return self._reload_plugin(key)

    def _reload_plugin(self, key: str) -> bool:
        path = self.get_plugin_path(key)
        if not os.path.isdir(path):
            return False
        self.discover_plugins(changed_keys=[key], stop_keys=[key])
        return self._configs_available and key in self._registry

    def _resolve_package_name(self, key: str) -> str:
        safe_key = self._safe_module_name(key)
        return f"_dispatcharr_plugin_{safe_key}"

    def _resolve_alias_name(self, folder_name: str, path: str) -> Optional[str]:
        if not self._is_valid_identifier(folder_name):
            return None
        if self._is_reserved_module_name(folder_name, path):
            return None
        return folder_name

    def _is_valid_identifier(self, name: str) -> bool:
        return re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name) is not None

    def _safe_module_name(self, value: str) -> str:
        safe = re.sub(r"[^0-9A-Za-z_]", "_", value)
        if not safe or safe[0].isdigit():
            safe = f"p_{safe}"
        return safe

    def _normalize_fields(self, fields: Any, manifest_version: int = 0) -> List[Dict[str, Any]]:
        if not isinstance(fields, list):
            return []
        filtered = []
        for item in fields:
            if not isinstance(item, dict):
                filtered.append(item)
                continue
            field_type = item.get("type")
            bounds = FIELD_TYPE_VERSIONS.get(field_type) if isinstance(field_type, str) else None
            if bounds and not feature_supported(bounds, manifest_version):
                logger.warning("Plugin field %r type %r is unsupported by manifest version %s (bounds: %s); ignored",
                               item.get("id"), field_type, manifest_version, bounds)
                continue
            item = item.copy()
            for attribute, bounds in FIELD_ATTRIBUTE_VERSIONS.items():
                field_types = bounds["field_types"]
                if (attribute in item and (field_types is None or (isinstance(field_type, str) and field_type in field_types))
                        and not feature_supported(bounds, manifest_version)):
                    logger.warning("Plugin field %r attribute %r is unsupported by manifest version %s (bounds: %s); ignored",
                                   item.get("id"), attribute, manifest_version, bounds)
                    del item[attribute]
            filtered.append(item)
        from .serializers import PluginFieldSerializer
        serializer = PluginFieldSerializer(data=filtered, many=True)
        if serializer.is_valid():
            return serializer.validated_data
        normalized: List[Dict[str, Any]] = []
        for item in filtered:
            item_ser = PluginFieldSerializer(data=item)
            if item_ser.is_valid():
                normalized.append(item_ser.validated_data)
            else:
                logger.warning("Invalid plugin field entry ignored: %s", item_ser.errors)
        return normalized

    def _normalize_actions(self, actions: Any) -> List[Dict[str, Any]]:
        try:
            from .serializers import PluginActionSerializer
        except Exception:
            return actions if isinstance(actions, list) else []
        if not isinstance(actions, list):
            return []
        serializer = PluginActionSerializer(data=actions, many=True)
        if serializer.is_valid():
            return serializer.validated_data
        normalized: List[Dict[str, Any]] = []
        for item in actions:
            item_ser = PluginActionSerializer(data=item)
            if item_ser.is_valid():
                normalized.append(item_ser.validated_data)
            else:
                logger.warning("Invalid plugin action entry ignored: %s", item_ser.errors)
        return normalized

    def _merge_settings_with_defaults(self, settings: Dict[str, Any], fields: List[Dict[str, Any]]) -> Dict[str, Any]:
        merged = dict(settings or {})
        for field_def in fields or []:
            field_id = field_def.get("id")
            if not field_id:
                continue
            if field_id not in merged and "default" in field_def:
                merged[field_id] = field_def.get("default")
        return merged

    def _validate_table_value(self, field_def: Dict[str, Any], value: Any) -> None:
        """Validate a submitted 'table' field value against its declared columns.

        Raises ValueError with a message naming the offending field/row/column.
        """
        field_id = field_def.get("id")
        if not isinstance(value, list):
            raise ValueError(f"Field '{field_id}' must be a list of rows")

        columns = {c.get("id"): c for c in field_def.get("columns") or []}
        type_checks = {
            "string": lambda v: isinstance(v, str),
            "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            "boolean": lambda v: isinstance(v, bool),
        }

        for i, row in enumerate(value):
            if not isinstance(row, dict):
                raise ValueError(f"Field '{field_id}' row {i} must be an object")
            for col_id, col_value in row.items():
                col = columns.get(col_id)
                if not col:
                    continue  # unknown/orphaned column key, ignored but not stripped
                col_type = col.get("type")
                if col_type == "select":
                    allowed = {o.get("value") for o in col.get("options") or []}
                    if col_value is not None and str(col_value) not in allowed:
                        raise ValueError(
                            f"Field '{field_id}' row {i} column '{col_id}' must be one of {sorted(allowed)}"
                        )
                else:
                    check = type_checks.get(col_type)
                    if check and not check(col_value):
                        raise ValueError(
                            f"Field '{field_id}' row {i} column '{col_id}' expects type '{col_type}'"
                        )

    def _build_context(
        self, lp: LoadedPlugin, cfg: PluginConfig, task_id: Optional[str] = None
    ) -> Dict[str, Any]:
        if lp.data_dir:
            os.makedirs(lp.data_dir, exist_ok=True)
        settings = self._merge_settings_with_defaults(cfg.settings or {}, lp.fields or [])
        return {
            "settings": settings,
            "data_dir": lp.data_dir,
            "code_dir": lp.path or "",
            "dispatcharr": self._plugin_filesystem_context(lp),
            "logger": logger,
            "actions": {a.get("id"): a for a in (lp.actions or [])},
            "report_progress": self._make_progress_reporter(lp.key, task_id),
            "dispatch_task": self._make_task_dispatcher(lp),
            "dispatch_internal_task": self._make_internal_task_dispatcher(lp),
        }

    def _plugin_filesystem_context(self, lp: LoadedPlugin):
        from .filesystem import make_filesystem_context

        def authorize(shared):
            current = self.get_plugin(lp.key)
            if current is not lp or not current.instance:
                raise PermissionError(f"Plugin '{lp.key}' context is no longer active")
            if shared and manifest_version_enforces_sandbox(current.manifest_schema_version) and "filesystem_write" not in (current.capabilities or []):
                raise PermissionError(f"Plugin '{lp.key}' requires the 'filesystem_write' capability")

        return make_filesystem_context(lp.data_dir, authorize)

    def _make_settings_accessor(self, lp: LoadedPlugin):
        """Read current settings on demand, including field defaults."""
        def get_settings():
            try:
                cfg = PluginConfig.objects.get(key=lp.key)
                return self._merge_settings_with_defaults(cfg.settings or {}, lp.fields or [])
            finally:
                close_old_connections()
        return get_settings

    def _make_progress_reporter(self, plugin_key: str, task_id: Optional[str]):
        """No-op when task_id is None, so plugins can call it unconditionally.

        Throttled: at most one send per PROGRESS_MIN_INTERVAL seconds, unless
        this is the completion call (percent >= 100) or percent moved by at
        least PROGRESS_MIN_PERCENT_JUMP since the last sent update; either
        of those always goes through.
        """
        state = {"last_sent_at": 0.0, "last_percent": None}

        def report_progress(percent, message=None):
            if task_id is None:
                return
            now = time.time()
            is_complete = percent is not None and percent >= 100
            jumped = (
                state["last_percent"] is None
                or percent is None
                or abs(percent - state["last_percent"]) >= self.PROGRESS_MIN_PERCENT_JUMP
            )
            if not is_complete and not jumped and (now - state["last_sent_at"]) < self.PROGRESS_MIN_INTERVAL:
                return
            state["last_sent_at"] = now
            state["last_percent"] = percent

            from core.utils import send_websocket_update
            from .task_history import record_task_progress
            send_websocket_update("updates", "update", {
                "type": "plugin_task_progress",
                "plugin": plugin_key,
                "task_id": task_id,
                "percent": percent,
                "message": message,
                "updatedAt": int(time.time() * 1000),
            })
            record_task_progress(plugin_key, task_id, percent, message)
        return report_progress

    def _make_task_dispatcher(self, lp: LoadedPlugin, *, trigger="action"):
        """Lets an action hand work off to the plugins queue at runtime,
        independent of the manifest 'async' flag.

        Manifest version 2 and later must declare the background_tasks
        capability to use this. Versions 0 and 1 remain compatible during
        the transition period.
        Manifest actions with "async": true don't need a separate check here,
        since compute_effective_capabilities() already infers background_tasks
        from those, so lp.capabilities is guaranteed to include it whenever an
        async action reaches this dispatcher via run_action(). This only
        actually blocks a plugin that calls dispatch_task() at runtime without
        declaring background_tasks (directly, or via any async action) at all.
        """
        def dispatch_task(action_id, params=None):
            if trigger == "schedule":
                with self._leadership_lock:
                    if self._leadership_state.get(lp.key) != "leader":
                        raise RuntimeError(f"Plugin '{lp.key}' no longer holds leadership")
            if (
                manifest_version_enforces_sandbox(lp.manifest_schema_version)
                and "background_tasks" not in (lp.capabilities or [])
            ):
                raise PermissionError(
                    f"Plugin '{lp.key}' uses manifest_version={lp.manifest_schema_version} "
                    "and called dispatch_task() without declaring the background_tasks "
                    "capability."
                )
            action_def = next(
                (a for a in (lp.actions or []) if isinstance(a, dict) and a.get("id") == action_id), None
            )
            if action_def is None:
                raise ValueError(
                    f"Plugin '{lp.key}' called dispatch_task() with unknown action_id "
                    f"'{action_id}'. It must match an \"id\" declared in plugin.json's "
                    "\"actions\" list."
                )
            from .tasks import dispatch_plugin_action_task
            async_result = dispatch_plugin_action_task(
                lp.key, action_id, params or {}, action_def.get("label", action_id), trigger=trigger
            )
            return async_result.id
        return dispatch_task

    def _make_internal_task_dispatcher(self, lp: LoadedPlugin):
        """Return the allowlisted first-party task dispatcher for a plugin."""
        def dispatch_internal_task(task_name, args=None, kwargs=None):
            if (
                manifest_version_enforces_sandbox(lp.manifest_schema_version)
                and "celery_dispatch" not in (lp.capabilities or [])
            ):
                raise PermissionError(
                    f"Plugin '{lp.key}' uses manifest_version={lp.manifest_schema_version} "
                    "and called dispatch_internal_task() without declaring the "
                    "celery_dispatch capability."
                )
            from .internal_tasks import dispatch_plugin_task
            return dispatch_plugin_task(task_name, args=args, kwargs=kwargs).id
        return dispatch_internal_task

    def _read_manifest(self, path: str) -> tuple[Optional[Dict[str, Any]], bool]:
        return read_plugin_manifest(path)

    def _get_logo_url(self, key: str, *, path: Optional[str] = None) -> Optional[str]:
        logo_path = os.path.join(self.plugins_dir, key, "logo.png")
        if path:
            logo_path = os.path.join(path, "logo.png")
        try:
            if os.path.isfile(logo_path):
                return f"/api/plugins/plugins/{key}/logo/"
        except Exception:
            return None
        return None

    def _ensure_namespace_package(self, package_name: str, path: str, *, alias: Optional[str] = None) -> None:
        existing = sys.modules.get(package_name)
        if existing and getattr(existing, "__path__", None):
            return
        pkg = types.ModuleType(package_name)
        pkg.__path__ = [path]
        pkg.__package__ = package_name
        sys.modules[package_name] = pkg
        self._register_alias_module(alias, pkg, path)

    def _register_alias_module(
        self,
        alias_name: Optional[str],
        module: Any,
        path: str,
        *,
        force: bool = False,
    ) -> None:
        if not alias_name:
            return
        if self._is_reserved_module_name(alias_name, path):
            return
        if alias_name in sys.modules:
            if not force:
                return
            self._unload_alias(alias_name)
        sys.modules[alias_name] = module

    def _is_reserved_module_name(self, name: str, path: str) -> bool:
        if name in sys.builtin_module_names:
            return True
        if hasattr(sys, "stdlib_module_names") and name in sys.stdlib_module_names:
            return True
        existing = sys.modules.get(name)
        if existing:
            origin = getattr(existing, "__file__", None)
            if origin is None:
                return True
            try:
                if not os.path.abspath(origin).startswith(os.path.abspath(path)):
                    return True
            except Exception:
                return True
        try:
            spec = importlib.util.find_spec(name)
        except Exception:
            spec = None
        if spec:
            if spec.origin is None:
                return True
            try:
                if not os.path.abspath(spec.origin).startswith(os.path.abspath(path)):
                    return True
            except Exception:
                return True
        return False

    def _load_module_from_path(
        self,
        module_name: str,
        path: str,
        *,
        is_package: bool,
        plugin_key: str,
        plugin_path: str,
        storage_key: str,
        capabilities: Sequence[str],
        manifest_schema_version: int,
    ) -> Any:
        importlib.invalidate_caches()
        spec = importlib.util.spec_from_file_location(
            module_name,
            path,
            submodule_search_locations=[os.path.dirname(path)] if is_package else None,
            loader=_PluginSourceLoader(module_name, path),
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load spec for {module_name} from {path}")
        module = importlib.util.module_from_spec(spec)
        module.__builtins__ = plugin_builtins(plugin_key, plugin_path, storage_key)
        sys.modules[module_name] = module
        with running_as_plugin(
            plugin_key,
            capabilities=capabilities,
            manifest_schema_version=manifest_schema_version,
        ):
            spec.loader.exec_module(module)
        return module

    def _get_reload_token(self) -> float:
        try:
            return os.path.getmtime(self._reload_token_path)
        except FileNotFoundError:
            return 0.0
        except Exception:
            return 0.0

    def _lifecycle_lock(self, key):
        with self._lock:
            return self._lifecycle_locks.setdefault(key, threading.RLock())

    def _plugin_revision_current(self, key):
        state = self._read_reload_state()
        previous = self._applied_reload_state
        if state is None or previous is None:
            return state == previous
        return (state["epoch"] == previous["epoch"]
                and state["plugins"].get(key) == previous["plugins"].get(key))

    def _read_reload_state(self):
        try:
            with open(self._reload_state_path, encoding="utf-8") as source:
                state = json.load(source)
            if (not isinstance(state, dict) or state.get("version") != 1
                    or not isinstance(state.get("epoch"), str)
                    or not isinstance(state.get("plugins"), dict)
                    or not all(isinstance(key, str) and isinstance(value, str)
                               for key, value in state["plugins"].items())):
                raise ValueError("invalid plugin reload state")
            return state
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logger.warning("Cannot read plugin revisions; using full discovery", exc_info=True)
            return None

    def _touch_reload_token(self, *, keys=None) -> None:
        """Publish revisions atomically. None means an intentional reload-all.

        The writer lock is permanent, like per-plugin locks. Only the state
        file is replaced. A revision map prevents concurrent or missed changes
        from being hidden by a last-writer notification.
        """
        if keys is None or self._read_reload_state() is None:
            with self._lock:
                affected = set(self._registry)
            affected.update(normalize_plugin_key(entry) for entry in os.listdir(self.plugins_dir)
                            if not entry.startswith((".", "_"))
                            and os.path.isdir(os.path.join(self.plugins_dir, entry)))
        else:
            affected = set(keys)
        with contextlib.ExitStack() as locks:
            for key in sorted(affected):
                locks.enter_context(_plugin_reload_lock(self.plugins_dir, key))
            locks.enter_context(_plugin_reload_lock(self.plugins_dir, "state", namespace="plugin-revisions"))
            try:
                self._write_reload_state(keys)
            except OSError as exc:
                raise PluginRefreshError(
                    "Cannot publish plugin revisions. Web and Celery processes must "
                    "have write access to the shared plugin directory."
                ) from exc

    def _write_reload_state(self, keys):
        state = self._read_reload_state() or {
            "version": 1, "epoch": uuid.uuid4().hex, "plugins": {},
        }
        if keys is None:
            state["epoch"] = uuid.uuid4().hex
        else:
            for key in keys:
                state["plugins"][key] = uuid.uuid4().hex
        fd, path = tempfile.mkstemp(prefix=".reload-state-", dir=self.plugins_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(state, output)
                output.flush()
                os.fsync(output.fileno())
                os.fchmod(output.fileno(), 0o644)
            os.replace(path, self._reload_state_path)
        finally:
            if os.path.exists(path):
                os.unlink(path)
        # The token is a compatibility notification, not the revision store.
        try:
            with open(self._reload_token_path, "a", encoding="utf-8"):
                pass
            os.utime(self._reload_token_path, None)
        except OSError:
            logger.warning("Cannot touch plugin notification token; revisions were published", exc_info=True)

    def _unload_package(self, package_name: str) -> None:
        if not package_name:
            return
        for name in list(sys.modules.keys()):
            if name == package_name or name.startswith(f"{package_name}."):
                sys.modules.pop(name, None)

    def _unload_alias(self, alias_name: str) -> None:
        if not alias_name:
            return
        for name in list(sys.modules.keys()):
            if name == alias_name or name.startswith(f"{alias_name}."):
                sys.modules.pop(name, None)

    def _unload_path_modules(self, path: str) -> None:
        if not path:
            return
        root = os.path.abspath(path)
        for name, module in sorted(sys.modules.items(), reverse=True):
            if not module:
                continue
            mod_path = getattr(module, "__file__", None)
            if mod_path:
                try:
                    abs_path = os.path.abspath(mod_path)
                    if abs_path == root or abs_path.startswith(f"{root}{os.sep}"):
                        sys.modules.pop(name, None)
                        continue
                except Exception:
                    pass
            try:
                mod_paths = getattr(module, "__path__", None)
                if mod_paths is not None:
                    for pkg_path in mod_paths:
                        abs_pkg = os.path.abspath(pkg_path)
                        if abs_pkg == root or abs_pkg.startswith(f"{root}{os.sep}"):
                            sys.modules.pop(name, None)
                            break
            except Exception:
                continue


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=PluginManager._after_fork_child)
