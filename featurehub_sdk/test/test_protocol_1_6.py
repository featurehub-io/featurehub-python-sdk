# featurehub-protocol.yaml 1.6.0, feature-store.yaml 1.5.0, rollout-strategies.yaml 2.1.0 and
# feature-snapshot-protocol.yaml 2.2.0: each test names the conformance check or rule it is for
import asyncio
import json
import threading
import time
from unittest import TestCase
from unittest.mock import MagicMock

import fakeredis

from featurehub_sdk.client_context import Readiness, RolloutStrategyAttribute
from featurehub_sdk.date_times import parse_instant
from featurehub_sdk.feature_snapshot import features_sha
from featurehub_sdk.feature_store import FeatureStore, SOURCE_LOCAL_YAML_STORE, SOURCE_REDIS_STORE
from featurehub_sdk.featurehub_config import FeatureHubConfig, FeatureHubNotReadyError
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.snapshot_server import FeatureSnapshotServer
from featurehub_sdk.strategy_matchers import MatcherRegistry
from featurehub_sdk.test.test_review_fixes import _Server, _reply
from featurehub_sdk.test.test_streaming_edge_service import _long_connections, _run_until_waits, _sse_response, _thread

SERVER_KEY = 'default/a1b2c3/lingorm'
CLIENT_KEY = 'default/a1b2c3/ling*orm'


def _f(value='kwong', fid='1', version=1, key='orm'):
    return {'id': fid, 'key': key, 'type': 'STRING', 'value': value, 'version': version, 'l': False}


class RecreatedFeatureTest(TestCase):  # recreated-feature
    def setUp(self):
        self.repo = FeatureHubRepository()
        self.repo.notify('features', [_f('old', '1', 7)])
        self.changed = []
        self.repo.register_feature_listener('orm', lambda feature: self.changed.append(feature.get_string))

    def _value(self):
        return self.repo.feature('orm').get_string

    def test_a_full_set_from_the_source_replaces_it(self):
        self.repo.notify('features', [_f('new', '2', 1)])
        self.assertEqual(self._value(), 'new')
        self.assertEqual(self.changed, ['new'])

    def test_nothing_else_does(self):
        self.repo.notify('feature', _f('late', '2', 1))
        self.repo.notify('features', [_f('stored', '2', 1)], SOURCE_REDIS_STORE)
        self.repo.notify('features', [_f('stored', '2', 1)], SOURCE_LOCAL_YAML_STORE)
        self.assertTrue(self.repo.notify_stored_features([_f('stored', '2', 1)], SOURCE_REDIS_STORE, lambda: False))
        self.repo.notify('features', [_f('older', '1', 6)])
        self.repo.notify('features', [{k: v for k, v in _f('no id', version=1).items() if k != 'id'}])
        self.assertEqual(self._value(), 'old')
        self.assertEqual(self.changed, [])

    def test_a_key_twice_in_a_set_from_the_source(self):  # the environments of several API keys
        for features, value in (([_f('ling', '2', 3), _f('orm', '3', 9)], 'orm'),
                                ([_f('orm', '3', 9), _f('ling', '2', 3)], 'orm'),
                                ([_f('ling', '2', 9), _f('orm', '3', 9)], 'orm'),
                                ([_f('orm', '3', 9), {'key': 'orm', 'version': 99}], 'orm')):  # not a valid feature
            repo = FeatureHubRepository()
            changed = []
            repo.register_features_changed_listener(changed.append)
            for _ in range(3):
                repo.notify('features', [dict(f) for f in features])
                self.assertEqual(repo.feature('orm').get_string, value)
            self.assertEqual(changed, [])  # the first set is told by readiness, and the same set again changes nothing

    def test_a_key_twice_in_a_shared_stores_set(self):  # the last is the one made again
        repo = FeatureHubRepository()
        repo.notify('features', [_f('old', '1', 7), _f('new', '2', 1)], SOURCE_REDIS_STORE)
        self.assertEqual(repo.feature('orm').get_string, 'new')
        repo = FeatureHubRepository()
        repo.replace_features([_f('old', '1', 7), _f('new', '2', 1)], SOURCE_REDIS_STORE)
        self.assertEqual(repo.feature('orm').get_string, 'new')
        # the versions still decide against what is held
        self.repo.notify('features', [_f('old', '1', 7), _f('new', '2', 1)], SOURCE_REDIS_STORE)
        self.assertEqual(self._value(), 'old')

    def test_a_snapshot_is_a_full_set_from_the_source(self):
        self.repo.load_feature_snapshot([_f('new', '2', 1)])
        self.assertEqual(self._value(), 'new')

    def test_redis_gets_the_new_one(self):
        redis = fakeredis.FakeRedis()
        config = FeatureHubConfig('http://localhost/', [CLIENT_KEY], self.repo, lambda *args: MagicEdge())
        store = RedisFeatureStore(redis)
        config.add_store(store)
        self.addCleanup(config.close)
        asyncio.run(config.init())
        self.repo.notify('features', [_f('old', '1', 7)])
        self.repo.notify('features', [_f('new', '2', 1)])
        store.flush()
        self.assertEqual([f['value'] for f in json.loads(redis.get('featurehub_a1b2c3'))], ['new'])


