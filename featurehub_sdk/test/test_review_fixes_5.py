# from the second reviews of PR 29: custom edge services, and threads that overlap as a connection is replaced
import asyncio
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_snapshot import features_sha
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.snapshot_request import SnapshotRequest
from featurehub_sdk.test import test_protocol_1_22 as before  # not its test cases, or they would run again
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm
from featurehub_sdk.test.test_protocol_1_28_10 import _config, _Own


class EqualEdgeServicesTest(TestCase):
    # two that compare equal, as dataclasses do, are two connections all the same
    def test_the_new_one_is_told_the_plan(self):
        made = []

        class Equal(_Own):
            __hash__ = None

            def __eq__(self, other):
                return isinstance(other, Equal)

            async def context_change(self, header, attributes=None):
                if self is made[0] and header == _header('paid'):
                    config.edge_service_provider(provider)
                    config.get_or_create_edge_service()
                await super().context_change(header, attributes)

        def make(repository):
            made.append(Equal(repository))
            return made[-1]
        config, provider, _ = _config(self, make, key=SERVER_KEY)
        context = _orm(config).build_sync()
        context.attribute_values('plan', 'paid').build_sync()
        self.assertEqual(len(made), 2)
        self.assertEqual(made[1].told, [_header('paid')])


class UndoneConnectionTest(TestCase):
    # a listener is still being told of what a connection that could not be made had reported, when another is made
    def test_an_event_of_one_that_was_undone(self):
        repository, telling, release, told = FeatureHubRepository(), threading.Event(), threading.Event(), []

        def slow():
            telling.set()
            release.wait(5)
        repository.register_environment_stale_listener(slow)
        repository.register_environment_stale_listener(lambda: told.append('stale'))
        _, undo = repository.new_connection()
        thread = threading.Thread(target=repository.mark_environment_stale, daemon=True)
        thread.start()
        self.assertTrue(telling.wait(5))
        undo()()
        repository.new_connection()[0]()
        release.set()
        thread.join(5)
        self.assertEqual((told, repository.environment_stale), ([], False))

    # whoever asks for the readiness while a rejected connection is being replaced is told that it is Failed again
    def test_waiting_for_one_that_can_not_be_made(self):
        for how in ('wait', 'listener'):
            with self.subTest(how):
                told, waited, threads = [], [], []

                def broken(repository):
                    def wait():
                        waited.append(repository.wait_for_ready(3))
                    if how == 'listener':
                        repository.register_readiness_listener(told.append)
                    else:
                        threads.append(threading.Thread(target=wait, daemon=True))
                        threads[0].start()
                        time.sleep(0.05)  # it is waiting by then
                    raise ValueError('no juad today')
                config, provider, _ = _config(self, _Own, broken)
                config.get_or_create_edge_service()
                config.repository().notify('failed', None)
                config.edge_service_provider(provider)
                started = time.monotonic()
                with self.assertRaises(ValueError):
                    config.get_or_create_edge_service()
                for thread in threads:
                    thread.join(5)
                if how == 'listener':
                    self.assertEqual(told, [Readiness.NotReady, Readiness.Failed])
                else:
                    self.assertEqual(waited, [Readiness.Failed])
                    self.assertLess(time.monotonic() - started, 2)


class GivenUpWorkerTest(TestCase):
    # the edge service is used again just as its idle worker looks at how long to wait
    def test_it_stops(self):
        hub = before._Hub(self)
        edge = PollingEdgeService(hub.url, [CLIENT_KEY], FeatureHubRepository(), 3600)
        self.addCleanup(edge.close)
        asyncio.run(edge.poll())
        old = edge._worker
        wait, woken, release = edge._wakeup.wait, threading.Event(), threading.Event()

        def slow(timeout):  # the old worker is slow to notice that it was woken
            result = wait(timeout)
            if threading.current_thread() is old:
                woken.set()
                release.wait(5)
            return result
        with patch.object(edge._wakeup, 'wait', slow):
            edge._wakeup.set()  # it goes round once, to be in slow()
            edge._start_afresh()
            asyncio.run(edge.poll())
            edge._wakeup.set()
            woken.wait(1)
            release.set()
            old.join(1)
            self.assertFalse(old.is_alive())


class LateETagTest(TestCase):
    # the last connection's worker is still telling a listener of its features when the edge service is used again
    def test_it_is_not_sent(self):
        for snapshots in (False, True):
            with self.subTest(snapshots=snapshots):
                features, asked = [_f()], []

                def answer(handler):
                    asked.append(handler.headers.get('if-none-match'))
                    end = handler.end_headers
                    handler.end_headers = lambda: (handler.send_header('ETag', '"char-siu"'), end())
                    return 200, {'features': features, 'sha': features_sha(features)} if snapshots else \
                        [{'id': 'e', 'features': features}]
                hub = before._Hub(self, answer)
                repository, telling, release = FeatureHubRepository(), threading.Event(), threading.Event()
                request = SnapshotRequest(hub.url, repository) if snapshots else None
                edge = PollingEdgeService(hub.url, [CLIENT_KEY], repository, 0, request=request)
                self.addCleanup(edge.close)

                def slow(readiness):
                    if readiness == Readiness.Ready and not telling.is_set():
                        telling.set()
                        release.wait(5)
                repository.register_readiness_listener(slow)
                thread = threading.Thread(target=lambda: asyncio.run(edge.poll()), daemon=True)
                thread.start()
                self.assertTrue(telling.wait(5))
                old = edge._worker
                edge._start_afresh()
                release.set()
                old.join(5)
                thread.join(5)
                asyncio.run(edge.poll())
                self.assertEqual(asked, [None, None])
