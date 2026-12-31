# featurehub-protocol.yaml 1.28.9 and feature-store.yaml 1.14.1: each test names the conformance check or rule it is for
import asyncio
import threading
import traceback
from unittest import TestCase
from unittest.mock import patch

import redis

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.edge_service import EdgeService
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.polling_request import PollingRequest
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.snapshot_request import SnapshotRequest
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test import test_protocol_1_28_6 as afresh
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm

LING, ORM, TOFU = _f(key='ling'), _f(key='orm', fid='2'), _f(key='tofu', fid='3')


class _Store(TestCase):
    setUp, _attach, _notify = before.RedisTest.setUp, before.RedisTest._attach, before.RedisTest._notify
    _others_write, _stored, _held = before.RedisTest._others_write, before.RedisTest._stored, before.RedisTest._held

    # every write fails once it has read what is stored, first calling each of these in turn
    def _failing(self, *actions):
        actions = list(actions)

        def execute(pipe, *args, **kwargs):
            if actions:
                actions.pop(0)()
            raise redis.ConnectionError('no juad today')
        return patch('redis.client.Pipeline.execute', execute)


class NeverFilledTest(_Store):  # store-never-filled
    # another process stores features after the first read: this one's write reads them, and fails
    def test_seen_by_a_write_that_failed(self):
        store = self._attach()
        self._others_write(TOFU)
        with self._failing():
            self._notify(store, 'features', [LING, ORM])
        self.assertEqual(self._stored(), ['3:1:tofu'])
        self.other.flushall()
        store.refresh()
        self.assertEqual(self._stored(), [])


class FirstWriteKeepsOthersTest(_Store):  # store-first-write-keeps-others
    EVERYTHING = ['1:1:ling', '2:1:orm', '3:1:tofu']

    # FeatureHub's set comes while the store connects. down_for_write: Redis goes down between the first read and the
    # write, so that the write reads nothing itself
    def _given_up(self, down_for_write):
        _Store.setUp(self)
        read = RedisFeatureStore._read_if_new
        gone = threading.Event()

        def first_read(store):
            if not gone.is_set():
                gone.set()
                self.repo.notify('features', [LING, ORM])
                found = read(store)
                self.redis.down = down_for_write
                return found
            return read(store)
        with patch.object(RedisFeatureStore, '_read_if_new', first_read), self._failing():
            store = self._attach()
            store.flush()
        self.redis.down = False
        self.assertEqual(self._stored(), [])
        return store

    def test_added_after_it_was_given_up(self):
        for down_for_write in (False, True):
            with self.subTest(down_for_write=down_for_write):
                store = self._given_up(down_for_write)
                self._others_write(LING, ORM, TOFU)
                store.refresh()
                self.assertEqual((self._stored(), self._held()), (self.EVERYTHING, self.EVERYTHING))

    # Redis can't be read while the store attaches: the refresh's read is the first
    def test_the_first_read_is_a_refresh(self):
        self.redis.down = True
        store = self._attach()
        self._notify(store, 'features', [LING, ORM])
        self.redis.down = False
        with patch.object(store, '_write_once', side_effect=redis.ConnectionError('no juad today')):
            store.refresh()
        self._others_write(LING, ORM, TOFU)
        store.refresh()
        self.assertEqual((self._stored(), self._held()), (self.EVERYTHING, self.EVERYTHING))

    def test_added_between_two_attempts(self):
        for caught_up in (True, False):
            with self.subTest(caught_up=caught_up):
                _Store.setUp(self)
                self.redis.down = not caught_up
                store = self._attach()
                self.redis.down = False
                execute, tried = redis.client.Pipeline.execute, []

                def once(pipe, *args, **kwargs):
                    if tried:
                        return execute(pipe, *args, **kwargs)
                    tried.append(True)
                    self._others_write(TOFU)
                    raise redis.ConnectionError('no juad today')
                with patch('redis.client.Pipeline.execute', once):
                    self._notify(store, 'features', [LING, ORM])
                self.assertTrue(tried)
                store.refresh()
                self.assertEqual((self._stored(), self._held()), (self.EVERYTHING, self.EVERYTHING))


