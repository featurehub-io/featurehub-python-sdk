# problems found in the last reviews of PR 28, each with the check that failed before its fix
import asyncio
import json
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm
from featurehub_sdk.test.test_redis_store import FEATURES


# an edge_provider that makes one edge service, and gives it each time
class ReusedEdgeServiceTest(TestCase):
    def _config(self, passive):
        made = []

        def provider(repository, api_keys, edge_url):
            if not made:
                made.append(PollingEdgeService(edge_url, api_keys, repository, 30, passive=passive))
            return made[0]
        self.hub = before._Hub(self)
        config = FeatureHubConfig(self.hub.url, [SERVER_KEY], edge_provider=provider)
        self.addCleanup(config.close)
        return config

    def _check(self, config, context):
        self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        self.assertEqual(self.hub.contexts[-1], _header('paid'))

    def test_the_plan_changes_after_a_restart(self):
        for passive in (True, False):
            with self.subTest(passive=passive):
                config = self._config(passive)
                context = _orm(config).build_sync()
                config.close()
                asyncio.run(config.init(wait_for_ready=5))
                context.attribute_values('plan', 'paid').build_sync()
                self._check(config, context)

    def test_the_plan_changes_while_it_is_closed(self):
        for passive in (True, False):
            with self.subTest(passive=passive):
                config = self._config(passive)
                context = _orm(config).build_sync()
                config.close()
                context.attribute_values('plan', 'paid').build_sync()
                self.assertEqual(self.hub.contexts, [_header('free')])  # it is closed, so it asks for nothing
                asyncio.run(config.init(wait_for_ready=5))
                self._check(config, context)
                self.assertEqual(self.hub.contexts, [_header('free'), _header('paid')])

    def test_streaming(self):
        made = []

        def provider(repository, api_keys, edge_url):
            if not made:
                made.append(StreamingEdgeClient(edge_url, api_keys, repository))
            return made[0]
        hub = before._Hub(self, lambda handler: (
            200, b'event: features\ndata: ' + json.dumps([_f(version=len(hub.contexts))]).encode() + b'\n\n'),
            'text/event-stream')
        config = FeatureHubConfig(hub.url, [CLIENT_KEY], edge_provider=provider)
        self.addCleanup(config.close)
        with patch.dict('os.environ', {'FEATUREHUB_SSE_INITIAL_RETRY_DELAY': '30s'}):
            asyncio.run(config.init(wait_for_ready=5))
            config.close()
            asyncio.run(config.init(wait_for_ready=5))
        deadline = time.monotonic() + 2
        while len(hub.contexts) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(hub.contexts), 2)


# the plan changes when polling has already stopped for good: the next connection's features are the new plan's, so they
# replace those held, whatever the versions
class ChangedAfterStoppingTest(TestCase):
    def setUp(self):
        shorter = patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01)
        shorter.start()
        self.addCleanup(shorter.stop)

    def test_the_next_connections_features_are_used(self):
        for status in (404, 236):
            for how in ('restart', 'mode'):
                with self.subTest(status, how=how):
                    answers = [(200, 5), (status, 5)]

                    def answer(handler, answers=answers):
                        code, version = answers.pop(0) if answers else (200, 4)
                        value = handler.headers.get('x-featurehub')
                        return code, [{'id': 'e', 'features': [_f(value, version=version)]}]
                    hub = before._Hub(self, answer)
                    config = before._polling(self, hub, interval=0.05)
                    context = _orm(config).build_sync()
                    repository = config.repository()
                    deadline = time.monotonic() + 5
                    while not (repository.connection_failed or repository.environment_stale) \
                            and time.monotonic() < deadline:
                        time.sleep(0.01)
                    context.attribute_values('plan', 'paid').build_sync()
                    self.assertEqual(hub.contexts, [_header('free')] * 2)  # it has stopped, so it asks for nothing
                    if how == 'restart':
                        config.close()
                    else:
                        config.use_polling_edge_service(30)
                    asyncio.run(config.init(wait_for_ready=5))
                    self.assertEqual(hub.contexts[2], _header('paid'))
                    self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                    if how == 'restart':
                        self.assertEqual(repository.readiness, Readiness.Ready)


