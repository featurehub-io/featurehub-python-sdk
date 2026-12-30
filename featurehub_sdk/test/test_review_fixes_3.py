# problems found in the third review of 2.0.0 (PR 28), each with the check that failed before its fix
import asyncio
import json
import os
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk import yaml_store
from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_store import FeatureStore
from featurehub_sdk.feature_updater import FeatureUpdateOutcome, FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig, FeatureHubNotReadyError
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_request import FetchOutcome, PollingRequest
from featurehub_sdk.snapshot_request import SnapshotRequest
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.yaml_store import LocalYamlFeatureStore
from featurehub_sdk.test.test_review_fixes_2 import CLIENT_KEY, SERVER_KEY, _Server, _body, _f, run_threads


def _send(connection, status, body):
    connection.sendall(b'HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s'
                       % (status, len(body), body))


# the timeout is for the whole response, its headers included
class SlowHeadersTest(TestCase):
    def test_headers_that_never_end(self):
        def serve(connection, number):
            connection.sendall(b'HTTP/1.1 200 OK\r\n')
            while not server.done.wait(0.05):
                connection.sendall(b'X-Kwong: pastry\r\n')
        server = _Server(self, serve)
        with patch.dict(os.environ, {'FEATUREHUB_POLLING_REQ_TIMEOUT': '400ms'}):
            poll = PollingRequest(server.url, [CLIENT_KEY], FeatureHubRepository())
            snapshot = SnapshotRequest(server.url + '/features', FeatureHubRepository())
        updater = FeatureUpdater(server.url, CLIENT_KEY, timeout=0.4)
        took = []

        def check(call, expected):
            started = time.monotonic()
            self.assertEqual(call().outcome, expected)
            took.append(time.monotonic() - started)
        run_threads(lambda: check(lambda: poll.fetch(lambda: True), FetchOutcome.FAILED),
                    lambda: check(lambda: snapshot.fetch(lambda: True), FetchOutcome.FAILED),
                    lambda: check(lambda: updater.update('ling-orm', lock=True), FeatureUpdateOutcome.FAILED), timeout=3)
        self.assertTrue(all(0.3 < t < 1.5 for t in took), took)
        self.assertEqual(server.count, 3)

    def test_the_next_request_works(self):
        def serve(connection, number):
            if number == 1:
                connection.sendall(b'HTTP/1.1 200 OK\r\n')
                while not server.done.wait(0.05):
                    connection.sendall(b'X-Kwong: pastry\r\n')
            _send(connection, b'200 OK', _body(_f()))
        server = _Server(self, serve)
        with patch.dict(os.environ, {'FEATUREHUB_POLLING_REQ_TIMEOUT': '300ms'}):
            request = PollingRequest(server.url, [CLIENT_KEY], FeatureHubRepository())
        outcomes = []
        run_threads(lambda: outcomes.extend(request.fetch(lambda: True).outcome for _ in range(2)), timeout=3)
        self.assertEqual(outcomes, [FetchOutcome.FAILED, FetchOutcome.FEATURES])

    # a deadline that has been met can't end a later request on the same connection
    def test_a_connection_that_is_used_again(self):
        def serve(connection, number):
            _send(connection, b'200 OK', _body(_f()))
            while connection.recv(65536):
                time.sleep(0.2)
                _send(connection, b'200 OK', _body(_f()))
        server = _Server(self, serve)
        with patch.dict(os.environ, {'FEATUREHUB_POLLING_REQ_TIMEOUT': '300ms'}):
            request = PollingRequest(server.url, [CLIENT_KEY], FeatureHubRepository())
        self.assertEqual([request.fetch(lambda: True).outcome for _ in range(5)], [FetchOutcome.FEATURES] * 5)
        self.assertEqual(server.count, 1)


# a proxy may pass the stream on without chunks, ended by closing the connection
class UnchunkedStreamTest(TestCase):
    def test_events_are_used_as_they_arrive(self):
        def serve(connection, number):
            connection.sendall(b'HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\n\r\n')
            text = json.dumps([_f('หลิงหลิง')], ensure_ascii=False).encode()
            for part in (b'event: features\r\ndata: ' + text[:-30], text[-30:] + b'\r', b'\n\r', b'\n'):
                connection.sendall(part)
                time.sleep(0.05)
            more.wait(5)
            connection.sendall(b'event: feature\ndata: ' + json.dumps(_f('omu&co', version=2)).encode() + b'\n\n')
            server.done.wait(10)
        more, server = threading.Event(), _Server(self, serve)
        repo = FeatureHubRepository()
        client = StreamingEdgeClient(server.url, [CLIENT_KEY], repo)
        self.addCleanup(client.close)
        asyncio.run(client.poll())
        self.assertEqual(repo.wait_for_ready(3), Readiness.Ready)
        self.assertEqual(repo.feature('ling-orm').get_string, 'หลิงหลิง')
        more.set()
        until = time.monotonic() + 3
        while repo.feature('ling-orm').get_string != 'omu&co' and time.monotonic() < until:
            time.sleep(0.01)
        self.assertEqual(repo.feature('ling-orm').get_string, 'omu&co')
        thread = client._streaming_thread
        client.close()
        thread.join(2)
        self.assertFalse(thread.is_alive())


