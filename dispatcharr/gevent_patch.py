"""
Loaded via uWSGI's `import = dispatcharr.gevent_patch` directive, and by
dispatcharr.wsgi so a worker whose launcher omitted the gevent patch options is
still patched before Django starts.

gevent stdlib monkey-patching - replaces blocking socket/threading/os
primitives with gevent-cooperative versions. `gevent-early-monkey-patch = true`
in the ini should already have done this; calling it again is a safe no-op if
it did, and a necessary fallback if it didn't (e.g. older uWSGI build, or a
launcher that never set the option).

Without this, `async_to_sync(channel_layer.group_send)` in send_websocket_update
calls epoll_wait() directly, which blocks the OS thread and freezes all greenlets
on the worker until the call returns. With monkey-patching, select.epoll is
replaced, which breaks asyncio event loop creation in threadpool threads.
send_websocket_update therefore uses a synchronous Redis path in gevent workers
instead of asyncio - see _gevent_ws_send() in core/utils.py.

Unpatched, every live-proxy `threading.Thread` that touches gevent gets its own
hub, and each hub keeps an epoll fd and an eventfd after the thread exits. A
worker that skipped the patch therefore leaks descriptors on every tune-in
until it hits the open-file limit.

psycopg3 uses Python's socket layer for I/O, so monkey.patch_all() provides
gevent compatibility without any additional driver patching.

Only uWSGI gevent workers are patched. dispatcharr.wsgi is also imported by
`manage.py runserver` (through WSGI_APPLICATION), which must stay unpatched.
Celery and Daphne run in separate daemon processes and do not load this module.

Note: this module runs before Django configures logging, so it stamps its own
lines in the collector's grammar rather than logging them.
"""
import sys

from gevent import monkey

from dispatcharr.startup_log import startup_log


def _uwsgi_gevent_enabled():
    """True inside uWSGI running the gevent loop engine.

    `uwsgi.loop` is the active loop engine as bytes, or None for the default
    loop. It is `b"gevent"` for both the `gevent = N` shortcut and
    `async = N` with `loop = gevent`, and it already holds its final value when
    `import =` modules load, in lazy and non-lazy mode alike.
    """
    try:
        import uwsgi
    except ImportError:
        return False
    return getattr(uwsgi, "loop", None) == b"gevent"


# Both are checked, not just threading: the live proxy needs threading patched,
# while a partial patch (threading only) would still leave sockets blocking, and
# patch_all() is what completes it.
if _uwsgi_gevent_enabled() and not all(
    monkey.is_module_patched(name) for name in ("threading", "socket")
):
    startup_log(
        "gevent-early-monkey-patch did not run - applying monkey.patch_all() now.",
        level="WARNING",
        source=__name__,
        stream=sys.stderr,
    )
    monkey.patch_all()
