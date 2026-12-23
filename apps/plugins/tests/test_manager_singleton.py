"""Process and thread isolation for plugin manager leadership."""
import os
import subprocess
import sys
import textwrap
import threading
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from apps.plugins.loader import PluginManager


class ManagerSingletonTests(SimpleTestCase):
    def test_concurrent_get_initializes_only_one_manager(self):
        entered = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        results = []
        errors = []
        initializations = []

        def initialize(instance):
            initializations.append(instance)
            entered.set()
            if not release.wait(5):
                raise RuntimeError('initialization timed out')

        def get_manager(started=None):
            try:
                if started:
                    started.set()
                results.append(PluginManager.get())
            except Exception as exc:
                errors.append(exc)

        with patch.object(PluginManager, '_instance', None), \
             patch.object(PluginManager, '__init__', initialize):
            first = threading.Thread(target=get_manager)
            second = threading.Thread(target=get_manager, args=(second_started,))
            first.start()
            try:
                self.assertTrue(entered.wait(5))
                second.start()
                self.assertTrue(second_started.wait(5))
            finally:
                release.set()
                first.join(5)
                if second.ident is not None:
                    second.join(5)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(initializations), 1)
            self.assertEqual(len(results), 2)
            self.assertIs(results[0], results[1])

    def test_distinct_managers_have_distinct_lease_owners(self):
        with patch.object(PluginManager, '_ensure_leadership_loop_started'), \
             patch('apps.plugins.loader.os.makedirs'):
            first, second = PluginManager(), PluginManager()
        self.assertNotEqual(first.worker_id, second.worker_id)

        client = Mock()
        client.set.side_effect = [True, False, False]
        client.eval.return_value = 0
        first._leader_redis_client = second._leader_redis_client = lambda: client
        self.assertTrue(first.try_acquire_leadership('example'))
        self.assertFalse(second.try_acquire_leadership('example'))

    def test_initialization_failure_allows_retry(self):
        with patch.object(PluginManager, '_instance', None), \
             patch.object(PluginManager, '__init__', side_effect=[RuntimeError('failed'), None]) as initialize:
            with self.assertRaisesRegex(RuntimeError, 'failed'):
                PluginManager.get()
            self.assertIsNotNone(PluginManager.get())
            self.assertEqual(initialize.call_count, 2)

    def test_old_and_new_owner_formats_cannot_release_each_others_leases(self):
        class Lease:
            owner = None

            def set(self, key, owner, **kwargs):
                if self.owner is not None:
                    return False
                self.owner = owner
                return True

            def eval(self, script, key_count, key, owner, *args):
                if self.owner != owner:
                    return 0
                if "DEL" in script:
                    self.owner = None
                return 1

        with patch.object(PluginManager, '_ensure_leadership_loop_started'), \
             patch('apps.plugins.loader.os.makedirs'):
            old, new = PluginManager(), PluginManager()
        old.worker_id = 'host:123'
        new.worker_id = 'host:123:instance-token'
        client = Lease()
        old._leader_redis_client = new._leader_redis_client = lambda: client
        for leader, follower in ((old, new), (new, old)):
            self.assertTrue(leader.try_acquire_leadership('example'))
            self.assertFalse(follower.try_acquire_leadership('example'))
            follower.release_leadership('example')
            self.assertEqual(client.owner, leader.worker_id)
            leader.release_leadership('example')
            self.assertIsNone(client.owner)

    def test_gevent_concurrent_initialization_does_not_block_hub(self):
        script = textwrap.dedent('''
            import sys
            sys.argv = ['manage.py', 'test']
            from gevent import monkey
            monkey.patch_all()
            import django
            django.setup()
            import gevent
            from unittest.mock import patch
            from apps.plugins.loader import PluginManager

            initialized = []
            def initialize(instance):
                initialized.append(instance)
                gevent.sleep(0.01)

            with patch.object(PluginManager, '_instance', None), \\
                 patch.object(PluginManager, '__init__', initialize):
                workers = [gevent.spawn(PluginManager.get) for _ in range(2)]
                gevent.joinall(workers, timeout=3, raise_error=True)
                assert all(worker.ready() for worker in workers)
                assert len(initialized) == 1
                assert workers[0].value is workers[1].value

            native_thread = monkey.get_original('threading', 'Thread')
            native_event = monkey.get_original('threading', 'Event')
            started, release = native_event(), native_event()
            initialized, results = [], []
            def initialize_in_thread(instance):
                initialized.append(instance)
                started.set()
                assert release.wait(3)
            with patch.object(PluginManager, '_instance', None), \\
                 patch.object(PluginManager, '__init__', initialize_in_thread):
                threads = [native_thread(target=lambda: results.append(PluginManager.get()), daemon=True) for _ in range(2)]
                threads[0].start()
                assert started.wait(3)
                threads[1].start()
                release.set()
                for thread in threads:
                    thread.join(3)
                assert all(not thread.is_alive() for thread in threads)
                assert len(initialized) == 1 and len(results) == 2 and results[0] is results[1]
        ''')
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @skipUnless(hasattr(os, 'fork') and hasattr(os, 'register_at_fork'), 'requires POSIX fork hooks')
    def test_forked_child_discards_manager_and_locked_singleton_lock(self):
        # Isolate the fork from the test runner and bound a broken child with a timeout.
        script = textwrap.dedent('''
            import os, sys
            sys.argv = ['manage.py', 'test']
            if os.environ.get('PLUGIN_TEST_GEVENT_FORK') == '1':
                from gevent import monkey
                monkey.patch_all()
            import django
            django.setup()
            from unittest.mock import patch
            from apps.plugins.loader import PluginManager

            with patch.object(PluginManager, '_ensure_leadership_loop_started'), \\
                 patch('apps.plugins.loader.os.makedirs'):
                parent = PluginManager.get()
                parent._leadership_state['example'] = 'leader'
                parent._leadership_thread_started = True
                parent.release_leadership = lambda key: (_ for _ in ()).throw(AssertionError('released parent lease'))
                read_fd, write_fd = os.pipe()
                PluginManager._instance_lock.acquire()
                pid = os.fork()
                if pid == 0:
                    os.close(read_fd)
                    try:
                        child = PluginManager.get()
                        assert child is not parent
                        assert child.worker_id != parent.worker_id
                        assert f':{os.getpid()}:' in child.worker_id
                        assert child._leadership_state == {}
                        assert not child._leadership_thread_started
                        os.write(write_fd, b'ok')
                    finally:
                        os._exit(0)
                os.close(write_fd)
                PluginManager._instance_lock.release()
                result = os.read(read_fd, 100)
                os.waitpid(pid, 0)
                assert result == b'ok', result
        ''')
        for patched in ('0', '1'):
            with self.subTest(gevent=patched):
                env = {**os.environ, 'PLUGIN_TEST_GEVENT_FORK': patched}
                result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=20, env=env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
