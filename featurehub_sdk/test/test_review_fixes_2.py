# problems found reviewing 2.0.0 (PR 28), each with the check that failed before its fix
import asyncio
import datetime
import json
import logging
import os
import socket
import tempfile
import threading
import time
from decimal import Decimal
from unittest import TestCase
from unittest.mock import MagicMock, patch

import fakeredis
import redis

from featurehub_sdk.client_context import ClientContext, Readiness, RolloutStrategy, wire_value
from featurehub_sdk.date_times import format_date_time, parse_instant
from featurehub_sdk.feature_snapshot import FeatureSnapshot, FeatureSnapshotFormatError, features_sha, \
    if_none_match_matches
from featurehub_sdk.feature_store import FeatureStore, FeatureStoreTarget
from featurehub_sdk.feature_updater import FeatureUpdateOutcome, FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig, FeatureHubNotReadyError
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.interceptors import InterceptorValue
from featurehub_sdk.polling_edge_service import PollingEdgeService, validate_poll_interval
from featurehub_sdk.polling_request import FetchOutcome, PollingRequest
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.snapshot_request import SnapshotRequest
from featurehub_sdk.strategy_matchers import ApplyFeature
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.yaml_store import LocalYamlValueInterceptor, read_flag_values

CLIENT_KEY = 'default/a1b2c3/ling*orm'
SERVER_KEY = 'default/a1b2c3/lingorm'


def _f(value='kwong', fid='1', version=1, key='ling-orm', **more):
    return {'id': fid, 'key': key, 'type': 'STRING', 'value': value, 'version': version, 'l': False, **more}


def _body(*features):
    return json.dumps([{'id': 'e', 'features': list(features)}]).encode()


def _reply(status=200, data=b'', **headers):
    return MagicMock(status=status, headers=headers, data=data)


# runs each on its own thread, and raises what any of them raised, or if one hasn't finished in time
def run_threads(*targets, timeout=20):
    errors = []

    def run(target):
        try:
            target()
        except BaseException as err:
            errors.append(err)
    threads = [threading.Thread(target=run, args=(t,), daemon=True) for t in targets]
    for thread in threads:
        thread.start()
    until = time.monotonic() + timeout
    for thread in threads:
        thread.join(max(until - time.monotonic(), 0))
    if errors:
        raise errors[0]
    if any(thread.is_alive() for thread in threads):
        raise AssertionError(f'a thread was still running after {timeout}s')


