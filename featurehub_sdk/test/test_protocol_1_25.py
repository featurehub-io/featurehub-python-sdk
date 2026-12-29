# featurehub-protocol.yaml 1.25.0 and 1.26.0, and feature-store.yaml 1.13.1: each test names the conformance check or rule it is for
import asyncio
import os
import tempfile
import time
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import redis

from featurehub_sdk.client_context import AnotherUserError, Readiness
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test import test_protocol_1_23 as errors
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.yaml_store import LocalYamlValueInterceptor, read_flag_values

INTERVAL = 0.4


# the one user's context, whose plan may change
def _orm(config, plan='free'):
    return config.new_context().user_key('orm').attribute_values('plan', plan)


class CarriesOnTest(TestCase):  # replaced-connection-carries-on
    def setUp(self):
        shorter = patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01)
        shorter.start()
        self.addCleanup(shorter.stop)

    def _start(self, key=SERVER_KEY, snapshot=False):
        self.shas = []
        self.count = 0

        def answer(handler):
            url = urlsplit(handler.path)
            query = parse_qs(url.query)
            self.shas.append(query.get('contextSha', [None])[0])
            self.count += 1
            asked = handler.headers.get('x-featurehub') or ','.join(
                f'{k}={query[k][0]}' for k in sorted(query) if k in ('plan', 'userkey')) or 'none'
            features = [_f(f'{self.count} {asked}')]
            return 200, features if snapshot else [{'id': 'e', 'features': features}]
        self.hub = before._Hub(self, answer)
        if snapshot:
            config = FeatureHubConfig(features_url=self.hub.url + '/features', send_context=True)
        else:
            config = FeatureHubConfig(self.hub.url, [key])
        self.addCleanup(config.close)
        config.use_polling_edge_service(0)
        return config

    def _passive(self, config):
        config.use_polling_edge_service(INTERVAL, passive=True)
        config.get_or_create_edge_service()

    # replaces the connection: by choosing another mode, or by closing the config and starting it again
    def _replace(self, config, how, meanwhile=None):
        if how == 'restarted':
            config.close()
        if meanwhile is not None:
            meanwhile()
        self._passive(config)
        if how != 'read':
            asyncio.run(config.init(wait_for_ready=5))

    def _value(self, context, expected):
        until = time.monotonic() + 3
        while context.feature('ling-orm').get_string != expected and time.monotonic() < until:
            time.sleep(0.01)
        self.assertEqual(context.feature('ling-orm').get_string, expected)

    WAYS = ('switched', 'restarted', 'read')  # read: nothing but reading a flag starts the new connection

    def test_the_first_request_has_the_users_context(self):
        for snapshot in (False, True):
            for how in self.WAYS:
                with self.subTest(how=how, snapshot=snapshot):
                    config = self._start(snapshot=snapshot)
                    context = _orm(config).build_sync()
                    self._replace(config, how)
                    self._value(context, f"2 {_header('free')}")
                    if not snapshot:
                        self.assertEqual(self.hub.contexts, [_header('free')] * 2)
                        self.assertEqual(self.shas, [sha256(_header('free').encode()).hexdigest()] * 2)
                    time.sleep(INTERVAL + 0.1)
                    self._value(context, f"3 {_header('free')}")  # one more, once the interval has passed
                    self.assertEqual(self.count, 3)

    def test_the_plan_changes_through_the_old_context(self):
        for how in self.WAYS:
            with self.subTest(how):
                config = self._start()
                context = _orm(config).build_sync()
                self._replace(config, how)
                self._value(context, f"2 {_header('free')}")
                context.attribute_values('plan', 'paid').build_sync()
                self.assertEqual(context.feature('ling-orm').get_string, f"3 {_header('paid')}")
                self.assertEqual(self.hub.contexts, [_header('free')] * 2 + [_header('paid')])
                self.assertEqual(config.repository().readiness, Readiness.Ready)

    def test_the_plan_changes_with_no_connection(self):
        config = self._start()
        context = _orm(config).build_sync()
        self._replace(config, 'restarted', lambda: context.attribute_values('plan', 'paid').build_sync())
        self.assertEqual(self.hub.contexts, [_header('free'), _header('paid')])
        self.assertEqual(context.feature('ling-orm').get_string, f"2 {_header('paid')}")
        self.assertEqual(config.repository().readiness, Readiness.Ready)

    def test_with_no_connection_the_features_are_not_the_new_plans(self):
        config = self._start()
        context = _orm(config).build_sync()
        config.close()
        context.build_sync()
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        context.attribute_values('plan', 'paid').build_sync()
        self.assertEqual(config.repository().readiness, Readiness.Stale)
        self.assertEqual(self.count, 1)

    def test_a_client_evaluated_key(self):
        for how in self.WAYS:
            with self.subTest(how):
                config = self._start(CLIENT_KEY)
                asyncio.run(config.init(wait_for_ready=5))
                context = _orm(config).build_sync()
                self._replace(config, how)
                self._value(context, '2 none')
                time.sleep(INTERVAL + 0.1)
                self._value(context, '3 none')
                self.assertEqual(self.count, 3)

    def test_it_is_still_for_the_same_user(self):  # single_context.one_user
        config = self._start()
        _orm(config).build_sync()
        self._replace(config, 'switched')
        with self.assertRaises(AnotherUserError):
            config.new_context().user_key('kwong').build_sync()
        config.close()  # what is held is still orm's
        with self.assertRaises(AnotherUserError):
            config.new_context().user_key('kwong').build_sync()
        self.assertEqual(self.count, 2)

    # replaced while the change is on its way: build() goes on to the new connection, and returns with its features
    def test_replaced_while_the_plan_is_changing(self):
        config = self._start()
        context = _orm(config).build_sync()
        answer, replaced = self.hub.answer, []

        def slow(handler):
            if not replaced:
                replaced.append(True)
                self._passive(config)
            return answer(handler)
        self.hub.answer = slow
        context.attribute_values('plan', 'paid').build_sync()
        self.assertEqual(context.feature('ling-orm').get_string, f"3 {_header('paid')}")
        self.assertEqual(self.hub.contexts, [_header('free')] + [_header('paid')] * 2)
        self.assertEqual(config.repository().readiness, Readiness.Ready)

    def test_nothing_starts_a_connection_that_was_never_started(self):
        config = self._start(CLIENT_KEY)
        context = config.new_context()
        self._passive(config)
        context.feature('ling-orm')
        time.sleep(0.1)
        self.assertEqual(self.count, 0)


