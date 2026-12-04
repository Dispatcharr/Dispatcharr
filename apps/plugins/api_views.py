import hashlib
import logging
import json
import re
import errno
import contextlib
import fcntl
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.parsers import BaseParser
from rest_framework.exceptions import ParseError
from rest_framework import status, serializers
from drf_spectacular.utils import extend_schema, inline_serializer
from django.core.cache import cache
from django.db import transaction
from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.http import FileResponse
from django.utils import timezone
import os
import zipfile
import shutil
import tempfile
import stat
import requests as http_requests
from urllib.parse import urlparse
from apps.accounts.permissions import IsAdmin, permissions_for_method
from core.http_security import get_with_validated_redirects
from core.image_proxy import IgnoreClientContentNegotiation
from core.utils import (
    ACCEPT_JSON,
    ACCEPT_ZIP,
    build_absolute_uri_with_port,
    dispatcharr_http_headers,
    safe_upload_path,
)
from dispatcharr.utils import network_access_allowed
from dispatcharr.safe_mode import plugins_allowed

from .capabilities import (
    app_version_meets_maximum,
    app_version_meets_minimum,
    compute_effective_capabilities,
    describe_capabilities,
    manifest_supported,
    parse_manifest_version,
)
from .loader import PluginManager, PluginRefreshError, normalize_frontend
from .keys import normalize_plugin_key
from .models import PluginConfig, PluginRepo
from .serializers import PluginRepoSerializer
from .sandbox import stable_plugin_data_path
from .version_utils import compare_versions, get_plugin_status
from version import __timestamp__, __version__

logger = logging.getLogger(__name__)


MAX_PLUGIN_IMPORT_FILES = getattr(settings, "DISPATCHARR_PLUGIN_IMPORT_MAX_FILES", 2000)
MAX_PLUGIN_IMPORT_BYTES = getattr(settings, "DISPATCHARR_PLUGIN_IMPORT_MAX_BYTES", 200 * 1024 * 1024)
MAX_PLUGIN_IMPORT_FILE_BYTES = getattr(settings, "DISPATCHARR_PLUGIN_IMPORT_MAX_FILE_BYTES", 200 * 1024 * 1024)
MAX_PLUGIN_MANIFEST_BYTES = 1024 * 1024

# Plugin "file" settings field uploads: deliberately far below the plugin-zip-import
# ceilings above, since this is meant for small config/cert/image files, not binaries.
# A plugin's own declared `max_size` can only lower these, never raise them.
PLUGIN_FILE_UPLOAD_ALLOWED_EXTENSIONS = getattr(
    settings,
    "DISPATCHARR_PLUGIN_FILE_UPLOAD_ALLOWED_EXTENSIONS",
    {
        ".ini", ".json", ".csv", ".txt", ".yaml", ".yml", ".xml", ".conf", ".cfg",
        ".pem", ".crt", ".key",
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    },
)
PLUGIN_FILE_UPLOAD_DEFAULT_MAX_BYTES = getattr(settings, "DISPATCHARR_PLUGIN_FILE_UPLOAD_DEFAULT_MAX_BYTES", 2 * 1024 * 1024)
PLUGIN_FILE_UPLOAD_HARD_MAX_BYTES = getattr(settings, "DISPATCHARR_PLUGIN_FILE_UPLOAD_HARD_MAX_BYTES", 10 * 1024 * 1024)


def _parse_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "y", "on"):
            return True
        if normalized in ("false", "0", "no", "n", "off"):
            return False
    return None


def _sanitize_plugin_key(value: str) -> str:
    base = normalize_plugin_key(value)
    base = re.sub(r"[^a-z0-9_-]", "_", base)
    base = base.strip("._-")
    return base or "plugin"


def _upload_directory(plugins_dir, key, storage_key, field_id):
    data_dir = stable_plugin_data_path(key, os.path.join(plugins_dir, key), storage_key)
    root = os.path.abspath(plugins_dir)
    dest = os.path.join(data_dir, "_uploads", _sanitize_plugin_key(field_id))
    current = root
    for part in os.path.relpath(dest, root).split(os.sep):
        if part in ("..", "."):
            raise ValueError("Invalid upload directory")
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ValueError("Symlinks are not allowed in upload directories")
    return dest


def _create_plugin_import_dir(plugins_dir):
    staging_dir = os.path.join(plugins_dir, ".staging")
    try:
        os.makedirs(staging_dir, exist_ok=True)
        return tempfile.mkdtemp(prefix="plugin_import_", dir=staging_dir)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM):
            raise
        logger.warning(
            "Cannot use plugin staging directory %s; falling back to the system temporary directory",
            staging_dir,
        )
        return tempfile.mkdtemp(prefix="plugin_import_")


@contextlib.contextmanager
def _plugin_mutation_lock(plugins_dir: str):
    """Cooperatively serialize managed repository filesystem changes."""
    os.makedirs(plugins_dir, exist_ok=True)
    lock_path = os.path.join(plugins_dir, ".plugin-mutation.lock")
    with open(lock_path, "a", encoding="utf-8") as lock_file:
        while True:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                from gevent import sleep

                sleep(0.01)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _effective_capabilities_from_zip(zip_file):
    """Read the candidate plugin manifest without modifying the installed plugin."""
    try:
        with zipfile.ZipFile(zip_file) as zf:
            candidates = []
            for member in zf.infolist():
                if member.is_dir():
                    continue
                normalized = os.path.normpath(member.filename)
                if normalized.startswith("..") or os.path.isabs(normalized):
                    continue
                basename = os.path.basename(normalized)
                if basename in ("plugin.py", "__init__.py"):
                    directory = os.path.dirname(normalized)
                    depth = max(1, len(directory.split(os.sep))) if directory else 1
                    candidates.append((0 if basename == "plugin.py" else 1, depth, directory))
            if not candidates:
                return []

            candidates.sort()
            directory = candidates[0][2]
            manifest_name = os.path.join(directory, "plugin.json") if directory else "plugin.json"
            # Extraction normalizes member names and the last duplicate wins.
            # Preview exactly the manifest that extraction will install.
            manifest_member = next((
                member for member in reversed(zf.infolist())
                if not member.is_dir() and os.path.normpath(member.filename) == manifest_name
            ), None)
            if manifest_member is None or manifest_member.file_size > MAX_PLUGIN_MANIFEST_BYTES:
                return []
            try:
                manifest = json.loads(zf.read(manifest_member))
            except (KeyError, json.JSONDecodeError, UnicodeDecodeError):
                return []
            return compute_effective_capabilities(manifest) if isinstance(manifest, dict) else []
    except zipfile.BadZipFile:
        return []
    finally:
        zip_file.seek(0)


def _plugin_key_from_zip(zip_file, file_name):
    """Determine the import key using the same candidate rule as installation."""
    try:
        with zipfile.ZipFile(zip_file) as zf:
            candidates = []
            for member in zf.infolist():
                if member.is_dir():
                    continue
                normalized = os.path.normpath(member.filename)
                if normalized.startswith("..") or os.path.isabs(normalized):
                    continue
                basename = os.path.basename(normalized)
                if basename in {"plugin.py", "__init__.py"}:
                    directory = os.path.dirname(normalized)
                    depth = max(1, len(directory.split(os.sep))) if directory else 1
                    candidates.append((0 if basename == "plugin.py" else 1, depth, directory))
            if not candidates:
                return None
            candidates.sort()
            directory = candidates[0][2]
            key = os.path.basename(directory.rstrip(os.sep)) if directory else os.path.splitext(file_name)[0]
            return _sanitize_plugin_key(key)[:128]
    except zipfile.BadZipFile:
        return None
    finally:
        zip_file.seek(0)


def _absolutize_logo_url(request, url: str | None) -> str | None:
    if not url or not request:
        return url
    parsed = urlparse(url)
    if parsed.scheme:
        return url
    return build_absolute_uri_with_port(request, url)