# a server on a plain socket: serve(connection, number) answers each connection once its request has been read
class _Server:
    def __init__(self, test, serve):
        self.count, self.done = 0, threading.Event()
        self._listener = socket.create_server(('127.0.0.1', 0))
        self.url = f'http://127.0.0.1:{self._listener.getsockname()[1]}'

        def one(connection, number):
            with connection:
                try:
                    connection.recv(65536)
                    serve(connection, number)
                except OSError:
                    pass

        def accept():
            while True:
                try:
                    connection, _ = self._listener.accept()
                except OSError:
                    return
                self.count += 1
                threading.Thread(target=one, args=(connection, self.count), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()
        test.addCleanup(self._listener.close)
        test.addCleanup(self.done.set)


class ListenerRegistrationTest(TestCase):
    # the first features arrive while the listener is being registered: after its first look at the readiness, if
    # looking and registering are two steps
    def _race(self, happens, register):
        repo = FeatureHubRepository()
        real, state = repo._lock, {'exits': 0}

        class Lock:
            def __enter__(self):
                return real.__enter__()

            def __exit__(self, *args):
                real.__exit__(*args)
                state['exits'] += 1
                if state['exits'] == 1:
                    happens(repo)
        repo._lock = Lock()
        return register(repo)

    def test_wait_for_ready_returns_when_features_arrive_as_it_registers(self):
        for timeout in (1, None):
            repo, got = FeatureHubRepository(), []
            wait = repo._readiness_changed.wait

            def after_the_first_look(remaining=None):
                threading.Thread(target=repo.notify, args=('features', [_f()]), daemon=True).start()
                return wait(remaining)
            with patch.object(repo._readiness_changed, 'wait', after_the_first_look):
                run_threads(lambda: got.append(repo.wait_for_ready(timeout)), timeout=3)
            self.assertEqual(got, [Readiness.Ready])

    def test_the_last_readiness_told_is_the_current_one(self):
        told = []
        self._race(lambda r: r.notify('features', [_f()]), lambda r: r.register_readiness_listener(told.append))
        self.assertEqual(told[-1], Readiness.Ready)

    def test_connection_events_are_told_exactly_once(self):
        for happens, register in ((lambda r: r.notify('failed', None), 'register_connection_failed_listener'),
                                  (lambda r: r.mark_environment_stale(), 'register_environment_stale_listener')):
            told = []
            repos = []
            self._race(happens, lambda r: (repos.append(r), getattr(r, register)(lambda: told.append(1))))
            deadline = time.monotonic() + 5  # it could not be told while this thread held the lock
            while not told and time.monotonic() < deadline:
                time.sleep(0.005)
            repos[0]._listener_thread.settle()
            self.assertEqual(told, [1], register)


class BadResponsesTest(TestCase):
    def test_features_that_are_not_a_list_change_nothing(self):
        for bad in (b'[{"features": false}]', b'[{"features": 0}]', b'[{"features": ""}]', b'[{"features": {}}]',
                    b'[false]', b'[0]', b'[""]', b'[[]]'):
            repo = FeatureHubRepository()
            repo.notify('features', [_f()])
            request = PollingRequest('http://edge/', [CLIENT_KEY], repo)
            request._http = MagicMock()
            request._http.request.return_value = _reply(data=bad, etag='juad')
            self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.FAILED, bad)
            self.assertEqual(repo.feature('ling-orm').get_string, 'kwong', bad)
            self.assertIsNone(request._etag)

    def test_no_features_and_null_environments_are_allowed(self):
        for good in (b'[]', b'[null]', b'[{}]', b'[{"features": null}]', b'[{"features": []}]'):
            repo = FeatureHubRepository()
            request = PollingRequest('http://edge/', [CLIENT_KEY], repo)
            request._http = MagicMock()
            request._http.request.return_value = _reply(data=good)
            self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.FEATURES, good)
            self.assertEqual(repo.readiness, Readiness.Ready)

    def test_a_snapshot_with_a_bad_strategy_or_version_changes_nothing(self):
        for bad in ('"strategies": [null]', '"strategies": [{"attributes": [null]}]',
                    '"strategies": [{"attributes": 5}]', '"version": 1e400', '"version": NaN'):
            repo = FeatureHubRepository()
            text = json.dumps([_f(), _f(key='fwend', fid='2')])[:-2] + ', ' + bad + '}]'
            with self.assertRaises(FeatureSnapshotFormatError, msg=bad):
                repo.load_feature_snapshot(text)
            self.assertEqual((repo.readiness, repo.extract_feature_state()), (Readiness.NotReady, []))

    def test_an_unusable_feature_does_not_stop_the_others(self):
        for bad in ({'strategies': [None]}, {'strategies': [{'attributes': [None]}]}, {'version': float('inf')},
                    {'version': float('nan')}):
            repo = FeatureHubRepository()
            repo.notify('features', [_f(), {**_f(key='fwend', fid='2'), **bad}, _f(key='uni', fid='3')])
            self.assertEqual(sorted(f['key'] for f in repo.extract_feature_state()), ['ling-orm', 'uni'], bad)
            self.assertEqual(repo.readiness, Readiness.Ready)

    def test_the_etag_of_a_snapshot_that_fails_to_load_is_not_kept(self):
        repo = MagicMock()
        repo.load_feature_snapshot.side_effect = RuntimeError('keep silent')
        request = SnapshotRequest('http://my.app/features', repo)
        request._http = MagicMock()
        request._http.request.return_value = _reply(data=json.dumps([_f()]).encode(), etag='"juad"')
        self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.FAILED)
        repo.load_feature_snapshot.side_effect = None
        self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.FEATURES)
        self.assertNotIn('If-None-Match', request._http.request.call_args.kwargs['headers'])
        request.fetch(lambda: True)
        self.assertEqual(request._http.request.call_args.kwargs['headers']['If-None-Match'], '"juad"')

    def test_commas_inside_an_entity_tag(self):
        self.assertFalse(if_none_match_matches('"other,*,tag"', '"juad"'))
        self.assertFalse(if_none_match_matches('"a,"juad",b"', '"nope"'))
        for header in ('"juad"', 'W/"juad"', '"a,b", "juad"', '"a" , W/"juad" ,"b"', '*', '"a", *', '"ju,ad", "juad"'):
            self.assertTrue(if_none_match_matches(header, '"juad"'), header)
        self.assertTrue(if_none_match_matches('"x", "ju,ad"', '"ju,ad"'))