class MagicEdge:
    async def poll(self):
        pass

    def close(self):
        pass


class ReadOnlyFullSetTest(TestCase):  # read_only.repository.full_sets
    def test_what_redis_holds_always_wins(self):
        class Tofu(FeatureStore):
            async def attach(self, target):
                target.repository.notify('features', [_f('tofu', '9', 99)], SOURCE_LOCAL_YAML_STORE)

        redis = fakeredis.FakeRedis()

        def write(*features):
            redis.mset({'featurehub_a1b2c3': json.dumps(features), 'featurehub_a1b2c3_sha': features_sha(features)})

        store = RedisFeatureStore(redis, refresh_interval=60)
        config = FeatureHubConfig.read_only(store, CLIENT_KEY).add_store(Tofu())
        self.addCleanup(config.close)
        write(_f('ling', '1', 7))
        asyncio.run(config.init(wait_for_ready=2))
        feature = config.repository().feature('orm')
        self.assertEqual(feature.get_string, 'ling')
        changed = []
        config.repository().register_features_changed_listener(changed.append)
        for value, fid, version in (('made again', '2', 1), ('older', '2', 0)):
            write(_f(value, fid, version))
            store.refresh()
            self.assertEqual(feature.get_string, value)
        self.assertEqual(changed, [['orm'], ['orm']])
        store._last_sha = None
        store.refresh()  # the same features are not a change
        self.assertEqual(len(changed), 2)


