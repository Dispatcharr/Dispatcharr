#It checks whether DRM passthrough is enabled and whether the default and channel stream profiles allow it. It then returns the original provider URL and #KODIPROP DRM directives from the same stream, while respecting the user’s allowed M3U profiles.
from core.models import CoreSettings, StreamProfile


def drm_default_profile():
    settings = CoreSettings.get_stream_settings()
    profile_id = settings.get("default_stream_profile")
    if settings.get("drm_passthrough") is not True or not profile_id:
        return None

    profile = StreamProfile.objects.filter(pk=profile_id).first()
    if profile and (profile.is_proxy() or profile.is_redirect()):
        return profile
    return None


def drm_source(channel, default_profile, allowed_profiles, *, ordered_streams=None):
    """Return the provider URL, player directives, and metadata for the selected source."""
    if default_profile is None:
        return None
    profile = channel.effective_stream_profile_obj or default_profile
    if not (profile.is_proxy() or profile.is_redirect()):
        return None

    from apps.proxy.live_proxy.url_utils import _resolve_live_stream_url

    if ordered_streams is None:
        ordered_streams = channel.streams.all()

    for stream in ordered_streams:
        url = stream.url
        if allowed_profiles is not None:
            profiles = allowed_profiles.get(stream.m3u_account_id) or []
            if not profiles:
                continue
            account = profiles[0].m3u_account or stream.m3u_account
            if account is None:
                continue
            url = _resolve_live_stream_url(stream, account, profiles[0])
            if not url:
                continue

        # Only the selected source can supply the directives for this URL.
        properties = stream.custom_properties
        if not isinstance(properties, dict) or not url or not url.startswith(("http://", "https://")):
            return None
        directives = properties.get("kodi_props")
        if not isinstance(directives, list):
            return None
        directives = [
            line for line in directives
            if isinstance(line, str)
            and line.startswith("#KODIPROP:inputstream.adaptive.")
            and "\n" not in line and "\r" not in line
        ]
        if any(line.split("=", 1)[0].startswith((
            "#KODIPROP:inputstream.adaptive.license_",
            "#KODIPROP:inputstream.adaptive.drm",
        )) for line in directives):
            return url, directives, properties
        return None
    return None