# the context changes while the old one's features are being applied, and the new one's then fail to come
class ContextChangeTest(TestCase):
    def _change_while_applying(self, config, first):
        repo, edge = config.repository(), config.get_or_create_edge_service()
        request = edge._request
        replies = [first, _reply(503), _reply(503)]
        request._http = MagicMock()
        request._http.request.side_effect = lambda **kw: replies.pop(0)
        changed = []
        real = repo.notify

        def notify(status, data, *args, **kwargs):
            if status == 'features' and not changed:
                changed.append(threading.Thread(
                    target=lambda: config.new_context().user_key('orm').attribute_values('plan', 'gold').build_sync(), daemon=True))
                changed[0].start()
                until = time.monotonic() + 5
                while request.context != 'plan=gold,userkey=orm' and time.monotonic() < until:
                    time.sleep(0.005)
            return real(status, data, *args, **kwargs)
        repo.notify = notify
        config.new_context().user_key('orm').attribute_values('plan', 'free').build_sync()
        changed[0].join(5)
        self.assertEqual(repo.readiness, Readiness.Stale)

    def test_snapshots(self):
        config = FeatureHubConfig(features_url='http://my.app/features', send_context=True)
        config.use_polling_edge_service(0)
        self.addCleanup(config.close)
        self._change_while_applying(config, _reply(data=json.dumps([_f()]).encode()))

    def test_polling(self):
        config = FeatureHubConfig('http://edge/', [SERVER_KEY])
        config.use_polling_edge_service(0)
        self.addCleanup(config.close)
        self._change_while_applying(config, _reply(data=_body(_f())))

    def test_a_list_and_its_joined_text_are_different_contexts_to_a_snapshot_server(self):
        config = FeatureHubConfig(features_url='http://my.app/features', send_context=True)
        config.use_polling_edge_service(0)
        self.addCleanup(config.close)
        request = config.get_or_create_edge_service()._request
        request._http = MagicMock()
        request._http.request.side_effect = lambda **kw: _reply(data=json.dumps([_f()]).encode())
        for values in (['a', 'b'], ['a,b'], ['a,b'], ['a', 'b']):
            config.new_context().attribute_values('fwend', values).build_sync()
        self.assertEqual([c.kwargs['url'].split('?')[1] for c in request._http.request.call_args_list],
                         ['fwend=a&fwend=b', 'fwend=a%2Cb', 'fwend=a&fwend=b'])


class ConversionsTest(TestCase):
    def test_numbers_are_written_as_javascript_does(self):
        for number, text in ((1e-6, '0.000001'), (1e-7, '1e-7'), (1.5e-7, '1.5e-7'), (0.00012, '0.00012'), (3.5, '3.5'),
                             (-2.5e-5, '-0.000025'), (3.0, '3'), (-0.0, '0'), (1e21, '1e+21'), (1.5e300, '1.5e+300'),
                             (123456789012345680000.0, '123456789012345680000'), (0.1 + 0.2, '0.30000000000000004'),
                             (Decimal('0.0000010'), '0.000001'), (Decimal('3.50'), '3.5'), (Decimal('1E-7'), '1e-7')):
            self.assertEqual(wire_value(number), text)

    def test_years_have_four_digits(self):
        first = datetime.datetime(1, 1, 1, tzinfo=datetime.timezone.utc)
        self.assertEqual(format_date_time(first), '0001-01-01T00:00:00Z')
        self.assertEqual(parse_instant(format_date_time(first)), first)
        strategy = RolloutStrategy({'id': 's', 'value': 'kwong', 'attributes': [
            {'conditional': 'EQUALS', 'fieldName': 'born', 'type': 'DATE', 'values': ['0001-01-01']}]})
        context = ClientContext(None).attribute_values('born', ['0001-01-01'])
        self.assertTrue(ApplyFeature().apply([strategy], 'key', '1', context).matched)

    def test_a_number_too_big_for_a_float_is_no_value(self):
        self.assertIsNone(InterceptorValue(10 ** 400).cast('NUMBER'))
        self.assertIsNone(InterceptorValue('1' + '0' * 400).cast('NUMBER'))
        self.assertEqual(InterceptorValue(1000).cast('NUMBER'), 1000.0)

    def test_polling_intervals_must_be_finite(self):
        for test_mode in (False, True):
            with patch('featurehub_sdk.edge_service._test_polling', test_mode):
                for interval in (float('nan'), float('inf')):
                    with self.assertRaises(ValueError):
                        validate_poll_interval(interval)
                    with self.assertRaises(ValueError):
                        PollingEdgeService('http://edge/', [CLIENT_KEY], MagicMock(), 10).update_interval(interval)
                validate_poll_interval(30)

    def test_a_yaml_file_that_contains_itself_is_rejected(self):
        for text in ('flagValues: {loop: &loop [*loop]}', 'flagValues: {loop: &loop {tofu: *loop}}',
                     'flagValues: {deep: ' + '[' * 5000 + ']' * 5000 + '}'):
            with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
                f.write(text)
            self.addCleanup(os.unlink, f.name)
            with self.assertLogs('featurehub_sdk', logging.ERROR):
                self.assertIsNone(read_flag_values(f.name))
            with self.assertLogs('featurehub_sdk', logging.ERROR):
                self.assertIsNone(LocalYamlValueInterceptor(f.name).intercepted_value('loop'))