# redis_store.on_update.full_set_with_older: only a newer version that is held is kept, not one that is the same
class SameVersionTest(TestCase):
    setUp, _attach, _notify = before.RedisTest.setUp, before.RedisTest._attach, before.RedisTest._notify
    _others_write = before.RedisTest._others_write

    def test_what_featurehub_sent_last_is_kept(self):
        first = dict(_f('1', version=3), l=False)
        for what, second in (('lock', dict(first, l=True)), ('type', dict(first, type='NUMBER', value=1)),
                             ('strategy', dict(first, strategies=[{'id': 'juad', 'value': '2', 'attributes': []}]))):
            with self.subTest(what):
                SameVersionTest.setUp(self)
                store = self._attach()
                self._notify(store, 'features', [first])
                self._notify(store, 'features', [second])
                stored = json.loads(self.other.get(FEATURES))
                self._others_write(*stored, _f(fid='2', key='uni'))
                store.refresh()

                def ours(features):
                    return [{k: f.get(k) for k in second} for f in features if f['id'] == second['id']]
                self.assertEqual(ours(self.repo.extract_feature_state()), [second])
                self.other.flushall()
                self._notify(store, 'feature', _f(fid='3', key='chago'))  # which writes all of them again
                self.assertEqual(ours(json.loads(self.other.get(FEATURES))), [second])


# the same edge service, given again after its connection had stopped for good, or with a request still in flight: it is
# a new connection all the same
class ReusedAfterStoppingTest(TestCase):
    def setUp(self):
        shorter = patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01)
        shorter.start()
        self.addCleanup(shorter.stop)

    def _until(self, done, seconds=5):
        deadline = time.monotonic() + seconds
        while not done() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(done())

    def _config(self, hub, make, key=SERVER_KEY):
        made = []

        def provider(repository, api_keys, edge_url):
            if not made:
                made.append(make(edge_url, api_keys, repository))
            return made[0]
        config = FeatureHubConfig(hub.url, [key], edge_provider=provider)
        self.addCleanup(config.close)
        return config, provider

    def _again(self, config, provider, how):
        if how == 'closed':
            config.close()
        else:
            config.edge_service_provider(provider)
        asyncio.run(config.init(wait_for_ready=3))

    def _check(self, config):
        repository = config.repository()
        self.assertEqual((repository.connection_failed, repository.environment_stale, repository.readiness),
                         (False, False, Readiness.Ready))

    def test_polling(self):
        for status in (403, 236):
            for passive in (False, True):
                for how in ('closed', 'provider'):
                    with self.subTest(status, passive=passive, how=how):
                        answers = [200, status]
                        # this run's own answers: the last one's config is only closed at the end
                        hub = before._Hub(self, lambda handler, answers=answers: (
                            answers.pop(0) if answers else 200,
                            [{'id': 'e', 'features': [_f(handler.headers.get('x-featurehub'))]}]))
                        config, provider = self._config(hub, lambda url, keys, repository: PollingEdgeService(
                            url, keys, repository, 0.05, passive=passive))
                        context, repository = _orm(config).build_sync(), config.repository()

                        def stopped():
                            context.feature('ling-orm')
                            return repository.connection_failed or repository.environment_stale
                        self._until(stopped)
                        requests = len(hub.contexts)
                        context.attribute_values('plan', 'paid').build_sync()
                        self.assertEqual(len(hub.contexts), requests)  # a change of context doesn't start it again
                        self._again(config, provider, how)
                        self._check(config)
                        self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                        requests = len(hub.contexts)

                        def polled():
                            context.feature('ling-orm')
                            return len(hub.contexts) > requests
                        self._until(polled)

    # the server would answer 304 for the features held, which would leave it Stale
    def test_the_etag_is_the_last_connections(self):
        hub = before._Hub(self)
        config, provider = self._config(hub, lambda url, keys, repository: PollingEdgeService(url, keys, repository, 30))
        _orm(config).build_sync()
        edge = config.get_or_create_edge_service()
        edge._request._etag = 'char-siu'
        config.close()
        with patch.object(edge._request, '_fetch', wraps=edge._request._fetch) as fetched:
            asyncio.run(config.init(wait_for_ready=3))
        self.assertEqual([call.args[-1] for call in fetched.call_args_list], [None])

    def test_streaming(self):
        for first in (403, 'stale'):
            for how in ('closed', 'provider'):
                with self.subTest(first, how=how):
                    def answer(handler):
                        if len(hub.contexts) == 1 and first == 403:
                            return 403, b''
                        body = b'event: features\ndata: ' + json.dumps([_f()]).encode() + b'\n\n'
                        if len(hub.contexts) == 1:
                            body += b'event: config\ndata: {"edge.stale": true}\n\n'
                        return 200, body
                    hub = before._Hub(self, answer, 'text/event-stream')
                    config, provider = self._config(hub, StreamingEdgeClient, CLIENT_KEY)
                    repository = config.repository()
                    with patch.dict('os.environ', {'FEATUREHUB_SSE_INITIAL_RETRY_DELAY': '30s'}):
                        asyncio.run(config.init())
                        self._until(lambda: repository.connection_failed or repository.environment_stale)
                        self._again(config, provider, how)
                    self._check(config)

    # what the last connection was still waiting for comes once the edge service has been given again
    def test_a_late_answer(self):
        for status in (200, 403, 236):
            for passive in (False, True):
                for how in ('closed', 'provider'):
                    with self.subTest(status, passive=passive, how=how):
                        asked, release = threading.Event(), threading.Event()
                        self.addCleanup(release.set)

                        def answer(handler):
                            if len(hub.contexts) == 1:
                                asked.set()
                                release.wait(5)
                                return status, [{'id': 'e', 'features': [_f('old', version=9)]}]
                            return 200, [{'id': 'e', 'features': [_f(f'new{len(hub.contexts)}')]}]
                        hub = before._Hub(self, answer)
                        config, provider = self._config(hub, lambda url, keys, repository: PollingEdgeService(
                            url, keys, repository, 30, passive=passive))
                        first = threading.Thread(target=lambda: _orm(config).build_sync(), daemon=True)
                        first.start()
                        self.assertTrue(asked.wait(5))
                        told = []
                        config.repository().register_connection_failed_listener(lambda: told.append('failed'))
                        config.repository().register_environment_stale_listener(lambda: told.append('stale'))
                        self._again(config, provider, how)
                        release.set()
                        first.join(5)
                        time.sleep(0.05)
                        self._check(config)
                        self.assertEqual(told, [])
                        context = _orm(config)
                        self.assertEqual(context.feature('ling-orm').get_string, 'new2')
                        context.attribute_values('plan', 'paid').build_sync()
                        self.assertEqual(context.feature('ling-orm').get_string, 'new3')

    # the plan changes to gold, and to paid once the config is closed, with gold's request still in flight
    def test_the_plan_changes_with_a_request_in_flight(self):
        for passive in (False, True):
            for interval in (0, 30):
                with self.subTest(passive=passive, interval=interval):
                    asked, release = threading.Event(), threading.Event()
                    self.addCleanup(release.set)

                    def answer(handler):
                        plan = handler.headers.get('x-featurehub')
                        if plan == _header('gold'):
                            asked.set()
                            release.wait(5)
                        return 200, [{'id': 'e', 'features': [_f(plan)]}]
                    hub = before._Hub(self, answer)
                    config, provider = self._config(hub, lambda url, keys, repository: PollingEdgeService(
                        url, keys, repository, interval, passive=passive))
                    context = _orm(config).build_sync()
                    gold = threading.Thread(target=lambda: context.attribute_values('plan', 'gold').build_sync(),
                                            daemon=True)
                    gold.start()
                    self.assertTrue(asked.wait(5))
                    config.close()
                    gold.join(5)
                    context.attribute_values('plan', 'paid').build_sync()
                    asyncio.run(config.init(wait_for_ready=3))
                    release.set()
                    self.assertEqual(hub.contexts[2:], [_header('paid')])
                    self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))

    # a listener told that the key was rejected starts the same one again, on its own thread
    def test_a_listener_starts_it_again(self):
        answers = [403]
        hub = before._Hub(self, lambda handler: (answers.pop(0) if answers else 200, [
            {'id': 'e', 'features': [_f(version=len(hub.contexts))]}]))
        config, provider = self._config(hub, lambda url, keys, repository: PollingEdgeService(
            url, keys, repository, 0.05), CLIENT_KEY)
        config.repository().register_connection_failed_listener(lambda: self._again(config, provider, 'closed'))
        asyncio.run(config.init())
        self._until(lambda: len(hub.contexts) >= 4)
        self._check(config)


