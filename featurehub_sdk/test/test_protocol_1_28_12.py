# featurehub-protocol.yaml 1.28.12: each test names the conformance check or rule it is for
import asyncio
import json
import logging
import threading
import time
from unittest import TestCase

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.test import test_protocol_1_22 as before  # not its test cases, or they would run again
from featurehub_sdk.test import test_protocol_1_28_6 as afresh
from featurehub_sdk.test import test_protocol_1_28_9 as stores
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm
from featurehub_sdk.test.test_protocol_1_28_10 import _config, _Own

LONGEST = 1.2  # a second at most, and what the rest takes


# a listener that is busy until it is released
class _Busy:
    def __init__(self, test, when=lambda *args: True):
        self.when, self.in_it, self.release = when, threading.Event(), threading.Event()
        test.addCleanup(self.release.set)

    def __call__(self, *args):
        if self.when(*args):
            self.in_it.set()
            self.release.wait(10)


def _ready(readiness):
    return readiness == Readiness.Ready


# no_locks: nothing is left waiting for a listener to finish
class NothingWaitsTest(afresh._ShortIntervals):
    def _in_time(self, action, longest=LONGEST):
        done, errors = threading.Event(), []

        def run():
            try:
                action()
            except Exception as err:
                errors.append(err)
            done.set()
        started = time.monotonic()
        threading.Thread(target=run, daemon=True).start()
        self.assertTrue(done.wait(6), 'it hung')
        self.assertEqual(errors, [])
        self.assertLess(time.monotonic() - started, longest)

    def test_starting(self):
        def events(handler):
            return 200, b'event: features\ndata: ' + json.dumps([_f()]).encode() + b'\n\n'
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                if streaming:
                    config = FeatureHubConfig(before._Hub(self, events, 'text/event-stream').url, [CLIENT_KEY],
                                              edge_provider=lambda r, k, u: StreamingEdgeClient(u, k, r))
                    self.addCleanup(config.close)
                else:
                    config = before._polling(self, before._Hub(self), CLIENT_KEY, interval=30)
                config.repository().register_readiness_listener(_Busy(self, _ready))
                self._in_time(lambda: asyncio.run(config.init(wait_for_ready=5)))
                self.assertEqual(config.repository().readiness, Readiness.Ready)

    # what another thread does while polling's features are being told
    def test_while_polling(self):
        for passive in (False, True):
            hub = before._Hub(self)
            config = before._polling(self, hub, interval=30, passive=passive)
            context = _orm(config)
            busy = _Busy(self, _ready)
            config.repository().register_readiness_listener(busy)
            threading.Thread(target=context.build_sync, daemon=True).start()
            self.assertTrue(busy.in_it.wait(5))
            with self.subTest('the plan changes', passive=passive):
                self._in_time(lambda: _orm(config, 'paid').build_sync())
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
            with self.subTest('closed', passive=passive):
                self._in_time(config.close)

    # polling, and the store's writes, go on
    def test_the_sdks_own_work(self):
        redis = stores._Store()
        redis.addCleanup = self.addCleanup
        before.RedisTest.setUp(redis)
        hub = before._Hub(self, lambda handler: (200, [{'id': 'e', 'features': [_f(version=len(hub.contexts))]}]))
        config = before._polling(self, hub, before.KEY, interval=0.02)
        store = RedisFeatureStore(redis.redis, backoff=0)
        config.add_store(store)
        busy = _Busy(self)
        config.repository().register_features_changed_listener(busy)
        asyncio.run(config.init(wait_for_ready=5))
        self.assertTrue(busy.in_it.wait(5))
        requests = len(hub.contexts)
        self.assertTrue(afresh._until(lambda: len(hub.contexts) > requests + 5, 2))
        self.assertTrue(afresh._until(lambda: redis._stored() >= [f'1:{requests + 3}:ling-orm'], 2))
        # or FeatureHub's next set, which doesn't have it, would remove what the other process stores
        edge = config.get_or_create_edge_service()
        edge.update_interval(0)
        self.assertTrue(afresh._until(lambda: edge._worker is None))
        store.flush()
        redis._others_write(_f(version=100000), _f(key='tofu', fid='2'))
        self._in_time(store.refresh)  # and it gives the repository what another process stored
        self.assertEqual(config.repository().feature('tofu').get_version, 1)
        self._in_time(config.close)

    # the store's thread is telling a listener of what another process stored
    def test_with_a_store(self):
        for action in ('close', 'flush', 'refresh', 'attach'):
            with self.subTest(action):
                redis = stores._Store()
                redis.addCleanup = self.addCleanup
                before.RedisTest.setUp(redis)
                redis._others_write(stores.LING)
                busy = _Busy(self)
                redis.repo.register_feature_listener('ling', busy)
                if action == 'attach':
                    self._in_time(redis._attach)
                    continue
                busy.when = lambda feature: feature.get_version == 2
                store = redis._attach(refresh_interval=0.02)
                redis._others_write(dict(stores.LING, version=2, value='always wonder'))
                self.assertTrue(busy.in_it.wait(5))
                self._in_time(getattr(store, action))

    # the listener itself reads a flag with passive polling, or changes the plan
    def test_the_listener_itself(self):
        for change in (False, True):
            with self.subTest(change=change):
                hub = before._Hub(self)
                config = before._polling(self, hub, interval=0.01, passive=True)
                context, took, read = _orm(config), [], []

                def listener(readiness):
                    if readiness == Readiness.Ready and not took:
                        started = time.monotonic()
                        took.append(0)
                        if change:
                            context.attribute_values('plan', 'paid').build_sync()
                        read.append(context.feature('ling-orm').get_string)
                        took.append(time.monotonic() - started)
                config.repository().register_readiness_listener(listener)
                self._in_time(context.build_sync)
                self.assertTrue(afresh._until(lambda: len(took) == 2))
                self.assertLess(took[1], LONGEST)
                self.assertEqual(read, [_header('paid' if change else 'free')])

    # a connection is being made, and what it reports is being told
    def test_a_connection_being_made(self):
        busy = _Busy(self)
        config, _, _ = _config(self, lambda repository: _Own(repository, lambda e: e.repository.notify('failed', None)))
        config.repository().register_connection_failed_listener(busy)
        self._in_time(config.get_or_create_edge_service)

    # a listener blocks the event loop that the context is built on, waiting for something else that runs there
    def test_an_event_loop(self):
        config = before._polling(self, before._Hub(self), interval=30)
        context, got = _orm(config), []

        async def main():
            loop = asyncio.get_running_loop()
            await context.build()

            async def other():
                return 'juad'

            def listener(readiness):
                if readiness == Readiness.Stale:
                    got.append(asyncio.run_coroutine_threadsafe(other(), loop).result(5))
            config.repository().register_readiness_listener(listener)
            await context.attribute_values('plan', 'paid').build()
        self._in_time(lambda: asyncio.run(main()))
        self.assertEqual(got, ['juad'])
        self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))

    # loggers: one that waits for another thread that uses the repository
    def test_a_logger(self):
        repository, hung = FeatureHubRepository(), []

        class Waits(logging.Handler):
            def emit(self, record):
                thread = threading.Thread(target=lambda: repository.feature('chago'), daemon=True)
                thread.start()
                thread.join(1)
                hung.append(thread.is_alive())
        handler = Waits()
        log = logging.getLogger('featurehub_sdk')
        log.addHandler(handler)
        self.addCleanup(log.removeHandler, handler)
        repository.notify('features', 'pastry')
        self.assertEqual(hung, [False])

    # nor does the redis store's
    def test_a_logger_and_the_store(self):
        for problem in ('unreadable', 'write'):
            with self.subTest(problem):
                redis, hung = stores._Store(), []
                redis.addCleanup = self.addCleanup
                before.RedisTest.setUp(redis)
                store = redis._attach()

                class Waits(logging.Handler):
                    def emit(self, record):
                        log.removeHandler(self)  # or the other thread would wait for this handler itself
                        thread = threading.Thread(target=store.refresh, daemon=True)
                        redis.redis.down = False
                        thread.start()
                        thread.join(1)
                        hung.append(thread.is_alive())
                handler, log = Waits(), logging.getLogger('featurehub_sdk')
                log.addHandler(handler)
                self.addCleanup(log.removeHandler, handler)
                if problem == 'write':
                    redis.redis.down = True
                    redis.repo.notify('features', [_f()])
                    store.flush()
                else:
                    redis.redis.set(store._features_key, 'juad')
                    redis.redis.set(store._sha_key, 'char-siu')
                    store.refresh()
                self.assertEqual(hung, [False])


