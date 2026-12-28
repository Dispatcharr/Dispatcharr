"""Process-local serving role used for best-effort plugin placement."""

import os

_web_pid = None


def activate_web():
    """Mark this process as serving web traffic, excluding a uWSGI master."""
    global _web_pid
    try:
        import uwsgi
    except ImportError:
        pass
    else:
        if uwsgi.worker_id() <= 0:
            # With uWSGI preload, application import occurs in the master.
            # Native uWSGI forks need its own post-fork hook.
            from uwsgidecorators import postfork
            postfork(activate_web)
            return
    _web_pid = os.getpid()


def is_web():
    """An inherited role is never valid in a forked process."""
    return _web_pid == os.getpid()
