# featurehub-protocol.yaml 1.28.8 and feature-store.yaml 1.14.0: each test names the conformance check or rule it is for
import asyncio
import json
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.edge_service import EdgeService
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm


class NeverFilledTest(TestCase):  # store-never-filled
    setUp, _attach, _notify = before.RedisTest.setUp, before.RedisTest._attach, before.RedisTest._notify
    _others_write, _stored, _held = before.RedisTest._others_write, before.RedisTest._stored, before.RedisTest._held

    # Redis is empty when it is first read, and can't be written once FeatureHub's features come
    def _given_up(self, *updates):
        NeverFilledTest.setUp(self)
        store = self._attach()
        self.redis.down = True
        for update in updates:
            self._notify(store, *update)
        with self.assertRaises(Exception):
            store.refresh()
        self.assertEqual(self._stored(), [])
        self.redis.down = False
        return store

    SET = ('features', [_f(key='ling'), _f(key='orm', fid='2'), _f(key='uni', fid='3')])

    def test_the_next_refresh_writes_it(self):
        store = self._given_up(self.SET, ('feature', _f(key='ling', version=2)),
                               ('delete_feature', {'id': '3', 'key': 'uni'}))
        store.refresh()
        self.assertEqual(self._stored(), ['1:2:ling', '2:1:orm'])
        self.assertEqual(self._held(), ['1:2:ling', '2:1:orm'])
        self.other.flushall()
        store.refresh()
        self.assertEqual(self._stored(), [])  # it may hold features that have since been deleted

    def test_another_process_filled_it(self):
        store = self._given_up(self.SET)
        self._others_write(_f(key='ling', version=5), _f(key='tofu', fid='4'))
        stored = self.other.get(before.FEATURES)
        store.refresh()
        self.assertEqual(self.other.get(before.FEATURES), stored)
        self.assertEqual(self._held(), ['1:5:ling', '2:1:orm', '3:1:uni', '4:1:tofu'])
        self.other.flushall()
        store.refresh()
        self.assertEqual(self._stored(), [])

    # after the refresh has found nothing, and before its write
    def test_another_process_fills_it_first(self):
        store = self._given_up(self.SET)
        write = store._write

        def later(*args):
            self._others_write(_f(key='ling', version=5), _f(key='tofu', fid='4'))
            return write(*args)
        with patch.object(store, '_write', later):
            store.refresh()
        everything = ['1:5:ling', '2:1:orm', '3:1:uni', '4:1:tofu']
        self.assertEqual((self._stored(), self._held()), (everything, everything))

    def test_only_single_features(self):
        store = self._given_up(('feature', _f(key='ling')))
        store.refresh()
        self.assertEqual(self._stored(), [])


class _Transport(EdgeService):  # an application's own
    def __init__(self, repository, report):
        report(repository)


REPORTS = {
    'failed': lambda repository: repository.notify('failed', None),
    'stale': lambda repository: repository.mark_environment_stale(),
}