# a response that never goes quiet for as long as the timeout, but would take 6 seconds
class WholeRequestTimeoutTest(TestCase):
    def setUp(self):
        def drip(connection, number):
            connection.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 60\r\n\r\n')
            for _ in range(60):
                connection.sendall(b' ')
                if self.server.done.wait(0.1):
                    return
        self.server = _Server(self, drip)

    def _timed(self, call):
        started = time.monotonic()
        result = call()
        self.assertLess(time.monotonic() - started, 2)
        return result

    def test_updater(self):
        updater = FeatureUpdater(self.server.url, CLIENT_KEY, timeout=0.4)
        self.assertEqual(self._timed(lambda: updater.update('ling-orm', 'kwong')).outcome, FeatureUpdateOutcome.FAILED)

    def test_polling_and_snapshots(self):
        with patch.dict(os.environ, {'FEATUREHUB_POLLING_REQ_TIMEOUT': '400ms'}):
            for request in (PollingRequest(self.server.url, [CLIENT_KEY], MagicMock()),
                            SnapshotRequest(self.server.url, MagicMock())):
                self.assertEqual(self._timed(lambda: request.fetch(lambda: True)).outcome, FetchOutcome.FAILED)


class RejectionTest(TestCase):
    def test_a_repository_that_fails_does_not_lose_the_rejection(self):
        repo = MagicMock()
        repo.notify.side_effect = RuntimeError('keep silent')
        edge = PollingEdgeService('http://edge/', [CLIENT_KEY], repo, 10)
        self.addCleanup(edge.close)
        edge._request._http = MagicMock()
        edge._request._http.request.return_value = _reply(404)
        asyncio.run(edge.poll())
        asyncio.run(edge.poll())
        self.assertEqual(edge._request._http.request.call_count, 1)

    def test_a_rejected_config_can_be_started_again(self):
        rejected = [True]

        class Edge(StreamingEdgeClient):
            async def poll(self):
                if rejected[0]:
                    self._repository.notify('failed', None)
                else:
                    self._repository.notify('features', [_f()])
        config = FeatureHubConfig('http://edge/', [CLIENT_KEY], edge_provider=lambda r, k, u: Edge(u, k, r))
        failures, told = [], []
        config.register_connection_failed_listener(lambda: failures.append(1))
        config.repository().register_readiness_listener(told.append)
        context = config.new_context()
        for _ in range(2):
            with self.assertRaises(FeatureHubNotReadyError):
                asyncio.run(config.init(wait_for_ready=1))
        self.assertEqual(failures, [1, 1])
        rejected[0] = False
        asyncio.run(config.init(wait_for_ready=1))
        self.addCleanup(config.close)
        self.assertFalse(config.connection_failed)
        self.assertEqual(told[-1], Readiness.Ready)
        self.assertEqual(context.feature('ling-orm').get_string, 'kwong')

    def test_an_environment_that_was_stale_can_be_started_again(self):
        config = FeatureHubConfig('http://edge/', [CLIENT_KEY], edge_provider=lambda r, k, u: MagicMock(
            poll=MagicMock(side_effect=lambda: asyncio.sleep(0))))
        repo = config.repository()
        repo.notify('features', [_f()])
        repo.mark_environment_stale()
        asyncio.run(config.init())  # not closed, so nothing is forgotten
        self.assertTrue(config.environment_stale)
        config.close()
        self.assertTrue(config.environment_stale)
        asyncio.run(config.init())
        self.assertFalse(config.environment_stale)
        repo.notify('features', [_f()])
        self.assertEqual(repo.readiness, Readiness.Ready)


# a Redis that doesn't answer until it is let go
class _SlowRedis(fakeredis.FakeRedis):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.answer = threading.Event()

    def execute_command(self, *args, **options):
        self.answer.wait(20)
        return super().execute_command(*args, **options)


