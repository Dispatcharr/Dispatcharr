"""Database lifecycle protection for plugin page commands."""
from contextlib import contextmanager
import logging

from django.db import connections, transaction

logger = logging.getLogger(__name__)


@contextmanager
def protect_page_transactions():
    """Defer explicit connection cleanup while a page transaction is active.

    Connection wrappers are local to the current Django execution context. A
    helper called by a plugin may close its wrapper even though its caller owns
    an atomic block. Defer that cleanup until the page handler has finished.
    Actual database failures still propagate and are not retried or suppressed.
    """
    guarded = []
    try:
        for db in connections.all():
            original_close = db.close
            previous_override = db.__dict__.get('close')
            had_override = 'close' in db.__dict__
            state = {'pending': False}

            def close(*args, _db=db, _original=original_close, _state=state, **kwargs):
                if _db.in_atomic_block:
                    _state['pending'] = True
                    logger.warning('Deferred database connection cleanup during a plugin page transaction')
                    return None
                return _original(*args, **kwargs)

            db.close = close
            guarded.append((db, original_close, state, had_override, previous_override))
        yield
    finally:
        for db, original_close, state, had_override, previous_override in reversed(guarded):
            if had_override:
                db.close = previous_override
            else:
                del db.close
            if state['pending']:
                if db.in_atomic_block:
                    transaction.on_commit(original_close, using=db.alias)
                else:
                    original_close()