class ReplacedConnectionTest(TestCase):  # replaced-connection-starts-afresh
    def _flags(self, repository):
        return repository.connection_failed, repository.environment_stale, repository.readiness

    # the new connection stops, or has features, while it is being made
    def test_what_happens_as_it_is_made(self):
        for had_features in (False, True):
            for last in REPORTS:
                for new in (*REPORTS, 'features'):
                    with self.subTest(had_features=had_features, last=last, new=new):
                        reports = [lambda repository: None, REPORTS.get(new) or (
                            lambda repository: repository.notify('features', [_f('new', version=2)]))]
                        config = FeatureHubConfig('http://chago.invalid', [CLIENT_KEY], edge_provider=lambda r, k, u:
                                                  _Transport(r, reports.pop(0)))
                        self.addCleanup(config.close)
                        config.get_or_create_edge_service()
                        repository, told = config.repository(), []
                        if had_features:
                            repository.notify('features', [_f()])
                        REPORTS[last](repository)
                        repository.register_connection_failed_listener(lambda: told.append('failed'))
                        repository.register_environment_stale_listener(lambda: told.append('stale'))
                        told.clear()
                        config.edge_service_provider(config.edge_service_provider())
                        config.get_or_create_edge_service()
                        readiness = Readiness.Ready if new == 'features' else Readiness.Stale if had_features else \
                            Readiness.Failed if new == 'failed' else Readiness.NotReady
                        self.assertEqual(self._flags(repository), (new == 'failed', new == 'stale', readiness))
                        self.assertEqual(told, [] if new == 'features' else [new])

    def test_one_that_can_not_be_made(self):
        for had_features in (False, True):
            for last in REPORTS:
                with self.subTest(had_features=had_features, last=last):
                    def broken(repository):
                        raise ValueError('an invalid timeout')
                    reports = [lambda repository: None, broken, lambda repository: None]
                    config = FeatureHubConfig('http://chago.invalid', [CLIENT_KEY], edge_provider=lambda r, k, u:
                                              _Transport(r, reports.pop(0)))
                    self.addCleanup(config.close)
                    config.get_or_create_edge_service()
                    repository, told = config.repository(), []
                    if had_features:
                        repository.notify('features', [_f()])
                    REPORTS[last](repository)
                    flags = self._flags(repository)
                    repository.register_readiness_listener(told.append)
                    told.clear()
                    config.edge_service_provider(config.edge_service_provider())
                    with self.assertRaises(ValueError):
                        config.get_or_create_edge_service()
                    self.assertEqual((self._flags(repository), told), (flags, []))
                    config.get_or_create_edge_service()  # and the next one that can be starts afresh
                    self.assertEqual(self._flags(repository)[:2], (False, False))

    # a readiness listener replaces the connection again when it is told NotReady
    def test_replaced_again_by_a_listener(self):
        answers = [403]
        hub = before._Hub(self, lambda handler: (answers.pop(0) if answers else 200, [
            {'id': 'e', 'features': [_f(handler.headers.get('x-featurehub'))]}]))
        config = before._polling(self, hub, interval=30)
        context, again = _orm(config).build_sync(), []

        def listener(readiness):
            if readiness == Readiness.NotReady and not again:
                again.append(True)
                config.use_polling_edge_service(60)
                config.get_or_create_edge_service()
        self.assertEqual(config.repository().readiness, Readiness.Failed)
        config.repository().register_readiness_listener(listener)
        config.use_polling_edge_service(40)
        edge = config.get_or_create_edge_service()
        self.assertTrue(again)
        self.assertEqual((edge.interval, edge._replaced), (60, False))
        context.attribute_values('plan', 'paid').build_sync()
        self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
        self.assertEqual(hub.contexts[1:], [_header('paid')])

    # the plan changes as the connection is replaced, by another or by the same edge service given again
    def test_the_plan_changes_as_it_is_replaced(self):
        for same in (False, True):
            for when in ('before', 'during'):
                with self.subTest(same=same, when=when):
                    hub, made = before._Hub(self), []

                    def provider(repository, keys, url):
                        if not made or not same:
                            made.append(PollingEdgeService(url, keys, repository, 30))
                        return made[-1]
                    config = FeatureHubConfig(hub.url, [SERVER_KEY], edge_provider=provider)
                    self.addCleanup(config.close)
                    context = _orm(config).build_sync()
                    edge = made[0]
                    change = edge.context_change

                    async def replaced(header, attributes=None):
                        edge.context_change = change
                        if when == 'before':
                            config.edge_service_provider(provider)
                            config.get_or_create_edge_service()
                        else:
                            config.edge_service_provider(provider)
                        await change(header, attributes)
                    edge.context_change = replaced
                    context.attribute_values('plan', 'paid').build_sync()
                    self.assertEqual(hub.contexts[-1], _header('paid'))
                    self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                    self.assertEqual(config.repository().readiness, Readiness.Ready)


class HostNameTest(TestCase):  # featurehub_edge.request_url.host_name_escapes
    def test_refused(self):
        for url in ('http://tofu%25x/', 'tofu%25x', '\t//tofu%40x/', '\x01//tofu%40x', ' \n//tofu%40x', '\x00http://tofu%40x',
                    'http:/\t/tofu%40x/', 'http:\r\n//tofu%25x', 'ht\ttp:/\n/ling:juad@tofu%2Fx/', '\u00a0//tofu%40x'):
            for name, make in (
                    ('config', lambda: FeatureHubConfig(url, [CLIENT_KEY])),
                    ('snapshots', lambda: FeatureHubConfig(features_url=url)),
                    ('polling', lambda: PollingEdgeService(url, [CLIENT_KEY], FeatureHubRepository(), 0)),
                    ('updater', lambda: FeatureUpdater(url, CLIENT_KEY))):
                with self.subTest(name, url=url), patch('socket.getaddrinfo') as looked_up:
                    with self.assertRaises(ValueError) as raised:
                        make()
                    looked_up.assert_not_called()
                    self.assertNotIn('tofu', str(raised.exception).lower())