class StoreAttachmentTest(TestCase):
    def setUp(self):
        self.polls = []
        test = self

        class Edge(StreamingEdgeClient):
            async def poll(self):
                test.polls.append(self._repository.is_ready())
        self.config = FeatureHubConfig('http://edge/', [CLIENT_KEY], edge_provider=lambda r, k, u: Edge(u, k, r))

    def _redis(self, *features):
        server = fakeredis.FakeServer()
        other = fakeredis.FakeRedis(server=server)
        other.set('featurehub_a1b2c3', json.dumps(features))
        other.set('featurehub_a1b2c3_sha', features_sha(features))
        client = _SlowRedis(server=server)
        self.addCleanup(self.config.close)
        self.addCleanup(client.answer.set)
        return client, other

    def test_a_slow_store_does_not_hold_up_the_timeout_or_the_connection(self):
        client, _ = self._redis(_f())
        self.config.add_store(RedisFeatureStore(client))
        started = time.monotonic()
        with self.assertRaises(FeatureHubNotReadyError):
            asyncio.run(self.config.init(wait_for_ready=0.2))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.polls, [False])
        client.answer.set()  # and the store carries on, as the connection does
        self.assertEqual(self.config.repository().wait_for_ready(5), Readiness.Ready)

    def test_a_cancelled_start_can_be_made_again_and_refreshes(self):
        client, other = self._redis(_f())
        store = RedisFeatureStore(client, refresh_interval=0.05)
        self.config.add_store(store)

        async def cancelled():
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(self.config.init(), 0.1)
        asyncio.run(cancelled())
        client.answer.set()
        asyncio.run(self.config.init(wait_for_ready=5))
        self.assertEqual([t.name for t in threading.enumerate()].count('featurehub-redis-store'), 1)
        other.set('featurehub_a1b2c3', json.dumps([_f('pastry', version=2)]))
        other.set('featurehub_a1b2c3_sha', features_sha([_f(version=2)]))
        until = time.monotonic() + 5
        while self.config.repository().feature('ling-orm').get_string != 'pastry' and time.monotonic() < until:
            time.sleep(0.01)
        self.assertEqual(self.config.repository().feature('ling-orm').get_string, 'pastry')

    def test_a_second_start_waits_for_a_store_that_is_still_loading(self):
        loading, attached = threading.Event(), []

        class Store(FeatureStore):
            async def attach(self, target):
                attached.append(1)
                loading.set()
                await asyncio.sleep(0.3)
                target.repository.notify('features', [_f()], 'local-yaml-store')
        self.config.add_store(Store())
        self.addCleanup(self.config.close)

        def second():
            loading.wait(5)
            asyncio.run(self.config.init())
        run_threads(lambda: asyncio.run(self.config.init()), second)
        self.assertEqual((attached, self.polls), ([1], [True, True]))

    def test_another_start_takes_over_a_store_whose_start_was_cancelled(self):
        loading, attached = threading.Event(), []

        class Store(FeatureStore):
            async def attach(self, target):
                attached.append(1)
                loading.set()
                await asyncio.sleep(0.3 if len(attached) == 1 else 0)
                target.repository.notify('features', [_f()], 'local-yaml-store')
        self.config.add_store(Store())
        self.addCleanup(self.config.close)

        async def first():
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(self.config.init(), 0.1)

        def second():
            loading.wait(5)
            asyncio.run(self.config.init())
        run_threads(lambda: asyncio.run(first()), second)
        self.assertEqual((attached, self.polls), ([1, 1], [True]))

    def test_closing_while_redis_does_not_answer(self):
        client, _ = self._redis(_f())
        self.config.add_store(RedisFeatureStore(client))
        with self.assertRaises(FeatureHubNotReadyError):
            asyncio.run(self.config.init(wait_for_ready=0.1))
        started = time.monotonic()
        self.config.close()
        self.assertLess(time.monotonic() - started, 1)
        client.answer.set()
        until = time.monotonic() + 5
        while 'featurehub-redis-store' in [t.name for t in threading.enumerate()] and time.monotonic() < until:
            time.sleep(0.01)
        self.assertNotIn('featurehub-redis-store', [t.name for t in threading.enumerate()])
        self.assertEqual(self.config.repository().readiness, Readiness.NotReady)


class RedisStoreTest(TestCase):
    def test_closing_during_the_first_read_ends_the_thread(self):
        server = fakeredis.FakeServer()
        self._write(fakeredis.FakeRedis(server=server), _f())
        repo = FeatureHubRepository()
        store = RedisFeatureStore(fakeredis.FakeRedis(server=server), backoff=0)
        refresh, get = store.refresh, store._queue.get_nowait

        def updated():  # an update arrives as the features are read, so they are read again once it is written
            repo.notify('feature', _f('pastry', fid='2', key='fwend'))
            refresh()

        def closed():  # and it is closed just before that
            get()
            store._queue.task_done()
            store.close()
            return get()
        store.refresh, store._queue.get_nowait = updated, closed
        asyncio.run(store.attach(FeatureStoreTarget(repo, 'http://edge/', CLIENT_KEY)))
        until = time.monotonic() + 3
        while 'featurehub-redis-store' in [t.name for t in threading.enumerate()] and time.monotonic() < until:
            time.sleep(0.01)
        self.assertNotIn('featurehub-redis-store', [t.name for t in threading.enumerate()])

    def test_a_thread_that_cannot_start_does_not_stop_a_later_attach(self):
        repo = FeatureHubRepository()
        store = RedisFeatureStore(fakeredis.FakeRedis(), backoff=0)
        self.addCleanup(store.close)
        target = FeatureStoreTarget(repo, 'http://edge/', CLIENT_KEY)
        start, failed = threading.Thread.start, []

        def cannot(thread):
            if thread.name == 'featurehub-redis-store' and not failed:
                failed.append(1)
                raise RuntimeError("can't start new thread")
            start(thread)
        with patch.object(threading.Thread, 'start', cannot):
            with self.assertRaises(RuntimeError):
                asyncio.run(store.attach(target))
            asyncio.run(asyncio.wait_for(store.attach(target), 5))
        self.assertTrue(store.connected)
        self.assertEqual(len(repo._raw_update_listeners), 1)

    def _store(self, client):
        self.repo = FeatureHubRepository()
        store = RedisFeatureStore(client, backoff=0, retry_update_count=2)
        self.addCleanup(store.close)
        asyncio.run(store.attach(FeatureStoreTarget(self.repo, 'http://edge/', CLIENT_KEY)))
        return store

    @staticmethod
    def _write(client, *features):
        pipe = client.pipeline()
        pipe.set('featurehub_a1b2c3', json.dumps(features))
        pipe.set('featurehub_a1b2c3_sha', features_sha(features))
        pipe.execute()

    def test_a_refresh_never_pairs_an_old_sha_with_newer_features(self):
        server = fakeredis.FakeServer()
        other = fakeredis.FakeRedis(server=server)
        old, new = _f('old', version=2), _f('new', version=3)
        actions = []

        class Client(fakeredis.FakeRedis):
            def execute_command(self, *args, **options):
                result = super().execute_command(*args, **options)
                if args[0] == 'GET' and args[1] == 'featurehub_a1b2c3_sha' and actions:
                    actions.pop()()  # just after the sha is read
                return result
        store = self._store(Client(server=server))
        self._write(other, old)
        actions.append(lambda: self._write(other, new))
        store.refresh()
        self.assertEqual(store._last_sha, features_sha([new]))

    def test_an_update_before_the_first_full_set_is_not_lost(self):
        server = fakeredis.FakeServer()
        store = self._store(fakeredis.FakeRedis(server=server))
        self.repo.notify('feature', _f('pastry', fid='2', key='fwend'))
        store.flush()
        other = fakeredis.FakeRedis(server=server)
        self.assertIsNone(other.get('featurehub_a1b2c3'))  # still never written as the whole set
        self._write(other, _f())
        store.refresh()
        self.assertEqual(sorted(f['key'] for f in self.repo.extract_feature_state()), ['fwend', 'ling-orm'])