class RedisRefusesTest(TestCase):  # redis-refuses
    def test_several_api_keys(self):
        redis = fakeredis.FakeRedis()
        store = RedisFeatureStore(redis)
        config = FeatureHubConfig('http://localhost/', [CLIENT_KEY, 'default/d4e5f6/ling*orm'],
                                  edge_provider=lambda *args: MagicEdge()).add_store(store)
        self.addCleanup(config.close)
        with self.assertLogs('featurehub_sdk', level='ERROR') as logs:
            asyncio.run(config.init())
        self.assertIn('several API keys', logs.output[0])
        self.assertFalse(store.connected)
        config.repository().notify('features', [_f()])
        store.flush()
        self.assertEqual(redis.keys(), [])

    def test_a_refresh_interval_that_is_not_more_than_0(self):
        for interval in (0, -1, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                RedisFeatureStore(fakeredis.FakeRedis(), refresh_interval=interval)


class SnapshotTest(TestCase):
    def test_a_server_refuses_a_source_that_is_sent_the_context(self):  # snapshot_store.attach.refuse_when
        with self.assertRaises(ValueError):
            FeatureSnapshotServer(FeatureHubConfig(features_url='https://my.app/features', send_context=True))
        FeatureSnapshotServer(FeatureHubConfig(features_url='https://my.app/features'))

    def test_going_back_to_a_context_gets_its_features(self):  # client.request.headers.If-None-Match
        failing = []

        def respond(handler):
            if failing:
                _reply(handler, 503)
            elif handler.headers.get('If-None-Match'):
                _reply(handler, 304)
            else:
                _reply(handler, 200, json.dumps([_f(handler.path)]).encode(), ETag='"kwong"')

        async def check(config):
            await config.new_context().user_key('orm').attribute_values('plan', 'free').build()
            failing.append(True)
            await config.new_context().user_key('orm').attribute_values('plan', 'gold').build()
            self.assertEqual(config.repository().readiness, Readiness.Stale)
            failing.clear()
            await config.new_context().user_key('orm').attribute_values('plan', 'free').build()
            self.assertEqual(config.repository().readiness, Readiness.Ready)
            self.assertIn('free', config.repository().feature('orm').get_string)

        with _Server(respond) as server:
            config = FeatureHubConfig(features_url=server.url + '/features', send_context=True)
            config.use_polling_edge_service(0)
            asyncio.run(check(config))
            config.close()


class SameContextTest(TestCase):  # same-context-asked-again
    def setUp(self):
        self.status = 200
        self.release = threading.Event()
        self.release.set()
        self.server = _Server(self._respond).__enter__()
        self.addCleanup(self.server.__exit__)
        self.addCleanup(self.release.set)

    def _respond(self, handler):
        status, context = self.status, handler.headers.get('x-featurehub') or ''
        self.release.wait(5)
        _reply(handler, status, json.dumps([{'id': 'ling', 'features': [_f(context)]}]).encode())

    def _config(self, interval=0, passive=False):
        config = FeatureHubConfig(self.server.url, [SERVER_KEY])
        config.use_polling_edge_service(interval, passive=passive)
        self.addCleanup(config.close)
        return config

    async def _build(self, config, plan):
        context = await config.new_context().user_key('orm').attribute_values('plan', plan).build()
        return context.feature('orm').get_string

    def test_it_waits_for_the_request_in_flight(self):
        async def check(config):
            await self._build(config, 'free')
            self.server.paths.clear()
            self.release.clear()
            first = asyncio.create_task(self._build(config, 'gold'))
            while not self.server.paths:
                await asyncio.sleep(0.01)
            second = asyncio.create_task(self._build(config, 'gold'))
            await asyncio.sleep(0.05)
            self.assertFalse(second.done())
            self.release.set()
            self.assertEqual([await first, await second], ['plan=gold,userkey=orm'] * 2)
            self.assertEqual(len(self.server.paths), 1)

        for interval, passive in ((0, False), (30, False), (30, True)):
            with self.subTest(interval=interval, passive=passive):
                asyncio.run(check(self._config(interval, passive)))

    def test_it_asks_again_after_a_failure_and_only_then(self):
        async def check(config):
            await self._build(config, 'free')
            self.server.paths.clear()
            self.status = 503
            self.assertEqual(await self._build(config, 'gold'), 'plan=free,userkey=orm')
            config.repository().feature('orm').get_string
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.server.paths), 1)
            self.status = 200
            self.assertEqual(await self._build(config, 'gold'), 'plan=gold,userkey=orm')
            self.assertEqual(config.repository().readiness, Readiness.Ready)
            self.assertEqual(await self._build(config, 'gold'), 'plan=gold,userkey=orm')  # held, so there is nothing to ask
            self.assertEqual(len(self.server.paths), 2)

        for interval, passive in ((0, False), (0, True), (30, False), (30, True)):
            with self.subTest(interval=interval, passive=passive):
                self.status = 200
                asyncio.run(check(self._config(interval, passive)))

    def test_the_first_empty_context(self):
        async def check(config):
            self.server.paths.clear()
            self.status = 503
            await config.new_context().build()
            self.status = 200
            await config.new_context().build()
            await config.new_context().build()
            self.assertEqual(config.repository().readiness, Readiness.Ready)
            self.assertEqual(len(self.server.paths), 2)

        for passive in (False, True):
            asyncio.run(check(self._config(0, passive)))

    def test_a_closed_poller_asks_once_and_stays_closed(self):
        async def check(config):
            await self._build(config, 'free')
            config.get_or_create_edge_service().close()
            self.status = 503
            await self._build(config, 'gold')
            self.status = 200
            self.assertEqual(await self._build(config, 'gold'), 'plan=gold,userkey=orm')
            self.assertTrue(config.get_or_create_edge_service().cancelled)

        asyncio.run(check(self._config(30)))


