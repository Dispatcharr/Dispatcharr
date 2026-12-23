"""A uWSGI gevent worker is monkey-patched even when its launcher omitted the options.

Each case runs in a fresh interpreter: patching is process-global and cannot be
undone, so it must not happen inside the test runner.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parent.parent

# Seconds. A snippet imports celery and gevent, so allow for a slow, loaded host
# while still failing promptly if startup ever hangs.
SNIPPET_TIMEOUT = 60

# What uWSGI really exposes: `uwsgi.loop` is the active loop engine as bytes (None
# for the default loop). It is b"gevent" for both `gevent = N` and
# `async = N` + `loop = gevent`, so one fake covers both launch forms.
UWSGI_GEVENT = """
import sys, types
sys.modules["uwsgi"] = types.SimpleNamespace(loop=b"gevent", worker_id=lambda: 1)
"""
UWSGI_PLAIN = """
import sys, types
sys.modules["uwsgi"] = types.SimpleNamespace(loop=None, worker_id=lambda: 1)
"""

# Stands in for Django so importing dispatcharr.wsgi never starts the app (and the
# live proxy). It records whether threading was patched at the moment Django would
# have started.
FAKE_DJANGO_WSGI = """
import sys, types
from gevent import monkey
seen = {}
fake = types.ModuleType("django.core.wsgi")
def get_wsgi_application():
    seen["patched"] = monkey.is_module_patched("threading")
    return object()
fake.get_wsgi_application = get_wsgi_application
sys.modules["django.core.wsgi"] = fake
"""

WARNING = "gevent-early-monkey-patch did not run"


def _run(*blocks):
    """Run the blocks, each dedented on its own, in a fresh interpreter."""
    source = "\n".join(textwrap.dedent(block) for block in blocks)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")])
    )
    result = subprocess.run(
        [sys.executable, "-c", source],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=SNIPPET_TIMEOUT,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"snippet failed ({result.returncode})\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


class GeventPatchModuleTests(SimpleTestCase):
    def test_unpatched_uwsgi_gevent_worker_is_patched_and_warned_once(self):
        result = _run(
            UWSGI_GEVENT,
            """
            from gevent import monkey
            assert not monkey.is_module_patched("threading")
            import dispatcharr.gevent_patch
            assert monkey.is_module_patched("threading")
            assert monkey.is_module_patched("socket")
            import threading
            assert threading.Thread.__module__.startswith("gevent")
            print("patched")
            """,
        )
        self.assertIn("patched", result.stdout)
        self.assertEqual(result.stderr.count(WARNING), 1)

    def test_already_patched_worker_is_left_alone(self):
        result = _run(
            UWSGI_GEVENT,
            """
            from gevent import monkey
            monkey.patch_all()
            import dispatcharr.gevent_patch
            assert monkey.is_module_patched("threading")
            print("unchanged")
            """,
        )
        self.assertIn("unchanged", result.stdout)
        self.assertNotIn(WARNING, result.stderr)

    def test_partially_patched_worker_is_completed(self):
        # Threading alone is not enough: sockets would stay blocking.
        result = _run(
            UWSGI_GEVENT,
            """
            from gevent import monkey
            monkey.patch_thread()
            assert monkey.is_module_patched("threading")
            assert not monkey.is_module_patched("socket")
            import dispatcharr.gevent_patch
            assert monkey.is_module_patched("socket")
            print("completed")
            """,
        )
        self.assertIn("completed", result.stdout)
        self.assertEqual(result.stderr.count(WARNING), 1)

    def test_uwsgi_default_loop_is_not_patched(self):
        result = _run(
            UWSGI_PLAIN,
            """
            from gevent import monkey
            import dispatcharr.gevent_patch
            assert not monkey.is_module_patched("threading")
            print("skipped")
            """,
        )
        self.assertIn("skipped", result.stdout)
        self.assertNotIn(WARNING, result.stderr)

    def test_process_outside_uwsgi_is_not_patched(self):
        result = _run(
            """
            from gevent import monkey
            import dispatcharr.gevent_patch
            assert not monkey.is_module_patched("threading")
            print("skipped")
            """
        )
        self.assertIn("skipped", result.stdout)
        self.assertNotIn(WARNING, result.stderr)


class WsgiModuleTests(SimpleTestCase):
    def test_uwsgi_gevent_worker_is_patched_before_django_starts(self):
        result = _run(
            UWSGI_GEVENT,
            FAKE_DJANGO_WSGI,
            """
            import dispatcharr.wsgi
            assert seen["patched"] is True
            print("ordered")
            """,
        )
        self.assertIn("ordered", result.stdout)
        self.assertEqual(result.stderr.count(WARNING), 1)

    def test_runserver_style_import_is_not_patched(self):
        # manage.py runserver imports dispatcharr.wsgi via WSGI_APPLICATION.
        result = _run(
            FAKE_DJANGO_WSGI,
            """
            import dispatcharr.wsgi
            assert seen["patched"] is False
            print("untouched")
            """,
        )
        self.assertIn("untouched", result.stdout)
        self.assertNotIn(WARNING, result.stderr)