# transport.one_connection: found in the Go and Ruby SDKs
class OneRequestTest(TestCase):
    def _config(self, *replies, delay=0.0, interval=30):
        config = FeatureHubConfig('http://edge/', [SERVER_KEY])
        self.addCleanup(config.close)
        config.use_polling_edge_service(interval)
        self.request = config.get_or_create_edge_service()._request
        self.request._http = MagicMock()
        replies = list(replies)

        def answer(**kw):
            time.sleep(delay)
            return replies.pop(0) if replies else _reply(data=_body(_f()))
        self.request._http.request.side_effect = answer
        self.requests = self.request._http.request
        return config

    def test_starting_after_a_context_changes_request_has_finished(self):
        for interval in (0, 30):
            config = self._config(interval=interval)
            config.new_context().user_key('ling').build_sync()
            asyncio.run(config.init(wait_for_ready=5))
            self.assertEqual(self.requests.call_count, 1)

    def test_threads_starting_at_once_make_one_request(self):
        config = self._config(delay=0.2)
        run_threads(*[lambda: asyncio.run(config.init(wait_for_ready=5))] * 20)
        self.assertEqual(self.requests.call_count, 1)

    def test_a_failure_is_shared_by_everyone_asking_for_the_context(self):
        config = self._config(_reply(503), delay=0.3)
        run_threads(*[lambda: config.new_context().user_key('orm').build_sync()] * 20)
        self.assertEqual(self.requests.call_count, 1)
        config.new_context().user_key('orm').build_sync()  # asked for again
        self.assertEqual(self.requests.call_count, 2)

    # each request's x-featurehub header, in the order they were made
    def _contexts(self):
        return [c.kwargs['headers'].get('x-featurehub') for c in self.requests.call_args_list]

    def test_starting_while_a_context_changes_makes_one_request_for_each(self):
        for i in range(60):
            config = self._config(delay=0.001 * (i % 3))
            context = config.new_context().user_key('orm')
            both = [lambda: asyncio.run(config.init(wait_for_ready=5)), context.build_sync]
            run_threads(*(both if i % 2 else reversed(both)))
            sent = self._contexts()
            self.assertEqual(len(sent), len(set(sent)), sent)
            self.assertEqual(sent[-1], 'userkey=orm')
            config.close()

    def test_a_first_poll_sent_for_a_new_context_is_its_request(self):
        config = self._config()
        edge = config.get_or_create_edge_service()
        fetch, waiting, go = self.request.fetch, threading.Event(), threading.Event()

        def late(wanted):  # the context changes after the worker has taken the first poll, but before it is sent
            waiting.set()
            go.wait(5)
            return fetch(wanted)
        self.request.fetch = late

        def change():
            waiting.wait(5)
            change_context = self.request.change_context

            def changed(*args):
                try:
                    return change_context(*args)
                finally:
                    go.set()
            self.request.change_context = changed
            asyncio.run(edge.context_change('userkey=orm'))
        run_threads(lambda: asyncio.run(edge.start()), change)
        self.assertEqual(self._contexts(), ['userkey=orm'])

    def test_contexts_changed_in_quick_succession_share_a_request(self):
        config, go = self._config(), threading.Event()
        self.addCleanup(go.set)

        def answer(**kw):
            go.wait(10)
            return _reply(data=_body(_f()))
        self.requests.side_effect = answer
        edge, threads = config.get_or_create_edge_service(), []
        # each changes once the one before has, and all of them while the first one's request is being answered
        for plan in ('free', 'gold', 'silver', 'platinum'):
            threads.append(self._building(config.new_context().user_key('orm').attribute_values('plan', plan)))
            until = time.monotonic() + 5
            while (edge.context_header != f'plan={plan},userkey=orm' or not self.requests.call_count) and \
                    time.monotonic() < until:
                time.sleep(0.005)
        go.set()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(self._contexts(), ['plan=free,userkey=orm', 'plan=platinum,userkey=orm'])

    def test_another_contexts_features_are_never_called_current(self):
        config = self._config(_reply(data=_body(_f())), _reply(503), delay=0.2, interval=0)
        config.new_context().user_key('orm').attribute_values('plan', 'free').build_sync()
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        context = config.new_context().user_key('orm').attribute_values('plan', 'gold')
        thread = threading.Thread(target=context.build_sync)
        thread.start()
        time.sleep(0.1)
        self.assertEqual(config.repository().readiness, Readiness.Stale)
        thread.join(5)
        self.assertEqual(config.repository().readiness, Readiness.Stale)  # its request failed

    # conformance direct-context-change. (a server evaluated key can't stream in this SDK)
    def test_build_waits_for_the_new_contexts_features(self):
        for how in ({'interval': 0}, {'interval': 30}, {'interval': 30, 'passive': True}, {'snapshot': True}):
            with self.subTest(**how):
                go, sent = threading.Event(), []

                def answer(**kw):
                    sent.append(kw)
                    if len(sent) == 1:
                        return _reply(data=features('uni'))
                    go.wait(10)
                    return _reply(data=features('omu&co'))
                if 'snapshot' in how:
                    config = FeatureHubConfig(features_url='http://edge/features', send_context=True)
                    config.use_polling_edge_service(30)

                    def features(value):
                        return json.dumps({'version': 1, 'contextSha': '0', 'features': [_f(value)]}).encode()
                else:
                    config = FeatureHubConfig('http://edge/', [SERVER_KEY])
                    config.use_polling_edge_service(how['interval'], passive=how.get('passive', False))

                    def features(value):
                        return _body(_f(value))
                self.addCleanup(config.close)
                config.get_or_create_edge_service()._request._http = MagicMock(
                    request=MagicMock(side_effect=answer))
                context = config.new_context().user_key('ling').build_sync()
                self.assertEqual(context.feature('ling-orm').get_string, 'uni')
                context.attribute_values('plan', ['tofu'])
                thread = threading.Thread(target=context.build_sync, daemon=True)
                thread.start()
                thread.join(0.4)
                self.assertTrue(thread.is_alive())
                self.assertEqual(config.repository().readiness, Readiness.Stale)
                self.assertEqual(context.feature('ling-orm').get_string, 'uni')  # as the README says
                go.set()
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(config.repository().readiness, Readiness.Ready)
                self.assertEqual(context.feature('ling-orm').get_string, 'omu&co')
                self.assertEqual(len(sent), 2)

    def test_build_stops_waiting_when_the_config_is_closed(self):
        config = self._config(delay=3)
        thread = threading.Thread(target=config.new_context().user_key('ling').build_sync, daemon=True)
        thread.start()
        time.sleep(0.2)
        config.close()
        thread.join(1)
        self.assertFalse(thread.is_alive())

    # builds the context on its own thread, returning the thread
    def _building(self, context):
        thread = threading.Thread(target=context.build_sync, daemon=True)
        thread.start()
        return thread

    # conformance direct-context-change-limit
    def test_build_waits_no_longer_than_its_limit(self):
        def headers_for_ever(connection, number):
            connection.sendall(b'HTTP/1.1 200 OK\r\n')
            while not server.done.wait(0.1):
                connection.sendall(b'X-Kwong: pastry\r\n')
        for serve in (lambda c, n: server.done.wait(10), headers_for_ever):
            server = _Server(self, serve)
            config = FeatureHubConfig(server.url, [SERVER_KEY])
            self.addCleanup(config.close)
            config.use_polling_edge_service(30)
            context = config.new_context().user_key('ling')
            with patch.object(PollingEdgeService, 'CONTEXT_CHANGE_LIMIT', 0.5, create=True):
                for _ in range(2):  # asking again for the same context, whose request is still in flight
                    started = time.monotonic()
                    thread = self._building(context)
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
                    self.assertGreater(time.monotonic() - started, 0.4)
            server.done.set()

    def test_features_that_arrive_after_the_limit_are_used(self):
        config = self._config(delay=0.6)
        context = config.new_context().user_key('ling')
        with patch.object(PollingEdgeService, 'CONTEXT_CHANGE_LIMIT', 0.2, create=True):
            context.build_sync()
        self.assertFalse(config.repository().is_ready())
        self.assertEqual(config.repository().wait_for_ready(3), Readiness.Ready)
        self.assertEqual(context.feature('ling-orm').get_string, 'kwong')

    def test_build_finishes_when_featurehub_returns_errors_and_the_next_poll_is_used(self):
        config = self._config(_reply(503))
        config.get_or_create_edge_service()._interval = 0.5
        started = time.monotonic()
        context = config.new_context().user_key('ling').build_sync()
        self.assertLess(time.monotonic() - started, 0.4)
        self.assertEqual(config.repository().wait_for_ready(3), Readiness.Ready)
        self.assertEqual(context.feature('ling-orm').get_string, 'kwong')

    # conformance direct-context-change-overtaken
    def test_an_overtaken_build_waits_for_the_newest_contexts_features(self):
        for free_reply in (_reply(data=_body(_f('uni'))), _reply(503)):
            for interval in (0, 30):
                with self.subTest(status=free_reply.status, interval=interval):
                    config = self._config(interval=interval)
                    free_go, gold_go, gold_sent = threading.Event(), threading.Event(), threading.Event()

                    def answer(**kw):
                        if kw['headers']['x-featurehub'] == 'plan=free,userkey=orm':
                            free_go.wait(5)
                            return free_reply
                        gold_sent.set()
                        gold_go.wait(5)
                        return _reply(data=_body(_f('omu&co')))
                    self.requests.side_effect = answer
                    contexts = [config.new_context().user_key('orm').attribute_values('plan', plan)
                                for plan in ('free', 'gold')]
                    threads = []
                    for context in contexts:
                        threads.append(self._building(context))
                        time.sleep(0.1)
                    free_go.set()
                    self.assertTrue(gold_sent.wait(3))
                    time.sleep(0.2)
                    self.assertEqual([t.is_alive() for t in threads], [True, True])
                    gold_go.set()
                    for thread, context in zip(threads, contexts):
                        thread.join(3)
                        self.assertFalse(thread.is_alive())
                        self.assertEqual(context.feature('ling-orm').get_string, 'omu&co')

    def test_an_overtaken_build_keeps_its_own_limit(self):
        config = self._config(delay=1.0)
        with patch.object(PollingEdgeService, 'CONTEXT_CHANGE_LIMIT', 0.6, create=True):
            started = time.monotonic()
            first = self._building(config.new_context().user_key('orm').attribute_values('plan', 'free'))
            time.sleep(0.4)
            second = self._building(config.new_context().user_key('orm').attribute_values('plan', 'gold'))
            first.join(3)
            self.assertLess(time.monotonic() - started, 0.9)
            self.assertTrue(second.is_alive())
            second.join(3)
            self.assertLess(time.monotonic() - started, 1.4)

    def test_a_context_asked_for_just_after_another_thread_asked_waits_for_it(self):
        config = self._config(delay=0.3)
        edge = config.get_or_create_edge_service()
        thread = threading.Thread(target=lambda: asyncio.run(edge.context_change('plan=gold,userkey=orm')))
        thread.start()
        time.sleep(0.1)
        asyncio.run(edge.context_change('plan=gold,userkey=orm'))  # it had seen the context before that
        self.assertTrue(config.repository().is_ready())
        thread.join(5)
        self.assertEqual(self.requests.call_count, 1)

    def test_closed_while_waiting_to_reconnect(self):
        with patch.dict(os.environ, {'FEATUREHUB_SSE_STATUS_RETRY_DELAY': '1s'}):
            server = _Server(self, lambda c, n: c.sendall(b'HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n'))
            client = StreamingEdgeClient(server.url, [CLIENT_KEY], FeatureHubRepository())
        asyncio.run(client.poll())
        thread = client._streaming_thread
        time.sleep(0.3)
        self.assertEqual(server.count, 1)
        client.close()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        time.sleep(1)
        self.assertEqual(server.count, 1)

    def test_closed_before_the_response_headers(self):
        answer, closed = threading.Event(), threading.Event()

        def serve(connection, number):
            answer.wait(5)
            connection.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n')
            connection.settimeout(5)
            if connection.recv(1) == b'':
                closed.set()
        server = _Server(self, serve)
        client = StreamingEdgeClient(server.url, [CLIENT_KEY], FeatureHubRepository())
        asyncio.run(client.poll())
        thread = client._streaming_thread
        time.sleep(0.2)
        client.close()
        answer.set()
        self.assertTrue(closed.wait(3))
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(server.count, 1)