class RestartedTest(TestCase):  # another-user-after-restart (1.26.0)
    def _config(self, key=SERVER_KEY):
        self.hub = before._Hub(self)
        return before._polling(self, self.hub, key)

    def _refused(self, config):
        requests, held = len(self.hub.contexts), config.repository().feature('ling-orm').get_string
        for other in (config.new_context().user_key('kwong'), config.new_context()):
            with self.assertRaises(AnotherUserError):
                other.build_sync()
        self.assertEqual(len(self.hub.contexts), requests)
        self.assertEqual(config.repository().feature('ling-orm').get_string, held)

    def test_a_server_evaluated_key_is_still_for_the_same_user(self):
        config = self._config()
        _orm(config).build_sync()
        config.close()
        self._refused(config)
        asyncio.run(config.init())
        self._refused(config)
        _orm(config, 'paid').build_sync()
        self.assertEqual(self.hub.contexts[-1], _header('paid'))
        another = self._config()
        another.new_context().user_key('kwong').build_sync()
        self.assertEqual(self.hub.contexts[-1], 'userkey=kwong')

    def test_a_client_evaluated_key_is_for_any_number(self):
        config = self._config(CLIENT_KEY)
        for user in ('orm', 'kwong'):
            config.new_context().user_key(user).build_sync()
        config.close()
        config.new_context().user_key('fiona').build_sync()
        asyncio.run(config.init())
        config.new_context().user_key('chago').build_sync()

    def test_your_own_server_may_be_sent_another_user(self):  # afterwards.send_context
        hub = before._Hub(self, lambda handler: (200, [_f('kwong')]))
        config = FeatureHubConfig(features_url=hub.url + '/features', send_context=True)
        self.addCleanup(config.close)
        config.use_polling_edge_service(0)
        config.new_context().user_key('orm').build_sync()
        config.close()
        asyncio.run(config.init())
        config.new_context().user_key('kwong').build_sync()


class PathEscapesTest(TestCase):  # request-urls.path-escapes
    def test_as_given(self):
        for how in ('poll', 'stream', 'update'):
            with self.subTest(how):
                paths = []

                def answer(handler):
                    paths.append(handler.path)
                    return 200, b''
                host = before._Hub(self, answer, 'text/event-stream').url + '/a%7eb%7E%2d'
                if how == 'update':
                    FeatureUpdater(host, CLIENT_KEY).update('ling', value='kwong')
                else:
                    config = FeatureHubConfig(host, [CLIENT_KEY])
                    if how == 'poll':
                        config.use_polling_edge_service(0)
                    asyncio.run(config.init())
                    time.sleep(0.15)
                    config.close()
                self.assertTrue(paths[0].startswith('/a%7eb%7E%2d/features'), paths)


class SingleFeaturesTest(TestCase):  # store-first-write-given-up, with only single features
    setUp, _attach, _notify = before.RedisTest.setUp, before.RedisTest._attach, before.RedisTest._notify
    _others_write, _stored, _held = before.RedisTest._others_write, before.RedisTest._stored, before.RedisTest._held

    def test_the_stored_set_is_loaded(self):
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                before.RedisTest.setUp(self)
                self._others_write(_f(key='ling'), _f(fid='2', key='orm'))
                newer = _f(key='ling', version=2)
                with patch.object(self.redis, 'pipeline', side_effect=redis.ConnectionError('no juad today')):
                    if unreadable:
                        self.redis.down = True
                        store = self._attach()
                        self._notify(store, 'feature', newer)
                        self.redis.down = False
                    else:
                        self.redis.before_read = lambda: self.repo.notify('feature', newer)
                        store = self._attach()
                        store.flush()
                    store.refresh()
                self.assertEqual(self._held(), ['1:2:ling', '2:1:orm'])


class YamlErrorsTest(TestCase):  # errors-in-logs
    SECRETS = ('always-wonder',)
    setUp, _check, _logged = before.LogsTest.setUp, before.LogsTest._check, errors.ErrorsInLogsTest._logged

    def test_files_that_cannot_be_read(self):
        for text in ('flagValues:\n  chago: *always-wonder\n', 'flagValues:\n  always-wonder: 1\n  always-wonder: 2\n',
                     'flagValues:\n  chago: "always-wonder\n', 'flagValues:\n  chago: !always-wonder 1\n',
                     'always-wonder\n', 'flagValues: always-wonder\n',
                     '%always-wonder 1\n---\nflagValues:\n  chago: 1\n'):
            with self.subTest(text):
                with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as file:
                    file.write(text)
                self.addCleanup(os.unlink, file.name)
                read_flag_values(file.name)
                LocalYamlValueInterceptor(file.name)
                self._check(text)