# FeatureHub sends a set, and then one feature of it changed, with the same version: the repository has the change, and
# so does Redis once it has lost what it had
class SameVersionSingleFeatureTest(TestCase):
    setUp, _attach, _notify = before.RedisTest.setUp, before.RedisTest._attach, before.RedisTest._notify

    def test_the_change_is_written_once_redis_is_emptied(self):
        store = self._attach()
        writing, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        write = store._write

        def slow(*args):
            writing.set()
            release.wait(5)
            return write(*args)
        with patch.object(store, '_write', slow):
            self.repo.notify('features', [_f('tofu', version=1)])
            self.assertTrue(writing.wait(5))
            self.repo.notify('features', [_f('kwong', version=3)])
            self.repo.notify('feature', _f('pastry', version=3))
            self.other.flushall()
            release.set()
            deadline = time.monotonic() + 5
            while store._waiting and time.monotonic() < deadline:
                time.sleep(0.005)
        self.assertEqual(self.repo.feature('ling-orm').get_string, 'pastry')
        self.other.flushall()
        self._notify(store, 'feature', _f(fid='2', key='uni'))
        self.assertEqual({f['value'] for f in json.loads(self.other.get(FEATURES)) if f['id'] == '1'}, {'pastry'})

    def test_at_once(self):
        store = self._attach()
        self._notify(store, 'features', [_f('kwong', version=3)])
        self.other.flushall()
        self._notify(store, 'feature', _f('pastry', version=3))
        self.assertEqual([f['value'] for f in json.loads(self.other.get(FEATURES))], ['pastry'])