class BoundedWaitTest(TestCase):  # bounded-waits
    def setUp(self):
        self.release = threading.Event()
        self.server = _Server(self._respond).__enter__()
        self.addCleanup(self.server.__exit__)
        self.addCleanup(self.release.set)

    def _respond(self, handler):
        self.release.wait(5)
        _reply(handler, 200, json.dumps([{'id': 'ling', 'features': [_f()]}]).encode())

    def _config(self):
        config = FeatureHubConfig(self.server.url, [CLIENT_KEY])
        config.use_polling_edge_service(30)
        self.addCleanup(config.close)
        return config

    def test_the_time_includes_the_first_request(self):
        started = time.monotonic()
        with self.assertRaises(FeatureHubNotReadyError):
            asyncio.run(self._config().init(wait_for_ready=0.1))
        self.assertLess(time.monotonic() - started, 2)

    def test_with_features_from_a_store_the_request_carries_on(self):
        config = self._config()
        config.repository().notify('features', [_f('stored', version=0)], SOURCE_REDIS_STORE)
        started = time.monotonic()
        asyncio.run(config.init(wait_for_ready=0.1))  # and closing the event loop doesn't wait for it either
        self.assertLess(time.monotonic() - started, 2)
        self.release.set()
        deadline = time.monotonic() + 5
        while config.repository().feature('orm').get_string != 'kwong' and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(config.repository().feature('orm').get_string, 'kwong')

    def test_an_edge_services_own_timeout_error_is_raised(self):
        class Fiona(MagicEdge):
            async def poll(self):
                raise TimeoutError('fiona')

        config = FeatureHubConfig('http://localhost/', [CLIENT_KEY], edge_provider=lambda *args: Fiona())
        with self.assertRaisesRegex(TimeoutError, 'fiona'):
            asyncio.run(config.init(wait_for_ready=1))


class UnreadableEventTest(TestCase):  # streaming-unreadable-event
    @staticmethod
    def _event(name, data, eid=None):
        return (f'id: {eid}\n' if eid else '') + f'event: {name}\ndata: {data}\n\n'

    def _ids(self, *streams):
        """the Last-Event-ID each connection sends, and the values held after each"""
        repo = FeatureHubRepository()
        thread = _long_connections(_thread())
        thread._repository = repo
        with self.assertLogs('featurehub_sdk', level='ERROR'):
            _run_until_waits(thread, [_sse_response(''.join(s).encode()) for s in streams], len(streams))
        return [c.kwargs['headers'].get('Last-Event-ID') for c in thread._http.request.call_args_list], repo

    def test_no_id_is_sent_until_a_full_set(self):
        full = json.dumps([_f()])
        good = json.dumps(_f('tofu', version=3))
        for name, bad in (('feature', '{"id": "1", "key": "orm", "va'), ('feature', '[]'), ('feature', 'null'),
                          ('delete_feature', '{"id"'), ('features', '[{"id"'), ('features', '{}'),
                          ('features', 'chago')):
            with self.subTest(name=name, bad=bad):
                ids, repo = self._ids([self._event('features', full, 'a1'), self._event(name, bad, 'a2'),
                                       self._event('feature', good, 'a3'), self._event('ack', '{}', 'a4')],
                                      [self._event('feature', good, 'a5')],  # still not a full set
                                      [self._event('features', full, 'a6')], [])
                self.assertEqual(ids, [None, None, None, 'a6'])
                self.assertEqual(repo.feature('orm').get_string, 'tofu')

    def test_an_event_cut_off_by_the_end_of_the_stream(self):
        ids, _ = self._ids([self._event('features', json.dumps([_f()]), 'a1'),
                            'id: a2\nevent: feature\ndata: {"id": "1", "ke'], [])
        self.assertEqual(ids, [None, None])

    def test_an_unreadable_ack_changes_nothing(self):
        ids, _ = self._ids([self._event('features', json.dumps([_f()]), 'a1'), self._event('ack', '{"disc')],
                           [self._event('feature', '{')])
        self.assertEqual(ids, [None, 'a1'])