class SingleRenameTest(_Store):  # redis-refresh-keeps-renames, with no full set before it
    def test_a_refresh_keeps_it(self):
        uni = _f(key='uni', fid='2')
        for when in ('attached', 'first'):
            for given_up in (False, True):
                with self.subTest(when=when, given_up=given_up):
                    _Store.setUp(self)
                    self._others_write(_f('kwong', key='fwend'), uni)
                    renamed = _f('pastry', key='ling')
                    self.redis.down = when == 'first'
                    store = self._attach()
                    self.redis.down = given_up
                    self._notify(store, 'feature', renamed)
                    self.redis.down = False
                    self._others_write(_f('kwong', key='fwend'), dict(uni, version=2))
                    for _ in range(3):
                        store.refresh()
                        self.assertEqual(self._held(), ['1:1:ling', '2:2:uni'])
                        self.assertEqual(self.repo.feature('ling').get_string, 'pastry')
                        self.assertIsNone(self.repo.feature('fwend').get_string)


class HostNameTest(TestCase):  # featurehub_edge.request_url.host_name_escapes
    def test_refused(self):
        slashes = ('//', '///', '////', '/\\', '\\/', '\\\\', '/', '\\', '/\\/', '\\\\\\')
        for scheme in ('http:', 'HTTPS:', ''):
            for between in slashes:
                for host in ('tofu%61x', 'ling@tofu%C3%A9', 'ling:juad@tofu%61x', 'ling%40juad@tofu%61x'):
                    for url in (f'{scheme}{between}{host}/', f'{scheme}{between}{host}'):
                        for name, make in (
                                ('config', lambda: FeatureHubConfig(url, [CLIENT_KEY])),
                                ('snapshots', lambda: FeatureHubConfig(features_url=url)),
                                ('polling', lambda: PollingEdgeService(url, [CLIENT_KEY], FeatureHubRepository(), 0)),
                                ('streaming', lambda: StreamingEdgeClient(url, [CLIENT_KEY], FeatureHubRepository())),
                                ('updater', lambda: FeatureUpdater(url, CLIENT_KEY))):
                            with self.subTest(name, url=url), patch('socket.getaddrinfo') as looked_up:
                                with self.assertRaises(ValueError) as raised:
                                    make()
                                looked_up.assert_not_called()
                                self.assertNotIn('tofu', str(raised.exception).lower())

    def test_not_refused(self):
        for url in ('http://fiona.invalid/a%20b', 'http://fiona.invalid:80//a%20b', 'http://ling:p%61@fiona.invalid/%61'):
            with self.subTest(url):
                FeatureHubConfig(url, [CLIENT_KEY])
                FeatureUpdater(url, CLIENT_KEY)


    # what an error reporter would send, for either request made without a config
    def test_the_error_keeps_no_secrets(self):
        for request in (lambda: PollingRequest('http://tofu%40x', [CLIENT_KEY], FeatureHubRepository(), {'chago': 'juad'}),
                        lambda: SnapshotRequest('http://tofu%40x', FeatureHubRepository(), {'chago': 'juad'})):
            with self.subTest():
                try:
                    request()
                    self.fail('not refused')
                except ValueError as err:
                    kept = repr([frame.f_locals for frame, _ in traceback.walk_tb(err.__traceback__)][1:])
                for secret in ('tofu', CLIENT_KEY, 'juad'):
                    self.assertNotIn(secret, kept)


class ReplacedStoreTest(afresh._ShortIntervals):  # replaced_connection.stores
    def test_a_store_goes_on(self):
        for status in (403, 236):
            for how, replace in afresh.WAYS.items():
                with self.subTest(status, how=how):
                    before.RedisTest.setUp(self)
                    answers = [(200, 1), (status, 1)]

                    def answer(handler):
                        code, version = answers.pop(0) if answers else (200, 2)
                        return code, [{'id': 'e', 'features': [_f('kwong', version=version)]}]
                    hub = before._Hub(self, answer)
                    config = before._polling(self, hub, before.KEY, interval=0.05)
                    store = RedisFeatureStore(self.redis, backoff=0)
                    config.add_store(store)
                    self.repo = repository = config.repository()
                    asyncio.run(config.init(wait_for_ready=3))
                    self.assertTrue(afresh._until(lambda: any(self._flags(repository))))
                    replace(config)
                    asyncio.run(config.init(wait_for_ready=3))
                    self.assertTrue(afresh._until(lambda: repository.feature('ling-orm').get_version == 2))
                    store.flush()
                    self.assertEqual(before.RedisTest._stored(self), ['1:2:ling-orm'])
                    before.RedisTest._others_write(self, _f(version=3), _f(key='chago', fid='2'))
                    store.refresh()
                    self.assertEqual(before.RedisTest._held(self), ['1:3:ling-orm', '2:1:chago'])