class OwnConnectionTest(TestCase):
    # it has answered, so it isn't told the same context again
    def test_told_once(self):
        for source in ('nothing', 'store', 'made first', 'replaced'):
            for later in (False, True):
                with self.subTest(source, later=later):
                    made = []

                    class Own(_Own):
                        async def context_change(self, header, attributes=None):
                            if not later:
                                return await super().context_change(header, attributes)
                            self.told.append(header)
                            receiver = self.repository.receiver_for_context(header)
                            threading.Timer(0.05, receiver.notify, ('features', [_f(header)])).start()

                    def make(repository):
                        made.append(Own(repository))
                        return made[-1]
                    config, provider, _ = _config(self, make, key=SERVER_KEY)
                    if source == 'store':
                        config.repository().replace_features([_f('tofu')], 'redis-store')
                    elif source == 'made first':
                        asyncio.run(config.init())
                    context = _orm(config)
                    if source == 'replaced':
                        context.build_sync()
                        config.edge_service_provider(provider)
                    context.build_sync()
                    value = _header('free')
                    self.assertTrue(afresh._until(lambda: context.feature('ling-orm').get_string == value))
                    for again in (context, _orm(config)):
                        again.build_sync()
                        asyncio.run(again.build())
                    asyncio.run(config.init())
                    self.assertEqual(made[-1].told, [value])

    # superseded: the older one finishes being made once the newer one is in use
    def test_the_older_finishes_late(self):
        for reports in (None, 'failed', 'stale', 'features', 'raises'):
            with self.subTest(reports):
                making, release, made = threading.Event(), threading.Event(), []

                def older(repository):
                    making.set()
                    release.wait(5)
                    if reports == 'raises':
                        raise ValueError('no juad today')
                    made.append(_Own(repository))
                    if reports == 'stale':
                        repository.mark_environment_stale()
                    elif reports:
                        repository.notify(reports, [_f('tofu', version=9)] if reports == 'features' else None)
                    return made[-1]
                config, provider, _ = _config(self, older, _Own, key=SERVER_KEY)
                got = []
                thread = threading.Thread(target=lambda: got.append(config.get_or_create_edge_service()), daemon=True)
                thread.start()
                self.assertTrue(making.wait(5))
                config.edge_service_provider(provider)
                newest = config.get_or_create_edge_service()
                context = _orm(config).build_sync()
                release.set()
                thread.join(5)
                self.assertEqual(got, [newest])
                self.assertIs(config.get_or_create_edge_service(), newest)
                self.assertEqual(([e.closed for e in made], newest.closed), ([] if reports == 'raises' else [1], 0))
                self.assertEqual(config.repository().readiness, Readiness.Ready)
                self.assertFalse(config.repository().connection_failed)
                self.assertEqual(context.feature('ling-orm').get_string, _header('free'))


class ListenerThreadTest(TestCase):
    # quick listeners have been told by the time notify() returns, in order
    def test_told_before_it_returns(self):
        repository, told = FeatureHubRepository(), []
        repository.register_readiness_listener(told.append)
        repository.register_features_changed_listener(told.append)
        for version in range(1, 200):
            repository.notify('features', [_f(version=version)])
            self.assertEqual(told[-1], ['ling-orm'] if version > 1 else Readiness.Ready)

    # a listener's own changes are told before its call returns too
    def test_a_listener_changes_something(self):
        repository, told = FeatureHubRepository(), []

        def first(keys):
            told.append('first')
            if len(told) == 1:
                repository.notify('feature', _f(version=3))
                told.append('changed')
        repository.notify('features', [_f()])
        repository.register_features_changed_listener(first)
        repository.notify('feature', _f(version=2))
        self.assertEqual(told, ['first', 'first', 'changed'])