class PluginAuthMixin:
    """Mixin that routes permission resolution through permissions_for_method,
    failing closed to IsAdmin for any method not explicitly listed."""

    def get_permissions(self):
        return permissions_for_method(self.request)

    def handle_exception(self, exc):
        if isinstance(exc, PluginRefreshError):
            logger.warning("Plugin refresh unavailable: %s", exc)
            return Response({"success": False, "error": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return super().handle_exception(exc)


class PluginFrontendSourceAPIView(APIView):
    """Serve source from the declared UI directory to authorized admins."""

    permission_classes = [IsAdmin]
    max_source_bytes = 512 * 1024

    def get(self, request, key):
        if not plugins_allowed():
            return Response({"error": "Plugin frontend unavailable"}, status=status.HTTP_404_NOT_FOUND)
        key = normalize_plugin_key(key)
        cfg = PluginConfig.objects.filter(key=key, enabled=True).first()
        if not cfg or "plugin_frontend" not in (cfg.acknowledged_capabilities or []):
            return Response({"error": "Plugin frontend unavailable"}, status=status.HTTP_404_NOT_FOUND)
        manager = PluginManager.get()
        manager.discover_plugins(sync_db=False, use_cache=True)
        plugin = manager.get_plugin(key)
        if not plugin or not plugin.loaded or not plugin.manifest_compatible or not plugin.path:
            return Response({"error": "Plugin frontend unavailable"}, status=status.HTTP_404_NOT_FOUND)

        try:
            # Keep the manifest and source rooted at the same opened plugin
            # directory even if an update swaps the installed directory.
            directory = os.open(plugin.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                root_stat = os.fstat(directory)
                revision = f"{root_stat.st_dev:x}-{root_stat.st_ino:x}-{root_stat.st_mtime_ns:x}"
                requested_revision = request.query_params.get("revision")
                if requested_revision and requested_revision != revision:
                    return Response({"error": "Plugin frontend changed; reload the page"}, status=status.HTTP_409_CONFLICT)
                manifest_fd = os.open("plugin.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(manifest_fd, "rb") as manifest_file:
                    if not stat.S_ISREG(os.fstat(manifest_file.fileno()).st_mode):
                        raise ValueError("Invalid manifest")
                    manifest_bytes = manifest_file.read(MAX_PLUGIN_MANIFEST_BYTES + 1)
                if len(manifest_bytes) > MAX_PLUGIN_MANIFEST_BYTES:
                    raise ValueError("Manifest too large")
                manifest = json.loads(manifest_bytes)
                frontend = (normalize_frontend(manifest, parse_manifest_version(manifest))
                            if isinstance(manifest, dict) and manifest_supported(manifest, __version__, is_dev_build=__timestamp__ is not None)
                            else None)
                if not frontend:
                    raise ValueError("Invalid frontend manifest")
                entry_parts = frontend["entry"].split("/")
                module = request.query_params.get("module")
                if module is not None:
                    parts = module.split("/")
                    if (not requested_revision or not module or len(module) > 255 or "\\" in module or "\x00" in module
                            or any(part in ("", ".", "..") for part in parts)
                            or not module.endswith((".jsx", ".js"))):
                        raise ValueError("Invalid module path")
                    parts = entry_parts[:-1] + parts
                else:
                    parts = entry_parts
                # openat with O_NOFOLLOW on every component closes symlink races.
                for part in parts[:-1]:
                    next_directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                    os.close(directory)
                    directory = next_directory
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as source:
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        raise ValueError("Not a regular file")
                    content = source.read(self.max_source_bytes + 1)
            finally:
                os.close(directory)
            if len(content) > self.max_source_bytes:
                raise ValueError("Frontend source is too large")
            text = content.decode("utf-8")
        except (OSError, ValueError):
            return Response({"error": "Plugin frontend source unavailable"}, status=status.HTTP_404_NOT_FOUND)
        response = Response({"source": text, "entry": entry_parts[-1], "revision": revision})
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class PluginsListAPIView(PluginAuthMixin, APIView):
    def get(self, request):
        pm = PluginManager.get()
        # Prefer cached registry; reload explicitly via the reload endpoint
        pm.discover_plugins(sync_db=False, use_cache=True)
        plugins = pm.list_plugins()
        is_admin = IsAdmin().has_permission(request, self)
        for plugin in plugins:
            if not is_admin:
                plugin.pop("settings", None)
            plugin["logo_url"] = _absolutize_logo_url(request, plugin.get("logo_url"))
        return Response({"plugins": plugins})


class PluginReloadAPIView(PluginAuthMixin, APIView):
    def post(self, request):
        pm = PluginManager.get()
        pm.discover_plugins(force_reload=True, stop_keys=tuple(pm._registry))
        return Response({"success": True, "count": len(pm._registry)})


class PluginSingleReloadAPIView(PluginAuthMixin, APIView):
    """Reload one plugin's Python code without stopping or re-importing any others."""

    @extend_schema(
        description="Reload a single plugin's Python code in isolation. Other workers reload it on their next plugin use.",
        request=None,
        responses={200: inline_serializer(name="PluginSingleReloadResponse", fields={"success": serializers.BooleanField()})},
    )
    def post(self, request, key):
        key = normalize_plugin_key(key)
        pm = PluginManager.get()
        ok = pm.reload_plugin(key)
        if not ok:
            return Response({"success": False, "error": "Plugin could not be reloaded"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"success": True})


def _install_plugin_from_zip(
    zip_file,
    plugins_dir,
    *,
    file_name="plugin.zip",
    allow_overwrite_key=None,
    install_key=None,
    allow_overwrite=False,
):
    """Extract and install a plugin from a zip file-like object.

    Args:
        zip_file: File-like object containing the zip.
        plugins_dir: Path to the plugins directory.
        file_name: Name hint for deriving plugin key when the zip has flat contents.
        allow_overwrite_key: If set, allow overwriting this specific plugin directory.
        install_key: Existing plugin key to retain when installing a managed update.
        allow_overwrite: If True, allow overwriting any existing plugin with the same key.

    Returns:
        dict with "success" bool, and either "plugin_key" on success or "error" on failure.
    """
    try:
        zf = zipfile.ZipFile(zip_file)
    except zipfile.BadZipFile:
        return {"success": False, "error": "Invalid zip file"}

    tmp_root = _create_plugin_import_dir(plugins_dir)
    try:
        file_members = [m for m in zf.infolist() if not m.is_dir()]
        if not file_members:
            return {"success": False, "error": "Archive is empty"}
        if len(file_members) > MAX_PLUGIN_IMPORT_FILES:
            return {"success": False, "error": "Archive has too many files"}

        total_size = 0
        for member in file_members:
            total_size += member.file_size
            if os.path.basename(os.path.normpath(member.filename)) == "plugin.json" and member.file_size > MAX_PLUGIN_MANIFEST_BYTES:
                return {"success": False, "error": "Plugin manifest is too large"}
            if member.file_size > MAX_PLUGIN_IMPORT_FILE_BYTES:
                return {"success": False, "error": "Archive contains a file that is too large"}
        if total_size > MAX_PLUGIN_IMPORT_BYTES:
            return {"success": False, "error": "Archive is too large"}

        for member in file_members:
            name = member.filename
            if not name or name.endswith("/"):
                continue
            norm = os.path.normpath(name)
            if norm.startswith("..") or os.path.isabs(norm):
                return {"success": False, "error": "Unsafe path in archive"}
            dest_path = os.path.join(tmp_root, norm)
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with zf.open(member, "r") as src, open(dest_path, "wb") as dst:
                shutil.copyfileobj(src, dst)

        # Single walk: find candidate plugin dirs AND logo.png simultaneously
        candidates = []
        logo_candidates_raw = []
        for dirpath, dirnames, filenames in os.walk(tmp_root):
            depth = len(os.path.relpath(dirpath, tmp_root).split(os.sep))
            has_pluginpy = "plugin.py" in filenames
            has_init = "__init__.py" in filenames
            if has_pluginpy or has_init:
                candidates.append((0 if has_pluginpy else 1, depth, dirpath))
            for filename in filenames:
                if filename.lower() == "logo.png":
                    logo_candidates_raw.append((depth, os.path.join(dirpath, filename)))
        if not candidates:
            return {"success": False, "error": "Invalid plugin: missing plugin.py or package __init__.py"}

        candidates.sort()
        chosen = candidates[0][2]

        # Determine plugin key
        base_name = os.path.splitext(file_name)[0]
        plugin_key = os.path.basename(chosen.rstrip(os.sep))
        if chosen.rstrip(os.sep) == tmp_root.rstrip(os.sep):
            plugin_key = base_name
        plugin_key = _sanitize_plugin_key(plugin_key)
        if len(plugin_key) > 128:
            plugin_key = plugin_key[:128]
        if install_key:
            plugin_key = install_key

        # Extract logo (prefer one inside the chosen plugin dir, then shallowest)
        logo_bytes = None
        try:
            chosen_abs = os.path.abspath(chosen)
            logo_candidates = []
            for depth, full_path in logo_candidates_raw:
                full_abs = os.path.abspath(full_path)
                try:
                    in_chosen = os.path.commonpath([chosen_abs, full_abs]) == chosen_abs
                except Exception:
                    in_chosen = False
                logo_candidates.append((0 if in_chosen else 1, depth, full_path))
            if logo_candidates:
                logo_candidates.sort()
                with open(logo_candidates[0][2], "rb") as fh:
                    logo_bytes = fh.read()
        except Exception:
            logo_bytes = None

        final_dir = os.path.join(plugins_dir, plugin_key)
        should_overwrite = (allow_overwrite_key and plugin_key == allow_overwrite_key) or allow_overwrite
        if os.path.exists(final_dir):
            if should_overwrite:
                # Atomic swap: rename old to backup, move new in, delete backup
                backup_dir = final_dir + ".__backup__"
                try:
                    if os.path.exists(backup_dir):
                        shutil.rmtree(backup_dir)
                    os.rename(final_dir, backup_dir)
                except Exception as e:
                    return {"success": False, "error": f"Failed to back up existing plugin: {e}"}
                try:
                    if chosen.rstrip(os.sep) == tmp_root.rstrip(os.sep):
                        os.makedirs(final_dir, exist_ok=True)
                        for item in os.listdir(tmp_root):
                            shutil.move(os.path.join(tmp_root, item), os.path.join(final_dir, item))
                    else:
                        shutil.move(chosen, final_dir)
                    if logo_bytes:
                        try:
                            with open(os.path.join(final_dir, "logo.png"), "wb") as fh:
                                fh.write(logo_bytes)
                        except Exception:
                            pass
                    # Success - remove backup
                    shutil.rmtree(backup_dir, ignore_errors=True)
                    return {"success": True, "plugin_key": plugin_key}
                except Exception as e:
                    # Rollback: restore backup
                    logger.exception("Failed to install updated plugin; rolling back")
                    shutil.rmtree(final_dir, ignore_errors=True)
                    try:
                        os.rename(backup_dir, final_dir)
                    except Exception:
                        logger.exception("Failed to rollback plugin backup")
                    return {"success": False, "error": f"Failed to install updated plugin: {e}"}
            elif os.path.exists(os.path.join(final_dir, "plugin.py")) or os.path.exists(os.path.join(final_dir, "__init__.py")):
                return {"success": False, "error": f"Plugin '{plugin_key}' already exists"}
            else:
                try:
                    shutil.rmtree(final_dir)
                except Exception:
                    pass

        # Move plugin files into final location
        if chosen.rstrip(os.sep) == tmp_root.rstrip(os.sep):
            os.makedirs(final_dir, exist_ok=True)
            for item in os.listdir(tmp_root):
                shutil.move(os.path.join(tmp_root, item), os.path.join(final_dir, item))
        else:
            shutil.move(chosen, final_dir)

        if logo_bytes:
            try:
                with open(os.path.join(final_dir, "logo.png"), "wb") as fh:
                    fh.write(logo_bytes)
            except Exception:
                pass

        return {"success": True, "plugin_key": plugin_key}
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _managed_install_target(tmp_file, repo, slug):
    """Resolve both the overwrite permission and the config the archive will use."""
    managed_configs = list(
        PluginConfig.objects.filter(source_repo=repo, slug=slug).order_by("id")
    )
    existing_cfg = managed_configs[0] if managed_configs else None
    plugin_key = _sanitize_plugin_key(slug)
    if len(plugin_key) > 128:
        plugin_key = plugin_key[:128]
    if not existing_cfg:
        existing_cfg = PluginConfig.objects.filter(key=plugin_key).first()
    if not existing_cfg:
        dash_key = plugin_key.replace("_", "-")
        if dash_key != plugin_key:
            existing_cfg = PluginConfig.objects.filter(key=dash_key).first()
    if not existing_cfg:
        underscore_key = plugin_key.replace("-", "_")
        if underscore_key != plugin_key:
            existing_cfg = PluginConfig.objects.filter(key=underscore_key).first()

    actual_key = existing_cfg.key if managed_configs else _plugin_key_from_zip(tmp_file, f"{slug}.zip")
    target_cfg = PluginConfig.objects.filter(key=actual_key).first() if actual_key else None
    return managed_configs, existing_cfg, target_cfg


def _finish_managed_plugin_install(pm, tmp_file, repo, slug, version, is_prerelease,
                                   managed_configs, existing_cfg, approved_capabilities):
    """Apply a downloaded managed release while holding the mutation lock."""

    result = _install_plugin_from_zip(
        tmp_file,
        pm.plugins_dir,
        file_name=f"{slug}.zip",
        allow_overwrite_key=existing_cfg.key if existing_cfg else None,
        install_key=existing_cfg.key if managed_configs else None,
    )
    if not result["success"]:
        return Response(
            {"success": False, "error": result["error"]},
            status=status.HTTP_400_BAD_REQUEST,
        )

    actual_key = result["plugin_key"]
    if len(managed_configs) > 1:
        try:
            with transaction.atomic():
                configs = list(PluginConfig.objects.select_for_update().filter(
                    pk__in=[cfg.pk for cfg in managed_configs],
                    source_repo=repo, slug=slug,
                ).order_by("pk"))
                retained = next(cfg for cfg in configs if cfg.pk == existing_cfg.pk)
                owned_tasks = set(retained.owned_tasks or [])
                suspended = set(retained.suspended_schedules or [])
                for stale_cfg in configs:
                    if stale_cfg.pk == retained.pk:
                        continue
                    if not retained.enabled:
                        pm.suspend_schedules(stale_cfg)
                    stale_dir = os.path.join(pm.plugins_dir, stale_cfg.key)
                    try:
                        shutil.rmtree(stale_dir)
                    except FileNotFoundError:
                        pass
                    owned_tasks.update(stale_cfg.owned_tasks or [])
                    suspended.update(stale_cfg.suspended_schedules or [])
                    stale_cfg.delete()
                    transaction.on_commit(
                        lambda path=stale_dir: pm._unregister_tasks_from_path(path)
                    )
                retained.owned_tasks = sorted(owned_tasks)
                retained.suspended_schedules = sorted(suspended)
                retained.save(update_fields=[
                    "owned_tasks", "suspended_schedules", "updated_at",
                ])
                if not retained.enabled:
                    pm.suspend_schedules(retained)
        except Exception as e:
            logger.exception("Failed to consolidate managed plugin '%s'", slug)
            return Response(
                {"success": False, "error": f"Failed to remove stale plugin: {e}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    is_deprecated = False
    manifest_data = repo.cached_manifest or {}
    manifest_inner = manifest_data.get("manifest", manifest_data)
    for repo_plugin in manifest_inner.get("plugins", []):
        if repo_plugin.get("slug") == slug:
            is_deprecated = bool(repo_plugin.get("deprecated", False))
            break

    cfg, created = PluginConfig.objects.get_or_create(
        key=actual_key,
        defaults={
            "name": slug,
            "version": version,
            "slug": slug,
            "source_repo": repo,
            "installed_version_is_prerelease": is_prerelease,
            "deprecated": is_deprecated,
        },
    )
    if not created:
        cfg.version = version
        cfg.slug = slug
        cfg.source_repo = repo
        cfg.installed_version_is_prerelease = is_prerelease
        cfg.deprecated = is_deprecated
        cfg.save(update_fields=["version", "slug", "source_repo", "installed_version_is_prerelease", "deprecated", "updated_at"])

    if approved_capabilities:
        cfg.acknowledged_capabilities = sorted(
            set(cfg.acknowledged_capabilities or []) | set(approved_capabilities)
        )
        cfg.save(update_fields=["acknowledged_capabilities", "updated_at"])

    pm.discover_plugins(changed_keys=sorted({actual_key} | {cfg.key for cfg in managed_configs}))
    try:
        plugin_entry = next(
            (plugin for plugin in pm.list_plugins() if plugin.get("key") == actual_key),
            None,
        )
    except Exception:
        plugin_entry = None
    return Response(
        {
            "success": True,
            "plugin": plugin_entry or {"key": actual_key, "slug": slug, "version": version},
        },
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


def _save_fetched_manifest_to_repo(repo, data, verified):
    """Validate and persist a freshly-fetched manifest onto a PluginRepo.

    Validates that 'registry_name' is present and not official-sounding (for
    non-official repos).  On success, updates repo fields and saves to DB.

    Returns an error string if validation fails, or None on success.
    Does *not* call _unmanage_dropped_slugs — caller does that when needed.
    """
    manifest_inner = data.get("manifest", data)
    registry_name = (manifest_inner.get("registry_name") or "").strip()
    if not registry_name:
        return "Manifest is missing a 'registry_name'. The repo maintainer must set this field."
    if not repo.is_official and _is_official_sounding(registry_name):
        return f"The registry name '{registry_name}' is not allowed because it may be confused with an official repo."
    repo.cached_manifest = data
    repo.last_fetched = timezone.now()
    repo.last_fetch_status = "200"
    repo.name = registry_name
    repo.signature_verified = verified
    repo.save(update_fields=["name", "cached_manifest", "signature_verified", "last_fetched", "last_fetch_status", "updated_at"])
    try:
        from .manifest_messages import reconcile_official_messages
        reconcile_official_messages(repo)
    except Exception:
        logger.exception("Could not reconcile official manifest messages")
    return None


def _refresh_plugin_repo_manifest(repo):
    """Fetch and persist a repo root manifest, invalidating plugin details.

    The page-level and plugin-detail update checks share this exact root
    manifest refresh. Detail callers then fetch their selected plugin manifest
    after its cache entry has been invalidated here.
    """
    key_text = repo.public_key if not repo.is_official else None
    data, verified = _fetch_manifest(repo.url, public_key_text=key_text)
    err = _save_fetched_manifest_to_repo(repo, data, verified)
    if err:
        return err
    _unmanage_dropped_slugs(repo, data)
    _invalidate_plugin_detail_cache(repo.id, data)
    return None


def _resolve_manifest_base_urls(manifest: dict) -> tuple[str, str]:
    """Return (download_base_url, metadata_base_url) from a manifest dict.

    Both fields fall back to root_url when not set. All base URL fields are
    optional; callers must guard against empty strings before building URLs.
    """
    root_url = manifest.get("root_url", "").rstrip("/")
    download_base_url = manifest.get("download_base_url", "").rstrip("/") or root_url
    metadata_base_url = manifest.get("metadata_base_url", "").rstrip("/") or root_url
    return download_base_url, metadata_base_url


def _invalidate_plugin_detail_cache(repo_id, manifest_data):
    manifest = manifest_data.get("manifest", manifest_data)
    _, metadata_base_url = _resolve_manifest_base_urls(manifest)
    keys = []
    for p in manifest.get("plugins", []):
        url = p.get("manifest_url", "")
        if not url:
            continue
        if metadata_base_url and not url.startswith(("http://", "https://")):
            url = f"{metadata_base_url}/{url}"
        keys.append(f"plugin_detail:{repo_id}:{hashlib.md5(url.encode()).hexdigest()}")
    if keys:
        cache.delete_many(keys)


def _declared_plugin_manifest_urls(repo):
    manifest_data = repo.cached_manifest or {}
    manifest = manifest_data.get("manifest", manifest_data)
    if not isinstance(manifest, dict):
        return set()
    _, metadata_base_url = _resolve_manifest_base_urls(manifest)
    urls = set()
    for plugin in manifest.get("plugins", []):
        if not isinstance(plugin, dict):
            continue
        url = plugin.get("manifest_url")
        if not isinstance(url, str) or not url:
            continue
        if metadata_base_url and not url.startswith(("http://", "https://")):
            url = f"{metadata_base_url}/{url}"
        urls.add(url)
    return urls


def _unmanage_dropped_slugs(repo, new_manifest_data):
    """After a manifest refresh, clear source_repo on any installed plugins
    whose slug is no longer listed in the repo's manifest.  Also syncs the
    'deprecated' flag for all plugins that remain managed by this repo."""
    manifest = new_manifest_data.get("manifest", new_manifest_data)
    plugin_entries = {p["slug"]: p for p in manifest.get("plugins", []) if p.get("slug")}
    current_slugs = set(plugin_entries.keys())

    dropped = PluginConfig.objects.filter(source_repo=repo).exclude(slug__in=current_slugs)
    # Keep the slug as the data directory identity after removing the repo.
    count = dropped.update(source_repo=None, deprecated=False)
    if count:
        logger.info(
            "Unmanaged %d plugin(s) removed from repo '%s' manifest",
            count, repo.name,
        )

    # Sync deprecated flag for retained managed plugins
    for cfg in PluginConfig.objects.filter(source_repo=repo, slug__in=current_slugs):
        new_deprecated = bool(plugin_entries.get(cfg.slug, {}).get("deprecated", False))
        if cfg.deprecated != new_deprecated:
            cfg.deprecated = new_deprecated
            cfg.save(update_fields=["deprecated", "updated_at"])


class PluginImportAPIView(PluginAuthMixin, APIView):
    def post(self, request):
        file: UploadedFile = request.FILES.get("file")
        if not file:
            return Response({"success": False, "error": "Missing 'file' upload"}, status=status.HTTP_400_BAD_REQUEST)

        # Manual imports default to non-overwrite; require explicit flag to replace existing plugins
        overwrite_flag = bool(request.data.get("overwrite"))

        pm = PluginManager.get()
        plugin_key = _plugin_key_from_zip(file, getattr(file, "name", "plugin.zip"))
        acknowledged = (
            request.data.getlist("acknowledge_capabilities")
            if hasattr(request.data, "getlist")
            else request.data.get("acknowledge_capabilities", [])
        )
        if not isinstance(acknowledged, list):
            acknowledged = []
        acknowledged = {capability for capability in acknowledged if isinstance(capability, str)}
        with _plugin_mutation_lock(pm.plugins_dir):
            existing_cfg = PluginConfig.objects.filter(key=plugin_key).first() if plugin_key else None
            effective_capabilities = _effective_capabilities_from_zip(file)
            unacknowledged = (
                sorted(set(effective_capabilities) - set(existing_cfg.acknowledged_capabilities or []))
                if overwrite_flag and existing_cfg and existing_cfg.enabled else []
            )
            if unacknowledged and not set(unacknowledged).issubset(acknowledged):
                return Response(
                    {
                        "success": False,
                        "error_code": "capability_confirmation_required",
                        "capabilities": describe_capabilities(unacknowledged),
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            result = _install_plugin_from_zip(
                file, pm.plugins_dir,
                file_name=getattr(file, "name", "plugin.zip"),
                allow_overwrite=overwrite_flag,
            )
            if result["success"] and unacknowledged:
                existing_cfg.acknowledged_capabilities = sorted(
                    set(existing_cfg.acknowledged_capabilities or []) | set(unacknowledged)
                )
                existing_cfg.save(update_fields=["acknowledged_capabilities", "updated_at"])
        if not result["success"]:
            return Response(
                {"success": False, "error": result["error"]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        plugin_key = result["plugin_key"]

        # Ensure DB config exists (untrusted plugins are registered without loading)
        was_managed = False
        try:
            cfg, _ = PluginConfig.objects.get_or_create(
                key=plugin_key,
                defaults={
                    "name": plugin_key,
                    "version": "",
                    "description": "",
                    "settings": {},
                },
            )
            # Manual install always breaks the managed relationship
            if cfg and cfg.source_repo_id:
                was_managed = True
                cfg.source_repo = None
                cfg.save(update_fields=["source_repo", "updated_at"])
                logger.info("Plugin '%s' manually replaced - cleared managed repo link", plugin_key)
        except Exception:
            cfg = None

        # Reload discovery to register the plugin (trusted plugins will load)
        pm.discover_plugins(changed_keys=[plugin_key])
        plugin_entry = None
        try:
            plugin_entry = next((p for p in pm.list_plugins() if p.get("key") == plugin_key), None)
        except Exception:
            plugin_entry = None

        if not plugin_entry:
            logo_path = os.path.join(pm.plugins_dir, plugin_key, "logo.png")
            logo_url = f"/api/plugins/plugins/{plugin_key}/logo/" if os.path.isfile(logo_path) else None
            legacy = not os.path.isfile(os.path.join(pm.plugins_dir, plugin_key, "plugin.json"))
            plugin_entry = {
                "key": plugin_key,
                "name": cfg.name if cfg else plugin_key,
                "version": cfg.version if cfg else "",
                "description": cfg.description if cfg else "",
                "enabled": cfg.enabled if cfg else False,
                "ever_enabled": getattr(cfg, "ever_enabled", False) if cfg else False,
                "fields": [],
                "actions": [],
                "capabilities": [],
                "manifest_version": 0,
                "trusted": bool(cfg and (cfg.ever_enabled or cfg.enabled)),
                "loaded": False,
                "missing": False,
                "legacy": legacy,
                "logo_url": logo_url,
            }

        plugin_entry["logo_url"] = _absolutize_logo_url(request, plugin_entry.get("logo_url"))
        return Response({"success": True, "plugin": plugin_entry, "was_managed": was_managed})


class PluginSettingsAPIView(PluginAuthMixin, APIView):
    def post(self, request, key):
        pm = PluginManager.get()
        data = request.data or {}
        settings = data.get("settings", {})
        try:
            updated = pm.update_settings(key, settings)
            return Response({"success": True, "settings": updated})
        except Exception as e:
            return Response({"success": False, "error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class PluginFieldUploadAPIView(PluginAuthMixin, APIView):
    """Handles uploads for a plugin's 'file' settings field.

    Writes only under the plugin's data directory, never into the
    plugin's own root, so a request can never overwrite plugin.py/plugin.json/
    __init__.py. field_id must name a field the plugin itself declared with
    type "file"; an arbitrary/undeclared field_id is rejected before it is
    ever used as a path segment.
    """

    @extend_schema(
        description="Upload a file for a plugin's 'file' settings field. field_id must name a field the plugin declared with type \"file\".",
        request=inline_serializer(name="PluginFieldUploadRequest", fields={"file": serializers.FileField()}),
        responses={
            200: inline_serializer(name="PluginFieldUploadResponse", fields={
                "success": serializers.BooleanField(),
                "path": serializers.CharField(),
            }),
            400: inline_serializer(name="PluginFieldUploadError", fields={
                "success": serializers.BooleanField(),
                "error": serializers.CharField(),
            }),
            404: inline_serializer(name="PluginFieldUploadNotFound", fields={
                "success": serializers.BooleanField(),
                "error": serializers.CharField(),
            }),
        },
    )
    def post(self, request, key, field_id):
        key = normalize_plugin_key(key)
        pm = PluginManager.get()
        lp = pm.get_plugin(key)
        if not lp:
            return Response({"success": False, "error": "Plugin not found"}, status=status.HTTP_404_NOT_FOUND)

        field_def = next(
            (f for f in (lp.fields or []) if f.get("id") == field_id and f.get("type") == "file"),
            None,
        )
        if not field_def:
            return Response(
                {"success": False, "error": f"Plugin '{key}' has no file field '{field_id}'"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        upload = request.FILES.get("file")
        if not upload:
            return Response({"success": False, "error": "Missing 'file'"}, status=status.HTTP_400_BAD_REQUEST)

        ext = os.path.splitext(upload.name)[1].lower()
        if ext not in PLUGIN_FILE_UPLOAD_ALLOWED_EXTENSIONS:
            return Response(
                {"success": False, "error": f"File type '{ext}' is not allowed"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        max_size = min(
            field_def.get("max_size") or PLUGIN_FILE_UPLOAD_DEFAULT_MAX_BYTES,
            PLUGIN_FILE_UPLOAD_HARD_MAX_BYTES,
        )
        if upload.size > max_size:
            return Response(
                {"success": False, "error": f"File is too large (max {max_size} bytes)"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            cfg = PluginConfig.objects.filter(key=key).first()
            dest_dir = _upload_directory(pm.plugins_dir, key, cfg.slug if cfg and cfg.slug else key, field_id)
            os.makedirs(dest_dir, exist_ok=True)
            for existing in os.listdir(dest_dir):
                existing_path = os.path.join(dest_dir, existing)
                if os.path.islink(existing_path):
                    raise ValueError("Symlinks are not allowed in upload directories")
                if os.path.isfile(existing_path):
                    os.remove(existing_path)

            dest_path = safe_upload_path(upload.name, dest_dir)
        except (ValueError, OSError) as e:
            return Response({"success": False, "error": f"Invalid upload: {e}"}, status=status.HTTP_400_BAD_REQUEST)

        with open(dest_path, "wb+") as destination:
            for chunk in upload.chunks():
                destination.write(chunk)

        return Response({"success": True, "path": dest_path})


# Bounded by real reverse-proxy/uWSGI timeouts, not a design choice
# things expected to run longer than this must be marked "async" instead.
PLUGIN_RUN_SYNC_TIMEOUT = int(os.environ.get("DISPATCHARR_PLUGIN_RUN_SYNC_TIMEOUT_SECONDS", 55))
PLUGIN_COMMAND_MAX_BYTES = 64 * 1024 * 1024


class PluginCommandJSONParser(BaseParser):
    """Read bounded JSON without changing Django's global request size limit."""
    media_type = "application/json"

    def parse(self, stream, media_type=None, parser_context=None):
        raw = stream.read(PLUGIN_COMMAND_MAX_BYTES + 1)
        if len(raw) > PLUGIN_COMMAND_MAX_BYTES:
            raise ParseError("Plugin command request is too large")
        try:
            return json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ParseError("Invalid plugin command JSON") from exc


class PluginFrontendCommandAPIView(APIView):
    """Dispatch an authenticated, plugin-scoped page command to the worker."""

    permission_classes = [IsAdmin]
    parser_classes = [PluginCommandJSONParser]
    max_request_bytes = PLUGIN_COMMAND_MAX_BYTES

    def post(self, request, key):
        if not plugins_allowed():
            return Response({"success": False, "error": "Plugin frontend unavailable"}, status=status.HTTP_404_NOT_FOUND)
        try:
            if int(request.META.get("CONTENT_LENGTH") or 0) > self.max_request_bytes:
                raise ValueError("Plugin command request is too large")
            data = request.data
            if not isinstance(data, dict):
                raise ValueError("Invalid plugin command")
            command, params = data.get("command"), data.get("params", {})
            if not isinstance(command, str) or not command.strip() or len(command) > 128 or not isinstance(params, dict):
                raise ValueError("Invalid plugin command")
            if len(json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > self.max_request_bytes:
                raise ValueError("Plugin command request is too large")
        except (ValueError, TypeError, OverflowError) as exc:
            return Response({"success": False, "error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        key = normalize_plugin_key(key)
        cfg = PluginConfig.objects.filter(key=key, enabled=True).first()
        if not cfg or "plugin_frontend" not in (cfg.acknowledged_capabilities or []):
            return Response({"success": False, "error": "Plugin frontend unavailable"}, status=status.HTTP_404_NOT_FOUND)
        manager = PluginManager.get()
        manager.discover_plugins(sync_db=False, use_cache=True)
        plugin = manager.get_plugin(key)
        if not plugin or not plugin.loaded or not plugin.manifest_compatible or not plugin.frontend:
            return Response({"success": False, "error": "Plugin frontend unavailable"}, status=status.HTTP_404_NOT_FOUND)
        from celery.exceptions import TimeoutError as CeleryTimeoutError
        from .tasks import run_plugin_ui_request_task

        task = run_plugin_ui_request_task.apply_async(args=[key, command, params], queue="plugins")
        try:
            result = task.get(timeout=PLUGIN_RUN_SYNC_TIMEOUT, interval=1)
        except CeleryTimeoutError:
            return Response({"success": False, "error": "Plugin command timed out; it may still be running."}, status=status.HTTP_504_GATEWAY_TIMEOUT)
        except PermissionError:
            return Response({"success": False, "error": "Plugin frontend unavailable"}, status=status.HTTP_403_FORBIDDEN)
        except ValueError as exc:
            return Response({"success": False, "error": str(exc)[:1000]}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception("Plugin page command failed for '%s'", key)
            return Response({"success": False, "error": "Plugin command failed"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({"success": True, "result": result})


class PluginImageJSONParser(BaseParser):
    media_type = 'application/json'

    def parse(self, stream, media_type=None, parser_context=None):
        raw = stream.read(4097)
        if len(raw) > 4096:
            raise ParseError('Image request too large')
        try:
            return json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ParseError('Invalid image request') from exc


class PluginFrontendImageAPIView(APIView):
    """Load a bounded image on behalf of an enabled plugin page."""

    permission_classes = [IsAdmin]
    parser_classes = [PluginImageJSONParser]

    def post(self, request, key):
        try:
            if int(request.META.get('CONTENT_LENGTH') or 0) > 4096:
                return Response(status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        except ValueError:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        if not plugins_allowed():
            return Response(status=status.HTTP_404_NOT_FOUND)
        key = normalize_plugin_key(key)
        cfg = PluginConfig.objects.filter(key=key, enabled=True).first()
        if not cfg or 'plugin_frontend' not in (cfg.acknowledged_capabilities or []):
            return Response(status=status.HTTP_404_NOT_FOUND)
        manager = PluginManager.get()
        manager.discover_plugins(sync_db=False, use_cache=True)
        plugin = manager.get_plugin(key)
        if not plugin or not plugin.loaded or not plugin.manifest_compatible or not plugin.frontend:
            return Response(status=status.HTTP_404_NOT_FOUND)
        from .frontend_images import load_image
        try:
            image = load_image(request.data)
        except (ValueError, http_requests.RequestException, OSError):
            return Response({'error': 'Image unavailable'}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            return Response({'error': 'Image unavailable'}, status=status.HTTP_400_BAD_REQUEST)
        response = Response({'src': image})
        response['Cache-Control'] = 'no-store'
        return response


class PluginRunAPIView(PluginAuthMixin, APIView):
    def post(self, request, key):
        key = normalize_plugin_key(key)
        pm = PluginManager.get()
        action = request.data.get("action")
        params = request.data.get("params", {})
        if not action:
            return Response({"success": False, "error": "Missing 'action'"}, status=status.HTTP_400_BAD_REQUEST)

        # Respect plugin enabled flag
        try:
            cfg = PluginConfig.objects.get(key=key)
            if not cfg.enabled:
                return Response({"success": False, "error": "Plugin is disabled"}, status=status.HTTP_403_FORBIDDEN)
        except PluginConfig.DoesNotExist:
            return Response({"success": False, "error": "Plugin not found"}, status=status.HTTP_404_NOT_FOUND)

        pm.discover_plugins(sync_db=False, use_cache=True)
        lp = pm.get_plugin(key)
        if lp and not lp.manifest_compatible:
            return Response({"success": False, "error": "Plugin manifest version is not supported"}, status=status.HTTP_400_BAD_REQUEST)
        if lp and lp.manifest_schema_version >= 2 and action not in {
            item.get("id") for item in (lp.actions or []) if isinstance(item, dict)
        }:
            return Response(
                {"success": False, "error": f"Unknown action '{action}'"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        action_def = next(
            (a for a in (lp.actions or []) if isinstance(a, dict) and a.get("id") == action), {}
        ) if lp else {}
        is_async_action = bool(action_def.get("async"))

        if is_async_action:
            return self._dispatch_async(key, action, params, action_def.get("label", action))

        return self._run_via_worker(key, action, params)

    def _error_response(self, exc):
        from .tasks import PluginActionResultError
        if isinstance(exc, PluginActionResultError):
            return Response({"success": False, "error": str(exc), "result": exc.result}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        if isinstance(exc, PermissionError):
            return Response({"success": False, "error": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        logger.exception("Plugin action failed")
        return Response({"success": False, "error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def _response_for_result(self, key, result):
        # A plugin can self-dispatch via context['dispatch_task'] and return
        # this shape; normalize it to the same contract _dispatch_async uses.
        if isinstance(result, dict) and result.get("status") == "started" and result.get("task_id"):
            from .task_history import get_task_history
            response = {"success": True, "status": "started", "task_id": result["task_id"]}
            task = next((t for t in get_task_history(key) if t["task_id"] == result["task_id"]), None)
            if task and task.get("trigger"):
                response["trigger"] = task["trigger"]
            return Response(response)
        return Response({"success": True, "result": result})

    def _dispatch_async(self, key, action, params, action_label):
        from .tasks import dispatch_plugin_action_task
        async_result = dispatch_plugin_action_task(key, action, params, action_label)
        return Response({"success": True, "status": "started", "task_id": async_result.id, "trigger": "manual"})

    def _run_via_worker(self, key, action, params):
        from celery.exceptions import TimeoutError as CeleryTimeoutError
        from .tasks import run_plugin_action_task

        async_result = run_plugin_action_task.apply_async(args=[key, action, params], queue="plugins")
        try:
            # interval=1: Celery's 0.5s default poll would otherwise hit the
            # result backend ~100+ times over the full timeout window.
            result = async_result.get(timeout=PLUGIN_RUN_SYNC_TIMEOUT, interval=1)
        except CeleryTimeoutError:
            # Task keeps running on the worker; this just stops waiting.
            return Response(
                {
                    "success": False,
                    "error": "Plugin action timed out waiting for a response; it may still be running.",
                    "task_id": async_result.id,
                },
                status=status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except Exception as e:
            return self._error_response(e)
        return self._response_for_result(key, result)


class PluginTaskHistoryAPIView(PluginAuthMixin, APIView):
    def get_permissions(self):
        return [IsAdmin()]

    def get(self, request, key):
        from .task_history import get_task_history
        key = normalize_plugin_key(key)
        trigger = request.query_params.get("trigger")
        if trigger and trigger not in {"manual", "action", "schedule", "event", "unknown"}:
            return Response({"error": "Invalid task trigger"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"tasks": get_task_history(key, trigger=trigger)})


class PluginServiceHealthAPIView(PluginAuthMixin, APIView):
    def get_permissions(self):
        return [IsAdmin()]

    def get(self, request, key):
        from .service_health import get_service_health
        return Response(get_service_health(normalize_plugin_key(key)))


class PluginEnabledAPIView(PluginAuthMixin, APIView):
    def post(self, request, key):
        key = normalize_plugin_key(key)
        enabled_raw = request.data.get("enabled")
        if enabled_raw is None:
            return Response({"success": False, "error": "Missing 'enabled' boolean"}, status=status.HTTP_400_BAD_REQUEST)
        enabled = _parse_bool(enabled_raw)
        if enabled is None:
            return Response({"success": False, "error": "Invalid 'enabled' boolean"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            pm = PluginManager.get()
            if enabled:
                pm.discover_plugins(sync_db=False, use_cache=True)
            lp = pm.get_plugin(key)
            if enabled and lp and not lp.manifest_compatible:
                return Response({"success": False, "error": "Plugin manifest version is not supported"}, status=status.HTTP_400_BAD_REQUEST)
            effective = list(lp.capabilities or []) if lp else []
            acknowledged = request.data.get("acknowledge_capabilities", [])
            if not isinstance(acknowledged, list):
                acknowledged = []
            acknowledged = {capability for capability in acknowledged if isinstance(capability, str)}
            pm.refresh_task_ownership()
            try:
                with transaction.atomic():
                    cfg = PluginConfig.objects.select_for_update().get(key=key)
                    unacknowledged = sorted(
                        set(effective) - set(cfg.acknowledged_capabilities or [])
                    )
                    if enabled and unacknowledged and not set(unacknowledged).issubset(acknowledged):
                        return Response(
                            {
                                "success": False,
                                "error_code": "capability_confirmation_required",
                                "capabilities": describe_capabilities(unacknowledged),
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                    stopping = cfg.enabled and not enabled
                    if stopping:
                        pm.suspend_schedules(cfg)
                        # stop() is not transactional; running it under the row lock keeps a
                        # newer enable from being stopped by this older disable.
                        try:
                            pm.stop_plugin(key, reason="disable", release_leadership=False)
                        except Exception:
                            logger.exception("Failed to stop plugin '%s' on disable", key)
                        # stop() can create a matching schedule in this transaction.
                        pm.suspend_schedules(cfg)
                    cfg.enabled = enabled
                    # Mark that this plugin has been enabled at least once
                    if cfg.enabled and not cfg.ever_enabled:
                        cfg.ever_enabled = True
                    if enabled and unacknowledged:
                        cfg.acknowledged_capabilities = sorted(
                            set(cfg.acknowledged_capabilities or []) | set(unacknowledged)
                        )
                    cfg.save(update_fields=[
                        "enabled", "ever_enabled", "acknowledged_capabilities", "updated_at",
                    ])
                    if stopping:
                        # Commit disabled state and advertise the reload before making the
                        # lease acquirable by a follower.
                        transaction.on_commit(lambda: (
                            pm._touch_reload_token(keys=[key]),
                            pm._release_plugin_leadership(key),
                        ))
                    if enabled:
                        pm.restore_schedules(cfg)
            except PluginConfig.DoesNotExist:
                raise
            except PluginRefreshError:
                raise
            except Exception as e:
                logger.exception("Failed to change enabled state of plugin '%s'", key)
                return Response(
                    {"success": False, "error": f"Failed to change plugin enabled state: {e}"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            pm.discover_plugins(changed_keys=[key])
            plugin_entry = None
            try:
                plugin_entry = next((p for p in pm.list_plugins() if p.get("key") == key), None)
            except Exception:
                plugin_entry = None
            response = {"success": True, "enabled": cfg.enabled, "ever_enabled": cfg.ever_enabled}
            if plugin_entry:
                plugin_entry["logo_url"] = _absolutize_logo_url(request, plugin_entry.get("logo_url"))
                response["plugin"] = plugin_entry
            return Response(response)
        except PluginConfig.DoesNotExist:
            return Response({"success": False, "error": "Plugin not found"}, status=status.HTTP_404_NOT_FOUND)


class PluginLogoAPIView(APIView):
    # Single-purpose image endpoint (no action map), so skip Accept for the whole
    # view. That covers both FileResponse success and JSON error bodies (403/400/404);
    # without it, Accept: image/* would 406 before either path runs.
    content_negotiation_class = IgnoreClientContentNegotiation

    def get_permissions(self):
        return []

    def get(self, request, key):
        if not network_access_allowed(request, "UI"):
            return Response({"success": False, "error": "Network access denied"}, status=status.HTTP_403_FORBIDDEN)
        pm = PluginManager.get()
        pm.discover_plugins(use_cache=True)
        plugins_dir = pm.plugins_dir
        logo_path = os.path.join(plugins_dir, key, "logo.png")
        lp = pm.get_plugin(key)
        if lp and getattr(lp, "path", None):
            logo_path = os.path.join(lp.path, "logo.png")
        abs_plugins = os.path.abspath(plugins_dir) + os.sep
        abs_target = os.path.abspath(logo_path)
        if not abs_target.startswith(abs_plugins):
            return Response({"success": False, "error": "Invalid plugin path"}, status=status.HTTP_400_BAD_REQUEST)
        if not os.path.isfile(logo_path):
            return Response({"success": False, "error": "Logo not found"}, status=status.HTTP_404_NOT_FOUND)
        return FileResponse(open(logo_path, "rb"), content_type="image/png")


class PluginDeleteAPIView(PluginAuthMixin, APIView):
    def delete(self, request, key):
        key = normalize_plugin_key(key)
        pm = PluginManager.get()
        with _plugin_mutation_lock(pm.plugins_dir):
            pm.refresh_task_ownership()
            plugins_dir = pm.plugins_dir
            lp = pm.get_plugin(key)
            plugin_path = getattr(lp, "path", None)
            target_dir = plugin_path if isinstance(plugin_path, str) and plugin_path else pm.get_plugin_path(key)
            # Safety: ensure path inside plugins_dir
            abs_plugins = os.path.abspath(plugins_dir) + os.sep
            abs_target = os.path.abspath(target_dir)
            if not abs_target.startswith(abs_plugins):
                return Response({"success": False, "error": "Invalid plugin path"}, status=status.HTTP_400_BAD_REQUEST)

            cfg = PluginConfig.objects.filter(key=key).first()
            data_dir = stable_plugin_data_path(key, target_dir, cfg.slug if cfg and cfg.slug else key)
            data_root = os.path.join(os.path.abspath(plugins_dir), "_data")
            if os.path.islink(data_root) or os.path.islink(data_dir) or os.path.commonpath([data_root, os.path.abspath(data_dir)]) != data_root:
                return Response({"success": False, "error": "Invalid plugin data path"}, status=status.HTTP_400_BAD_REQUEST)
            data_action = request.data.get("data_action")
            if data_action not in (None, "keep", "delete"):
                return Response({"success": False, "error": "Invalid data action"}, status=status.HTTP_400_BAD_REQUEST)
            if os.path.isdir(data_dir) and os.listdir(data_dir) and data_action is None:
                return Response({"success": False, "data_confirmation_required": True}, status=status.HTTP_409_CONFLICT)

            try:
                with transaction.atomic():
                    cfg = PluginConfig.objects.select_for_update().filter(key=key).first()
                    try:
                        pm.stop_plugin(key, reason="delete")
                    except Exception:
                        logger.exception("Failed to stop plugin '%s' before delete", key)
                    # Keep ownership and schedules if file removal fails. If a later
                    # DB operation fails, that retained ownership lets deletion retry
                    # even though the plugin files have already been removed.
                    if os.path.isdir(target_dir):
                        shutil.rmtree(target_dir)
                    pm.delete_plugin_periodic_tasks(key, path=target_dir)
                    if cfg is not None:
                        cfg.delete()
                    if os.path.isdir(data_dir):
                        if data_action == "delete":
                            shutil.rmtree(data_dir)
                        else:
                            try:
                                os.rmdir(data_dir)
                            except OSError:
                                if not os.listdir(data_dir):
                                    raise
            except Exception as e:
                logger.exception("Failed to delete plugin '%s'", key)
                return Response(
                    {"success": False, "error": f"Failed to delete plugin: {e}"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            # Reload registry
            pm.discover_plugins(changed_keys=[key])
            return Response({"success": True})


# ---------------------------------------------------------------------------
# Plugin Repo (Hub / Store) views
# ---------------------------------------------------------------------------

MANIFEST_FETCH_TIMEOUT = 15
PLUGIN_DETAIL_CACHE_TTL = 300  # seconds

OFFICIAL_KEY_PATH = os.path.join(
    os.path.dirname(__file__), "keys", "dispatcharr-plugins.pub"
)


def _normalize_pgp_key(text):
    """Ensure PGP public key text has armor header/footer."""
    if not text or not text.strip():
        return text
    text = text.strip()
    if "-----BEGIN PGP PUBLIC KEY BLOCK-----" not in text:
        text = "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n" + text
    if "-----END PGP PUBLIC KEY BLOCK-----" not in text:
        text = text + "\n-----END PGP PUBLIC KEY BLOCK-----"
    return text


def _gpg_run(cmd, input_data=None, timeout=30):
    """
    Run a GPG command using os.posix_spawn.

    os.posix_spawn skips pthread_atfork handlers, avoiding the indefinite hang
    that fork()-based approaches suffer under gevent+uWSGI.  select.select()
    and time.sleep() are gevent-patched so reads and the waitpid poll yield to
    the hub cooperatively.

    Returns (returncode, stdout_bytes, stderr_bytes).
    """
    import select as _select
    import signal as _signal
    import time as _time

    stdin_r,  stdin_w  = os.pipe()
    stdout_r, stdout_w = os.pipe()
    stderr_r, stderr_w = os.pipe()

    try:
        executable = shutil.which(cmd[0]) or cmd[0]
        pid = os.posix_spawn(
            executable, cmd, os.environ,
            file_actions=[
                (os.POSIX_SPAWN_DUP2,  stdin_r,  0),
                (os.POSIX_SPAWN_DUP2,  stdout_w, 1),
                (os.POSIX_SPAWN_DUP2,  stderr_w, 2),
                (os.POSIX_SPAWN_CLOSE, stdin_r),
                (os.POSIX_SPAWN_CLOSE, stdin_w),
                (os.POSIX_SPAWN_CLOSE, stdout_w),
                (os.POSIX_SPAWN_CLOSE, stderr_w),
                (os.POSIX_SPAWN_CLOSE, stdout_r),
                (os.POSIX_SPAWN_CLOSE, stderr_r),
            ],
        )
    except Exception:
        for fd in (stdin_r, stdin_w, stdout_r, stdout_w, stderr_r, stderr_w):
            try:
                os.close(fd)
            except OSError:
                pass
        raise

    for fd in (stdin_r, stdout_w, stderr_w):
        os.close(fd)

    try:
        if input_data:
            os.write(stdin_w, input_data)
    finally:
        os.close(stdin_w)

    out, err = [], []
    done = set()
    deadline = _time.monotonic() + timeout
    try:
        while len(done) < 2:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                try:
                    os.kill(pid, _signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            fds = [fd for fd in (stdout_r, stderr_r) if fd not in done]
            readable, _, _ = _select.select(fds, [], [], min(remaining, 0.5))
            for fd in readable:
                data = os.read(fd, 8192)
                if data:
                    (out if fd == stdout_r else err).append(data)
                else:
                    done.add(fd)
    finally:
        for fd in (stdout_r, stderr_r):
            try:
                os.close(fd)
            except OSError:
                pass

    deadline = _time.monotonic() + 5.0
    while _time.monotonic() < deadline:
        try:
            wpid, st = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return -1, b"".join(out), b"".join(err)
        if wpid == pid:
            if os.WIFEXITED(st):
                return os.WEXITSTATUS(st), b"".join(out), b"".join(err)
            if os.WIFSIGNALED(st):
                return -os.WTERMSIG(st), b"".join(out), b"".join(err)
            return -1, b"".join(out), b"".join(err)
        _time.sleep(0.01)
    return -1, b"".join(out), b"".join(err)


def _verify_manifest_signature(manifest_obj, signature_armored, public_key_text=None):
    """Verify a detached GPG signature over the canonical manifest JSON.

    *signature_armored* is the PGP armored signature string from the manifest.
    *public_key_text* is an armored PGP public-key string (for third-party
    repos).  When *None* the bundled official key is used instead.

    Returns True if valid, False if invalid/error, None if verification
    could not be attempted (no signature, no key, gpg binary missing, etc.).
    """
    if not signature_armored:
        return None

    # Determine which key material to use
    key_text = None
    if public_key_text:
        key_text = _normalize_pgp_key(public_key_text)
    elif os.path.isfile(OFFICIAL_KEY_PATH):
        with open(OFFICIAL_KEY_PATH, "r") as fh:
            key_text = fh.read()

    if not key_text:
        logger.debug("No GPG public key available; skipping verification")
        return None

    tmp_home = tempfile.mkdtemp(prefix="gpg_verify_")
    try:
        key_bytes = key_text.encode("utf-8") if isinstance(key_text, str) else key_text
        rc, _, import_stderr = _gpg_run(
            ["gpg", "--batch", "--no-tty", "--status-fd", "2",
             "--homedir", tmp_home, "--import"],
            input_data=key_bytes,
        )
        if logger.isEnabledFor(logging.DEBUG):
            for line in import_stderr.decode("utf-8", errors="replace").splitlines():
                logger.debug("gpg import: %s", line)
        if rc != 0:
            logger.warning("GPG key import failed (rc=%d)", rc)
            return None

        # Must match what the signing script produces: jq -c '.manifest'
        # which uses compact separators, preserves key order, and appends \n.
        manifest_bytes = (
            json.dumps(manifest_obj, separators=(",", ":")) + "\n"
        ).encode("utf-8")

        # Write the PGP armored signature directly to file
        sig_path = os.path.join(tmp_home, "manifest.sig")
        with open(sig_path, "w") as sf:
            sf.write(signature_armored)

        rc, _, verify_stderr = _gpg_run(
            ["gpg", "--batch", "--no-tty", "--status-fd", "2",
             "--homedir", tmp_home, "--verify", sig_path, "-"],
            input_data=manifest_bytes,
        )
        if logger.isEnabledFor(logging.DEBUG):
            for line in verify_stderr.decode("utf-8", errors="replace").splitlines():
                logger.debug("gpg verify: %s", line)
        return rc == 0 and b"VALIDSIG" in verify_stderr
    except FileNotFoundError:
        logger.debug("gpg binary not found; skipping signature verification")
        return None
    except Exception:
        logger.exception("GPG signature verification error")
        return False
    finally:
        shutil.rmtree(tmp_home, ignore_errors=True)


_OFFICIAL_NAME_PATTERNS = [
    "official",
    "official repo",
    "dispatcharr plugins",
    "dispatcharr repo",
    "dispatcharr official",
]


def _is_official_sounding(name):
    """Return True if the name could be mistaken for an official repo."""
    lower = (name or "").lower().strip()
    return any(pat in lower for pat in _OFFICIAL_NAME_PATTERNS)


def _plugin_manifest_headers():
    """Accept JSON for managed repo manifests (CDN/WAF-friendly)."""
    return dispatcharr_http_headers(content_type=None, accept=ACCEPT_JSON)


def _plugin_download_headers():
    """Accept ZIP (and octet-stream fallback) for managed plugin downloads."""
    return dispatcharr_http_headers(content_type=None, accept=ACCEPT_ZIP)


def _fetch_manifest(url, public_key_text=None):
    """Fetch a remote manifest JSON, validate structure, return (data, verified)."""
    with get_with_validated_redirects(
        url,
        timeout=MANIFEST_FETCH_TIMEOUT,
        stream=True,
        allow_private=False,
        allow_loopback=False,
        headers=_plugin_manifest_headers(),
    ) as resp:
        resp.raise_for_status()
        body = b"".join(resp.iter_content(8192))
    data = json.loads(body)
    # Accept both top-level {manifest: {plugins: [...]}} and {plugins: [...]}
    if "manifest" in data and "plugins" in data["manifest"]:
        signature = data.get("signature")
        verified = _verify_manifest_signature(
            data["manifest"], signature, public_key_text
        )
        return data, verified
    if "plugins" in data:
        return {"manifest": data}, None
    raise ValueError("Manifest JSON missing 'manifest.plugins' list")


class PluginRepoListCreateAPIView(PluginAuthMixin, APIView):
    @extend_schema(
        description="List all plugin repositories.",
        responses={200: PluginRepoSerializer(many=True)},
    )
    def get(self, request):
        repos = PluginRepo.objects.all()
        return Response(PluginRepoSerializer(repos, many=True).data)

    @extend_schema(
        description="Add a new plugin repository by manifest URL. Fetches and validates the manifest immediately.",
        request=PluginRepoSerializer,
        responses={201: PluginRepoSerializer, 400: inline_serializer(name="RepoAddError", fields={"error": serializers.CharField()})},
    )
    def post(self, request):
        serializer = PluginRepoSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        repo = serializer.save(name="")
        # Fetch manifest and validate + save
        try:
            key_text = repo.public_key if not repo.is_official else None
            data, verified = _fetch_manifest(repo.url, public_key_text=key_text)
        except Exception as e:
            logger.warning("Initial manifest fetch failed for %s: %s", repo.url, e)
            repo.delete()
            return Response(
                {"error": "Failed to fetch manifest. Check the URL and try again."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        err = _save_fetched_manifest_to_repo(repo, data, verified)
        if err:
            repo.delete()
            return Response({"error": err}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            PluginRepoSerializer(repo).data, status=status.HTTP_201_CREATED
        )


class PluginRepoPreviewAPIView(PluginAuthMixin, APIView):
    """Fetch and validate a manifest URL without saving anything."""

    @extend_schema(
        description="Preview a manifest URL: fetch and validate without saving. Returns validity, repo name, signature status, and plugin count.",
        request=inline_serializer(name="RepoPreviewRequest", fields={
            "url": serializers.URLField(),
            "public_key": serializers.CharField(required=False, allow_blank=True),
        }),
        responses={200: inline_serializer(name="RepoPreviewResponse", fields={
            "valid": serializers.BooleanField(),
            "registry_name": serializers.CharField(),
            "registry_url": serializers.CharField(),
            "signature_verified": serializers.BooleanField(allow_null=True),
            "plugin_count": serializers.IntegerField(),
            "errors": serializers.ListField(child=serializers.CharField()),
        })},
    )
    def post(self, request):
        url = (request.data.get("url") or "").strip()
        public_key = (request.data.get("public_key") or "").strip()
        if not url:
            return Response(
                {"error": "url is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            key_text = public_key or None
            data, verified = _fetch_manifest(url, public_key_text=key_text)
            manifest_inner = data.get("manifest", data)
            registry_name = (manifest_inner.get("registry_name") or "").strip()
            registry_url = (manifest_inner.get("registry_url") or "").strip()
            plugin_count = len(manifest_inner.get("plugins", []))
            errors = []
            if not registry_name:
                errors.append("Manifest is missing a 'registry_name'.")
            elif _is_official_sounding(registry_name):
                errors.append(f"The registry name '{registry_name}' is not allowed because it may be confused with an official repo.")
            if PluginRepo.objects.filter(url=url).exists():
                errors.append("This manifest URL has already been added.")
            return Response({
                "valid": len(errors) == 0,
                "registry_name": registry_name,
                "registry_url": registry_url,
                "signature_verified": verified,
                "plugin_count": plugin_count,
                "errors": errors,
            })
        except http_requests.exceptions.Timeout:
            return Response(
                {"valid": False, "errors": ["The request timed out. Check the URL and try again."]},
                status=status.HTTP_200_OK,
            )
        except http_requests.exceptions.ConnectionError:
            return Response(
                {"valid": False, "errors": ["Could not connect to the server. Check the URL and your network connection."]},
                status=status.HTTP_200_OK,
            )
        except http_requests.exceptions.HTTPError as e:
            code = e.response.status_code if e.response is not None else None
            if code == 404:
                msg = "Manifest not found (404). Check that the URL points to a valid manifest file."
            elif code == 403:
                msg = "Access denied (403). The server refused the request."
            elif code is not None:
                msg = f"The server returned an error ({code}). Check the URL and try again."
            else:
                msg = "The server returned an unexpected error. Check the URL and try again."
            return Response(
                {"valid": False, "errors": [msg]},
                status=status.HTTP_200_OK,
            )
        except (json.JSONDecodeError, ValueError) as e:
            msg = str(e)
            # Pass through messages from get_with_validated_redirects / _fetch_manifest
            # as-is; only substitute the generic JSON message for actual parse errors.
            if "missing" in msg.lower() and "plugins" in msg.lower():
                friendly = msg
            elif any(kw in msg.lower() for kw in ("non-routable", "scheme", "hostname", "resolve")):
                friendly = msg
            else:
                friendly = "The URL did not return valid JSON. Make sure it points directly to a manifest .json file."
            return Response(
                {"valid": False, "errors": [friendly]},
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return Response(
                {"valid": False, "errors": ["An unexpected error occurred. Check the URL and try again."]},
                status=status.HTTP_200_OK,
            )


class PluginRepoDetailAPIView(PluginAuthMixin, APIView):
    @extend_schema(
        description="Update a plugin repository (e.g. public key).",
        request=PluginRepoSerializer,
        responses={200: PluginRepoSerializer, 404: inline_serializer(name="RepoNotFound", fields={"error": serializers.CharField()})},
    )
    def put(self, request, pk):
        try:
            repo = PluginRepo.objects.get(pk=pk)
        except PluginRepo.DoesNotExist:
            return Response(
                {"error": "Repo not found"}, status=status.HTTP_404_NOT_FOUND
            )
        # Only public_key and enabled are mutable after creation.
        # url, is_official, name, etc. must not be changed via the API.
        ALLOWED_FIELDS = {"public_key", "enabled"}
        update_data = {k: v for k, v in request.data.items() if k in ALLOWED_FIELDS}
        serializer = PluginRepoSerializer(repo, data=update_data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        if repo.is_official and "enabled" in update_data:
            try:
                from .manifest_messages import reconcile_official_messages
                reconcile_official_messages(repo)
            except Exception:
                logger.exception("Could not reconcile official manifest messages")
        return Response(PluginRepoSerializer(repo).data)


    @extend_schema(
        description="Remove a plugin repository.",
        responses={200: inline_serializer(name="RepoDeleteSuccess", fields={"success": serializers.BooleanField()}), 404: inline_serializer(name="RepoDeleteNotFound", fields={"error": serializers.CharField()})},
    )
    def delete(self, request, pk):
        try:
            repo = PluginRepo.objects.get(pk=pk)
        except PluginRepo.DoesNotExist:
            return Response(
                {"error": "Repo not found"}, status=status.HTTP_404_NOT_FOUND
            )
        if repo.is_official:
            return Response(
                {"error": "Cannot delete the official repository"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        repo.delete()
        return Response({"success": True})


class PluginManifestMessagesAPIView(PluginAuthMixin, APIView):
    """Return the current user's eligible messages from the trusted official repo."""

    def get(self, request):
        from .manifest_messages import official_messages_for_user
        return Response({"messages": official_messages_for_user(request.user)})


class PluginManifestMessageDismissAPIView(PluginAuthMixin, APIView):
    def post(self, request, message_id):
        from .manifest_messages import dismiss_message

        if not dismiss_message(request.user, message_id):
            return Response({"error": "Message not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response({"success": True, "message_id": message_id})


class PluginRepoRefreshAPIView(PluginAuthMixin, APIView):
    @extend_schema(
        description="Re-fetch and update the cached manifest for a plugin repository.",
        request=None,
        responses={200: PluginRepoSerializer, 404: inline_serializer(name="RepoRefreshNotFound", fields={"error": serializers.CharField()}), 502: inline_serializer(name="RepoRefreshError", fields={"error": serializers.CharField()})},
    )
    def post(self, request, pk):
        try:
            repo = PluginRepo.objects.get(pk=pk)
        except PluginRepo.DoesNotExist:
            return Response(
                {"error": "Repo not found"}, status=status.HTTP_404_NOT_FOUND
            )
        try:
            err = _refresh_plugin_repo_manifest(repo)
        except Exception:
            logger.exception("Manifest fetch failed for %s", repo.url)
            return Response(
                {"error": "Failed to fetch manifest. Check the URL and try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        if err:
            return Response({"error": err}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PluginRepoSerializer(repo).data)


class AvailablePluginsAPIView(PluginAuthMixin, APIView):
    """Aggregate plugins from all enabled repo manifests."""

    @extend_schema(
        description="Return the aggregated list of available plugins from all enabled repositories, annotated with installation status.",
        responses={200: inline_serializer(name="AvailablePluginsResponse", fields={
            "plugins": serializers.ListField(child=serializers.DictField()),
        })},
    )
    def get(self, request):
        repos = PluginRepo.objects.filter(enabled=True)
        configs = list(PluginConfig.objects.select_related("source_repo").all())
        # Build lookup: slug -> (version, repo_id, repo_name) for managed plugins,
        # plus key -> version for all plugins (legacy matching)
        installed_by_slug = {}
        installed_by_key = {}
        # Secondary dict keyed by dash-to-underscore-normalized key, for backward compat
        # with existing DB entries that were saved before normalization was enforced.
        installed_by_key_norm = {}
        for cfg in configs:
            installed_by_key[cfg.key] = cfg.version
            installed_by_key_norm[cfg.key.replace("-", "_")] = cfg.key
            if cfg.slug:
                installed_by_slug[cfg.slug] = {
                    "version": cfg.version,
                    "source_repo_id": cfg.source_repo_id,
                    "source_repo_name": cfg.source_repo.name if cfg.source_repo else None,
                    "is_prerelease": cfg.installed_version_is_prerelease,
                }
                # Also index by normalized slug so a dash-variant in the manifest still matches
                norm_slug = cfg.slug.replace("-", "_")
                if norm_slug not in installed_by_slug:
                    installed_by_slug[norm_slug] = installed_by_slug[cfg.slug]

        plugins = []
        for repo in repos:
            manifest_data = repo.cached_manifest or {}
            manifest = manifest_data.get("manifest", manifest_data)
            download_base_url, metadata_base_url = _resolve_manifest_base_urls(manifest)
            registry_url = manifest.get("registry_url", "").rstrip("/")
            repo_plugins = manifest.get("plugins", [])
            for p in repo_plugins:
                slug = p.get("slug", "")
                plugin_data = {**p}
                # Resolve relative URLs; metadata and download assets use separate bases
                if metadata_base_url:
                    for url_field in ("manifest_url", "icon_url"):
                        val = plugin_data.get(url_field, "")
                        if val and not val.startswith(("http://", "https://")):
                            plugin_data[url_field] = f"{metadata_base_url}/{val}"
                if download_base_url:
                    val = plugin_data.get("latest_url", "")
                    if val and not val.startswith(("http://", "https://")):
                        plugin_data["latest_url"] = f"{download_base_url}/{val}"
                # Fallback icon_url: if metadata_base_url is explicitly set and manifest_url
                # is known, assume logo.png lives in the same directory as the per-plugin
                # manifest. Guard against root_url-only manifests to preserve the GitHub fallback.
                if not plugin_data.get("icon_url") and manifest.get("metadata_base_url") and plugin_data.get("manifest_url"):
                    manifest_dir = plugin_data["manifest_url"].rsplit("/", 1)[0]
                    plugin_data["icon_url"] = f"{manifest_dir}/logo.png"
                # Fallback icon_url from main branch when not provided
                if not plugin_data.get("icon_url") and registry_url:
                    # registry_url is e.g. https://github.com/Dispatcharr/Plugins
                    # Convert to raw.githubusercontent.com URL for the main branch
                    raw_base = registry_url.replace(
                        "https://github.com/", "https://raw.githubusercontent.com/"
                    )
                    plugin_data["icon_url"] = f"{raw_base}/refs/heads/main/plugins/{slug}/logo.png"
                # Determine install status
                managed = installed_by_slug.get(slug) or installed_by_slug.get(slug.replace("-", "_"))
                sanitized_slug = _sanitize_plugin_key(slug)
                key_match = sanitized_slug in installed_by_key or sanitized_slug in installed_by_key_norm
                if managed and not managed["source_repo_id"]:
                    is_installed = True
                    installed_version = managed["version"]
                    install_status = "unmanaged"
                elif managed:
                    is_installed = True
                    installed_version = managed["version"]
                    latest = plugin_data.get("latest_version")
                    has_repo_match = managed["source_repo_id"] == repo.id
                    install_status = get_plugin_status(
                        installed_version,
                        latest,
                        is_prerelease=managed.get("is_prerelease", False),
                        is_managed=True,
                        has_repo_match=has_repo_match,
                    )
                    if install_status in ("up_to_date", "prerelease"):
                        install_status = "installed"
                elif key_match:
                    is_installed = True
                    installed_version = installed_by_key.get(sanitized_slug) or installed_by_key.get(
                        installed_by_key_norm.get(sanitized_slug, sanitized_slug)
                    )
                    install_status = "unmanaged"
                else:
                    is_installed = False
                    installed_version = None
                    install_status = "not_installed"
                entry = {
                    **plugin_data,
                    "repo_id": repo.id,
                    "repo_name": repo.name,
                    "source_repo_url": registry_url,
                    "is_official_repo": repo.is_official,
                    "signature_verified": repo.signature_verified,
                    "installed": is_installed,
                    "installed_version": installed_version,
                    "installed_version_is_prerelease": managed.get("is_prerelease", False) if managed else False,
                    "install_status": install_status,
                    "key": _sanitize_plugin_key(slug),
                }
                if install_status == "different_repo":
                    entry["installed_source_repo_name"] = managed["source_repo_name"]
                plugins.append(entry)
        return Response({"plugins": plugins})


class PluginDetailManifestAPIView(PluginAuthMixin, APIView):
    """Fetch and verify a per-plugin manifest given repo_id and manifest_url."""

    @extend_schema(
        description="Fetch and GPG-verify a per-plugin manifest from a repo, resolving relative URLs against the repo root.",
        request=inline_serializer(name="PluginDetailManifestRequest", fields={
            "repo_id": serializers.IntegerField(),
            "manifest_url": serializers.URLField(),
        }),
        responses={200: inline_serializer(name="PluginDetailManifestResponse", fields={
            "manifest": serializers.DictField(),
            "signature_verified": serializers.BooleanField(allow_null=True),
        }), 502: inline_serializer(name="PluginDetailManifestError", fields={"error": serializers.CharField()})},
    )
    def post(self, request):
        repo_id = request.data.get("repo_id")
        manifest_url = request.data.get("manifest_url")
        if not repo_id or not manifest_url:
            return Response(
                {"error": "repo_id and manifest_url are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            repo = PluginRepo.objects.get(pk=repo_id)
        except PluginRepo.DoesNotExist:
            return Response(
                {"error": "Repo not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if manifest_url not in _declared_plugin_manifest_urls(repo):
            return Response(
                {"error": "Manifest URL is not declared by this repository"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cache_key = f"plugin_detail:{repo_id}:{hashlib.md5(manifest_url.encode()).hexdigest()}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        try:
            with get_with_validated_redirects(
                manifest_url,
                timeout=MANIFEST_FETCH_TIMEOUT,
                allow_private=False,
                allow_loopback=False,
                headers=_plugin_manifest_headers(),
            ) as resp:
                resp.raise_for_status()
                data = resp.json()

            signature = data.get("signature")
            manifest_obj = data.get("manifest", data)
            verified = _verify_manifest_signature(
                manifest_obj, signature,
                repo.public_key if not repo.is_official else None
            )

            # Resolve relative URLs in versions
            repo_manifest = repo.cached_manifest or {}
            inner = repo_manifest.get("manifest", repo_manifest)
            download_base_url, _ = _resolve_manifest_base_urls(inner)

            if download_base_url and isinstance(manifest_obj.get("versions"), list):
                for v in manifest_obj["versions"]:
                    url_val = v.get("url", "")
                    if url_val and not url_val.startswith(("http://", "https://")):
                        v["url"] = f"{download_base_url}/{url_val}"
            if download_base_url and isinstance(manifest_obj.get("latest"), dict):
                for url_field in ("url", "latest_url"):
                    url_val = manifest_obj["latest"].get(url_field, "")
                    if url_val and not url_val.startswith(("http://", "https://")):
                        manifest_obj["latest"][url_field] = f"{download_base_url}/{url_val}"

            result = {
                "manifest": manifest_obj,
                "signature_verified": verified,
            }
            cache.set(cache_key, result, PLUGIN_DETAIL_CACHE_TTL)
            return Response(result)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.exception("Failed to fetch plugin manifest from %s", manifest_url)
            return Response(
                {"error": f"Failed to fetch plugin manifest: {e}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )


class PluginInstallFromRepoAPIView(PluginAuthMixin, APIView):
    """Install a plugin from a managed repo by downloading its release zip."""

    @extend_schema(
        description="Download and install a plugin release zip from a managed repository. Verifies SHA256 if provided.",
        request=inline_serializer(name="PluginInstallFromRepoRequest", fields={
            "repo_id": serializers.IntegerField(),
            "slug": serializers.CharField(),
            "version": serializers.CharField(),
            "download_url": serializers.URLField(),
            "sha256": serializers.CharField(required=False, allow_blank=True),
            "min_dispatcharr_version": serializers.CharField(required=False, allow_blank=True),
            "max_dispatcharr_version": serializers.CharField(required=False, allow_blank=True),
            "acknowledge_capabilities": serializers.ListField(
                child=serializers.CharField(), required=False
            ),
            "deny_capabilities": serializers.BooleanField(required=False),
        }),
        responses={
            200: inline_serializer(name="PluginInstallFromRepoResponse", fields={"success": serializers.BooleanField(), "plugin": serializers.DictField()}),
            201: inline_serializer(name="PluginInstallFromRepoCreated", fields={"success": serializers.BooleanField(), "plugin": serializers.DictField()}),
            400: inline_serializer(name="PluginInstallFromRepoError", fields={"error": serializers.CharField()}),
        },
    )
    def post(self, request):
        repo_id = request.data.get("repo_id")
        slug = request.data.get("slug")
        version = request.data.get("version")
        download_url = request.data.get("download_url")

        if not all([repo_id, slug, version, download_url]):
            return Response(
                {"error": "repo_id, slug, version, and download_url are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            repo = PluginRepo.objects.get(pk=repo_id)
        except PluginRepo.DoesNotExist:
            return Response(
                {"error": "Repo not found"}, status=status.HTTP_404_NOT_FOUND
            )

        # Version compatibility check against the running Dispatcharr version
        min_version = request.data.get("min_dispatcharr_version")
        max_version = request.data.get("max_dispatcharr_version")
        if min_version or max_version:
            from version import __timestamp__, __version__ as app_version
            try:
                is_dev_build = __timestamp__ is not None
                if not app_version_meets_minimum(app_version, min_version, is_dev_build=is_dev_build):
                    return Response(
                        {"error": f"This plugin version requires Dispatcharr {min_version} or newer (you have {app_version})"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if not app_version_meets_maximum(
                    app_version,
                    max_version,
                    min_version=min_version,
                    is_dev_build=is_dev_build,
                ):
                    return Response(
                        {"error": f"This plugin version requires Dispatcharr {max_version} or older (you have {app_version})"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            except (ValueError, TypeError):
                logger.warning("Failed to parse version constraints: min=%s, max=%s", min_version, max_version)

        pm = PluginManager.get()
        existing_config = PluginConfig.objects.filter(source_repo=repo, slug=slug).exists()
        with _plugin_mutation_lock(pm.plugins_dir):
            existing_cfg = PluginConfig.objects.filter(source_repo=repo, slug=slug).first()
            # Download and apply as one operation so a completed delete cannot be
            # followed by an update that recreates its managed configuration.
            if existing_config and existing_cfg is None:
                return Response(
                    {"error": "Plugin was deleted while its update was pending"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            try:
                resp = get_with_validated_redirects(
                    download_url,
                    timeout=60,
                    stream=True,
                    allow_private=False,
                    allow_loopback=False,
                    headers=_plugin_download_headers(),
                )
                resp.raise_for_status()
            except ValueError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            except Exception:
                logger.exception("Failed to download plugin from %s", download_url)
                return Response(
                    {"error": "Failed to download plugin. Check the URL and try again."},
                    status=status.HTTP_502_BAD_GATEWAY,
                )

            expected_sha256 = request.data.get("sha256", "").lower().strip()
            hasher = hashlib.sha256() if expected_sha256 else None
            try:
                with tempfile.NamedTemporaryFile(suffix=".zip") as tmp_file:
                    total = 0
                    for chunk in resp.iter_content(chunk_size=8192):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_PLUGIN_IMPORT_BYTES:
                            return Response({"error": "Download is too large"}, status=status.HTTP_400_BAD_REQUEST)
                        if hasher is not None:
                            hasher.update(chunk)
                        tmp_file.write(chunk)

                    if expected_sha256 and hasher.hexdigest() != expected_sha256:
                        logger.warning("SHA256 mismatch for plugin '%s' from %s", slug, download_url)
                        return Response(
                            {"error": "SHA256 integrity check failed - download discarded. The file may be corrupted or tampered with."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )

                    tmp_file.flush()
                    managed_configs, overwrite_cfg, existing_cfg = _managed_install_target(tmp_file, repo, slug)
                    effective_capabilities = _effective_capabilities_from_zip(tmp_file)
                    unacknowledged_capabilities = (
                        sorted(set(effective_capabilities) - set(existing_cfg.acknowledged_capabilities or []))
                        if existing_cfg and existing_cfg.enabled
                        else []
                    )
                    acknowledged_capabilities = request.data.get("acknowledge_capabilities", [])
                    if not isinstance(acknowledged_capabilities, list):
                        acknowledged_capabilities = []
                    acknowledged_capabilities = {
                        capability for capability in acknowledged_capabilities if isinstance(capability, str)
                    }

                    if unacknowledged_capabilities and _parse_bool(request.data.get("deny_capabilities")) is True:
                        try:
                            pm.stop_plugin(existing_cfg.key, reason="capability_update_denied")
                        except Exception:
                            logger.exception("Failed to stop plugin '%s' after capability update denial", existing_cfg.key)
                        existing_cfg.enabled = False
                        existing_cfg.acknowledged_capabilities = []
                        existing_cfg.save(update_fields=["enabled", "acknowledged_capabilities", "updated_at"])
                        pm.discover_plugins(changed_keys=[existing_cfg.key])
                        return Response({
                            "success": False,
                            "capability_confirmation_denied": True,
                            "plugin": next(
                                (plugin for plugin in pm.list_plugins() if plugin.get("key") == existing_cfg.key),
                                {"key": existing_cfg.key, "enabled": False, "acknowledged_capabilities": []},
                            ),
                        })

                    if unacknowledged_capabilities and not set(unacknowledged_capabilities).issubset(acknowledged_capabilities):
                        return Response(
                            {
                                "success": False,
                                "error_code": "capability_confirmation_required",
                                "capabilities": describe_capabilities(unacknowledged_capabilities),
                            },
                            status=status.HTTP_409_CONFLICT,
                        )

                    tmp_file.flush()
                    tmp_file.seek(0)
                    response = _finish_managed_plugin_install(
                        pm, tmp_file, repo, slug, version, bool(request.data.get("prerelease", False)),
                        managed_configs, overwrite_cfg, unacknowledged_capabilities,
                    )
                    return response
            finally:
                resp.close()


class PluginRepoSettingsAPIView(PluginAuthMixin, APIView):
    """Get/update plugin repo refresh settings (interval in hours, 0=disabled)."""

    @extend_schema(
        description="Get the plugin repository refresh interval setting.",
        responses={200: inline_serializer(name="PluginRepoSettingsResponse", fields={"refresh_interval_hours": serializers.IntegerField()})},
    )
    def get(self, request):
        from core.models import CoreSettings
        try:
            obj = CoreSettings.objects.get(key="plugin_repo_settings")
            return Response(obj.value)
        except CoreSettings.DoesNotExist:
            return Response({"refresh_interval_hours": 6})

    @extend_schema(
        description="Update the plugin repository refresh interval (hours). Set to 0 to disable automatic refresh.",
        request=inline_serializer(name="PluginRepoSettingsRequest", fields={"refresh_interval_hours": serializers.IntegerField()}),
        responses={200: inline_serializer(name="PluginRepoSettingsUpdated", fields={"refresh_interval_hours": serializers.IntegerField()})},
    )
    def put(self, request):
        from core.models import CoreSettings
        from core.scheduling import create_or_update_periodic_task, delete_periodic_task
        from .tasks import PLUGIN_REPO_REFRESH_TASK_NAME

        interval = request.data.get("refresh_interval_hours", 6)
        try:
            interval = int(interval)
            if interval < 0:
                interval = 0
        except (TypeError, ValueError):
            interval = 6

        obj, _ = CoreSettings.objects.update_or_create(
            key="plugin_repo_settings",
            defaults={
                "name": "Plugin Repo Settings",
                "value": {"refresh_interval_hours": interval},
            },
        )

        if interval == 0:
            delete_periodic_task(PLUGIN_REPO_REFRESH_TASK_NAME)
        else:
            create_or_update_periodic_task(
                task_name=PLUGIN_REPO_REFRESH_TASK_NAME,
                celery_task_path="apps.plugins.tasks.refresh_plugin_repos",
                interval_hours=interval,
                enabled=True,
            )

        return Response(obj.value)