class PassiveOnceTest(TestCase):
    def test_init_asks_again_with_an_interval_of_0(self):
        def serve(connection, number):
            _send(connection, *((b'503 Busy', b'') if number == 1 else (b'200 OK', _body(_f()))))
        for key in (CLIENT_KEY, SERVER_KEY):
            server = _Server(self, serve)
            config = FeatureHubConfig(server.url, [key])
            self.addCleanup(config.close)
            config.use_polling_edge_service(0, passive=True)
            with self.assertRaises(FeatureHubNotReadyError):
                asyncio.run(config.init(wait_for_ready=0.2))
            config.repository().feature('ling-orm').get_string
            config.new_context().feature('ling-orm').get_string  # reading never asks again
            time.sleep(0.1)
            self.assertEqual(server.count, 1)
            asyncio.run(config.init(wait_for_ready=3))
            self.assertEqual(server.count, 2)
            self.assertEqual(config.repository().feature('ling-orm').get_string, 'kwong')


# a store that can be attached again: what matters is that nothing closes it once a new init() has attached it
class _Store(FeatureStore):
    def __init__(self):
        self.is_attached = False
        self.attaching, self.go = threading.Event(), threading.Event()
        self.closing, self.close_go = threading.Event(), threading.Event()
        self.attaches = self.closes = 0
        self.slow_close = 0  # the close() to hold up

    async def attach(self, target):
        self.attaches += 1
        if self.attaches == 1:
            self.attaching.set()
            await asyncio.to_thread(self.go.wait, 5)
        self.is_attached = True

    def close(self):
        self.closes += 1
        if self.closes == self.slow_close:
            self.closing.set()
            self.close_go.wait(5)
        self.is_attached = False


class RestartTest(TestCase):
    def _config(self, store):
        server = _Server(self, lambda connection, n: _send(connection, b'200 OK', _body(_f())))
        config = FeatureHubConfig(server.url, [CLIENT_KEY])
        self.addCleanup(config.close)
        config.use_polling_edge_service(0)
        return config.add_store(store) or config

    def _start(self, target):
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread

    # slow_close 1 is config.close()'s own, and 2 is made by the init() that was attaching the store when it was closed
    def test_a_late_close_does_not_undo_a_new_attachment(self):
        for slow_close in (1, 2):
            with self.subTest(slow_close=slow_close):
                store = _Store()
                store.slow_close = slow_close
                config = self._config(store)
                if slow_close == 1:
                    store.go.set()
                    asyncio.run(config.init())
                    old = self._start(config.close)
                else:
                    old = self._start(lambda: asyncio.run(config.init()))
                    self.assertTrue(store.attaching.wait(3))
                    config.close()
                    store.go.set()
                self.assertTrue(store.closing.wait(3))
                new = self._start(lambda: asyncio.run(config.init()))
                new.join(0.3)  # it would have attached by now, if it didn't wait for the close
                store.close_go.set()
                old.join(3)
                new.join(3)
                self.assertFalse(old.is_alive() or new.is_alive())
                self.assertTrue(store.is_attached)
                config.close()
                self.assertFalse(store.is_attached)

    def test_a_store_that_never_finishes_closing_does_not_hold_up_a_timeout(self):
        store = _Store()
        store.slow_close = 1
        store.go.set()
        config = self._config(store)
        asyncio.run(config.init())
        old = self._start(config.close)
        self.assertTrue(store.closing.wait(3))
        started = time.monotonic()
        try:
            asyncio.run(config.init(wait_for_ready=0.3))
        except FeatureHubNotReadyError:
            pass
        self.assertLess(time.monotonic() - started, 1.5)
        store.close_go.set()
        old.join(3)


class SlowYamlTest(TestCase):
    def setUp(self):
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            f.write('flagValues:\n  uni: tofu\n')
        self.addCleanup(os.unlink, f.name)
        self.filename = f.name

    def test_a_slow_file_does_not_hold_up_the_timeout(self):
        server = _Server(self, lambda connection, n: _send(connection, b'200 OK', _body(_f())))
        config = FeatureHubConfig(server.url, [CLIENT_KEY])
        self.addCleanup(config.close)
        config.use_polling_edge_service(0)
        config.add_store(LocalYamlFeatureStore(self.filename))
        go, read = threading.Event(), yaml_store.read_flag_values
        self.addCleanup(go.set)

        def slow(filename):
            go.wait(5)
            return read(filename)
        ticks = []

        async def start():
            async def tick():
                while True:
                    ticks.append(1)
                    await asyncio.sleep(0.02)
            ticking = asyncio.create_task(tick())
            try:
                await config.init(wait_for_ready=0.4)
            finally:
                ticking.cancel()
        with patch.object(yaml_store, 'read_flag_values', slow):
            started = time.monotonic()
            try:
                asyncio.run(start())
            except FeatureHubNotReadyError:
                pass
            self.assertLess(time.monotonic() - started, 1.5)  # asyncio.run() doesn't wait for the read either
            self.assertGreater(len(ticks), 5)
            self.assertEqual(config.repository().wait_for_ready(3), Readiness.Ready)
            go.set()
            time.sleep(0.2)
        # a late read is dropped, rather than replacing FeatureHub's features
        self.assertEqual([f['key'] for f in config.repository().extract_feature_state()], ['ling-orm'])

    def test_it_is_loaded_by_the_time_attach_returns(self):
        config = FeatureHubConfig('http://127.0.0.1:1', [CLIENT_KEY])
        self.addCleanup(config.close)
        store = LocalYamlFeatureStore(self.filename)
        asyncio.run(store.attach(config._store_target()))
        self.assertTrue(store.connected)
        self.assertEqual(config.repository().feature('uni').get_string, 'tofu')