class StrategyTest(TestCase):
    def test_invalid_date_vectors(self):
        for text in ("2020-13-45", "2020-00-10", "2020-02-30", "2021-02-29", "2020-04-31", "2020-02-30T10:00:00Z",
                     "2021-05-05T24:00:00Z", "2021-05-05T10:60:00Z", "2021-05-05T23:59:60Z",
                     "2021-05-05T10:00:00+24:00", "2021-05-05T10:00:00+05:75", "2021-05-05T10:00:00+99:99",
                     "๒๐๒๑-๐๕-๐๕"):  # the pattern's \d is ASCII
            self.assertIsNone(parse_instant(text), text)
        for text in ("2020-02-29", "2021-05-05T23:59:59Z", "2021-05-05T10:00:00+23:59"):
            self.assertIsNotNone(parse_instant(text), text)

    def test_regex_vectors(self):
        for pattern, supplied, result in (
                (r'^[\w-\.]+$', 'kwong-pastry.co', True), (r'^[\w-.]+$', 'kwong-pastry.co', True),
                (r'^a\_b$', 'a_b', True), ('^a[^]b$', 'a\nb', True), (r'^\s$', '\u00a0', True),
                (r'^\s$', '\ufeff', True), (r'^\s$', '\u0085', False), ('(?i)ling', 'LING', False), ('[]', 'a', False),
                (r'^\h$', 'h', True), ('^.$', '\r', False), ('^.$', '\u2028', False), (r'^\w$', '\u00e9', False),
                ('\u00e9\\b', '\u00e9', False), ('^[a&&b]$', '&', True), ('^a{,2}$', 'a{,2}', True),
                # checked with Node, as those are
                ('[]', 'orm', False), ('a[]?b', 'ab', True), (r'^[\d-a-c]$', 'b', False), (r'^[\d-a-c]$', 'c', True),
                (r'^[\d-a-c]$', '-', True), (r'^[a-\d]$', '-', True), (r'^[\S]$', '\u00a0', False),
                (r'^[^\S\n]$', ' ', True), (r'^[^\S\n]$', '\n', False), (r'^\Z$', 'Z', True), (r'^\a$', 'a', True),
                (r'^\x4$', 'x4', True), (r'^[[]$', '[', True), ('^a++$', 'aa', False), ('^a{2}+$', 'aa', False),
                (r'^a\++$', 'a++', True), (r'^[a^]$', '^', True), ('^.$', 'a', True), ('^a{2,3}$', 'aaa', True),
                ('^{$', '{', True), ('^(?:a|b)(?=c)', 'bc', True), ('(?<=l)ing', 'ling', True),
                ('(?>ling)', 'ling', False)):
            attr = RolloutStrategyAttribute({'type': 'STRING', 'conditional': 'REGEX', 'values': [pattern],
                                             'fieldName': 'uni'})
            self.assertEqual(MatcherRegistry().find_matcher(attr).match(supplied, attr), result, (pattern, supplied))
