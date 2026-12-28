"""
WSGI config for dispatcharr project.
"""
import os

# Import for its side effect, and keep it ahead of Django: a uWSGI gevent worker
# whose launcher omitted the gevent patch options must be patched before app
# startup creates the live-proxy threads. A no-op everywhere else.
import dispatcharr.gevent_patch  # noqa: F401

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'dispatcharr.settings')
application = get_wsgi_application()

from dispatcharr.process_role import activate_web
activate_web()