# an application's own, without carry_on(): its first `fails` attempts fail
class _Own(EdgeService):
    def __init__(self, repository, fails):
        self._repository, self.fails, self.told = repository, fails, []

    async def context_change(self, header, attributes=None):
        self.told.append(header)
        if self.fails:
            self.fails -= 1
            raise OSError('no juad today')
        self._repository.receiver_for_context(header).notify('features', [_f(header)])


class OneUsersPlanTest(afresh._ShortIntervals):
    def test_an_own_connection_is_told_again(self):
        for replaced in (False, True):
            for plan in ('free', 'paid'):
                with self.subTest(replaced=replaced, plan=plan):
                    made = []

                    def make(repository, keys, url):
                        made.append(_Own(repository, 0 if replaced and not made else 1))
                        return made[-1]
                    config = FeatureHubConfig('http://chago.invalid', [SERVER_KEY], edge_provider=make)
                    self.addCleanup(config.close)
                    context = _orm(config)
                    if replaced:
                        context.build_sync()
                        config.edge_service_provider(make)
                    context.attribute_values('plan', plan)
                    with self.assertRaises(OSError):
                        context.build_sync()
                    # the last connection's features are still this plan's, unless it has changed
                    self.assertEqual(config.repository().readiness, Readiness.NotReady if not replaced else
                                     Readiness.Ready if plan == 'free' else Readiness.Stale)
                    context.build_sync()
                    self.assertEqual(made[-1].told, [_header(plan)] * 2)
                    self.assertEqual(context.feature('ling-orm').get_string, _header(plan))
                    self.assertEqual(config.repository().readiness, Readiness.Ready)
                    context.build_sync()
                    self.assertEqual(len(made[-1].told), 2)

    _stopped = afresh.StartsAfreshTest._stopped

    # free, paid and free again while the connection is stopped
    def test_the_plan_changes_and_changes_back(self):
        for status in (403, 236):
            for how, replace in afresh.WAYS.items():
                with self.subTest(status, how=how):
                    config, context, repository = self._stopped(status)
                    for plan in ('paid', 'free'):
                        context.attribute_values('plan', plan).build_sync()
                    self.assertEqual(repository.readiness, Readiness.Stale)
                    replace(config)
                    asyncio.run(config.init(wait_for_ready=3))
                    self.assertEqual(self.hub.contexts[2:3], [_header('free')])
                    self.assertEqual(repository.readiness, Readiness.Ready)
                    self.assertEqual(context.feature('ling-orm').get_string, _header('free'))
                    context.attribute_values('plan', 'paid').build_sync()
                    self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))

    # rejected before any features
    def test_the_plan_changes_while_it_has_failed(self):
        for how, replace in afresh.WAYS.items():
            with self.subTest(how):
                self._hub(403)
                config = before._polling(self, self.hub, interval=30)
                context, repository = _orm(config).build_sync(), config.repository()
                self.assertEqual(repository.readiness, Readiness.Failed)
                context.attribute_values('plan', 'paid').build_sync()
                self.assertEqual((repository.readiness, len(self.hub.contexts)), (Readiness.Failed, 1))
                replace(config)
                asyncio.run(config.init(wait_for_ready=3))
                self.assertEqual(self.hub.contexts[1:2], [_header('paid')])
                self.assertEqual(repository.readiness, Readiness.Ready)
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))

    # starts_afresh: a listener replaces the connection again, and a read uses the newest
    def test_a_read_uses_the_newest_connection(self):
        self._hub(403)
        config = before._polling(self, self.hub, interval=30)
        context, repository, again = _orm(config).build_sync(), config.repository(), []

        def listener(readiness):
            if readiness == Readiness.NotReady and not again:
                again.append(True)
                config.use_polling_edge_service(60, passive=True)
                config.get_or_create_edge_service()
        repository.register_readiness_listener(listener)
        config.use_polling_edge_service(40, passive=True)
        self.assertEqual(config.get_or_create_edge_service().interval, 60)
        context.feature('ling-orm')
        self.assertTrue(afresh._until(lambda: repository.readiness == Readiness.Ready))
        self.assertEqual(context.feature('ling-orm').get_string, _header('free'))
        self.assertEqual(len(self.hub.contexts), 2)
