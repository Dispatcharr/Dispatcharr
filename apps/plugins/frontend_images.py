"""Bounded image loading for isolated plugin pages."""
import base64
import time
from urllib.parse import urljoin, urlsplit

from core.http_security import get_ssrf_safe
from core.image_proxy import serve_local_or_remote_image, sniff_image_content_type

MAX_IMAGE_BYTES = 1024 * 1024
IMAGE_TYPES = frozenset(('image/png', 'image/jpeg', 'image/gif', 'image/webp'))


def _external_image(url):
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError('Invalid image URL')
    for _ in range(4):
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError('Invalid image URL')
        response = get_ssrf_safe(url, timeout=(3, 5), stream=True, allow_private=False, allow_loopback=False, require_global=True)
        if response.status_code not in (301, 302, 303, 307, 308):
            return response
        try:
            location = response.headers.get('Location')
        finally:
            response.close()
        if not location:
            raise ValueError('Invalid image redirect')
        url = urljoin(url, location)
    raise ValueError('Too many image redirects')


def load_image(source):
    """Return a safe raster data URL; never return remote HTML or SVG."""
    if not isinstance(source, dict):
        raise ValueError('Invalid image source')
    kind = source.get('type')
    if kind == 'url' and set(source) == {'type', 'url'}:
        response = _external_image(source['url'])
        try:
            if response.status_code != 200:
                raise ValueError('Image unavailable')
            body = bytearray()
            deadline = time.monotonic() + 10
            for chunk in response.iter_content(chunk_size=8192):
                body.extend(chunk)
                if len(body) > MAX_IMAGE_BYTES or time.monotonic() > deadline:
                    raise ValueError('Image too large or slow')
        finally:
            response.close()
    elif kind == 'logo' and set(source) == {'type', 'id'} and type(source['id']) is int and source['id'] > 0:
        from apps.channels.models import Logo
        logo = Logo.objects.filter(id=source['id']).first()
        if logo is None:
            raise ValueError('Image unavailable')
        response = serve_local_or_remote_image(logo.url, log_label='plugin page image')
        try:
            if response.status_code != 200:
                raise ValueError('Image unavailable')
            body = bytearray()
            chunks = response.streaming_content if response.streaming else (response.content,)
            for chunk in chunks:
                body.extend(chunk)
                if len(body) > MAX_IMAGE_BYTES:
                    raise ValueError('Image too large')
        finally:
            response.close()
    else:
        raise ValueError('Invalid image source')
    image_type = sniff_image_content_type(bytes(body))
    if image_type not in IMAGE_TYPES:
        raise ValueError('Unsupported image type')
    return f'data:{image_type};base64,{base64.b64encode(body).decode("ascii")}'
