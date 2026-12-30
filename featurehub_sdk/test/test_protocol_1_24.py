# featurehub-protocol.yaml 1.24.0 and feature-store.yaml 1.13.0: each test names the conformance check or rule it is for
import asyncio
import json
import logging
import os
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import patch

import redis

from featurehub_sdk.client_context import AnotherUserError, Readiness
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.polling_request import PollingRequest
from featurehub_sdk.snapshot_request import SnapshotRequest
from featurehub_sdk.streaming_edge_service import _StreamingThread
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test import test_protocol_1_23 as errors
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.yaml_store import LocalYamlValueInterceptor

OLD, NEW = _f('old', version=9), _f('new')


# calls action when the SDK logs a message with text in it, on the thread that logs it
class _WhenLogged(logging.Handler):
    def __init__(self, test, text, action):
        super().__init__(logging.WARNING)
        self.text, self.action = text, action
        logger = logging.getLogger('featurehub_sdk')
        logger.addHandler(self)
        test.addCleanup(logger.removeHandler, self)

    def emit(self, record):
        if self.text in record.getMessage() and self.action is not None:
            action, self.action = self.action, None
            action()


class ReplacedConnectionTest(TestCase):  # replaced-connection
    def _config(self, first, mode='poll'):
        self.released = threading.Event()
        self.arrived = threading.Event()
        self.addCleanup(self.released.set)
        count = []

        def answer(handler):
            count.append(1)
            if len(count) == 1:
                self.arrived.set()
                self.released.wait(5)
                status, features = first
            else:
                status, features = 200, [NEW]
            if mode == 'stream' and len(count) == 1:
                return status, b'event: features\ndata: ' + json.dumps(features).encode() + b'\n\n' + (
                    b'event: config\ndata: {"edge.stale": true}\n\n' if self.stale else b'')
            return status, features if mode == 'snapshot' else [{'id': 'e', 'features': features}]
        self.stale = False
        self.hub = before._Hub(self, answer, 'text/event-stream')  # polling doesn't look at it
        if mode == 'snapshot':
            config = FeatureHubConfig(features_url=self.hub.url + '/features')
        else:
            config = FeatureHubConfig(self.hub.url, [CLIENT_KEY])
        self.addCleanup(config.close)
        if mode != 'stream':
            config.use_polling_edge_service(0)
        return config

    # another connection, in another mode, for the same context
    def _replace(self, config):
        config.use_polling_edge_service(30, passive=True)
        edge = config.get_or_create_edge_service()
        threading.Thread(target=lambda: asyncio.run(edge.poll()), daemon=True).start()

    def _check(self, config):
        repository = config.repository()
        until = time.monotonic() + 5
        while repository.feature('ling-orm').get_string != 'new' and time.monotonic() < until:
            time.sleep(0.01)
        self.released.set()
        time.sleep(0.15)
        self.assertEqual(repository.feature('ling-orm').get_string, 'new')
        self.assertEqual((repository.readiness, repository.connection_failed, repository.environment_stale),
                         (Readiness.Ready, False, False))

    ANSWERS = ((200, [OLD]), (403, []), (236, [OLD]))

    def test_the_old_request_is_answered_later(self):
        for mode in ('poll', 'snapshot', 'stream'):
            for answer in self.ANSWERS:
                for released_first in (False, True):
                    with self.subTest(mode=mode, status=answer[0], released_first=released_first):
                        config = self._config(answer, mode)
                        threading.Thread(target=lambda: asyncio.run(config.init()), daemon=True).start()
                        self.assertTrue(self.arrived.wait(5))
                        if released_first:
                            config.get_or_create_edge_service().close()
                            self.released.set()
                        self._replace(config)
                        self._check(config)

    # replaced after the old answer was found to be wanted, and before it is used
    def test_replaced_while_the_old_answer_is_being_read(self):
        for mode, owner, name in (('poll', PollingRequest, '_read_features'),
                                  ('snapshot', SnapshotRequest, 'context_number'),
                                  ('stream', _StreamingThread, '_check_data')):
            with self.subTest(mode):
                config = self._config((200, [OLD]), mode)
                self.released.set()
                original, replaced = getattr(owner, name), []
                static = isinstance(owner.__dict__[name], staticmethod)

                def reading(this, *args):
                    result = original.fget(this) if isinstance(original, property) else \
                        original(*args) if static else original(this, *args)
                    if not replaced:
                        replaced.append(True)
                        self._replace(config)
                    return result
                with patch.object(owner, name, property(reading) if isinstance(original, property) else reading):
                    asyncio.run(config.init())
                    self._check(config)
                self.assertEqual(len(replaced), 1)

    def test_replaced_while_the_old_rejection_is_being_handled(self):
        config = self._config((403, []))
        self.released.set()
        fetch, replaced = PollingRequest.fetch, []

        def fetched(this, wanted):
            result = fetch(this, wanted)
            if not replaced:
                replaced.append(True)
                self._replace(config)
            return result
        with patch.object(PollingRequest, 'fetch', fetched):
            asyncio.run(config.init())
            self._check(config)

        config = self._config((403, []), 'stream')
        self.released.set()
        _WhenLogged(self, 'rejected the API key', lambda: self._replace(config))
        asyncio.run(config.init())
        self._check(config)

    def test_replaced_while_the_old_stale_environment_is_being_handled(self):
        for mode in ('poll', 'stream'):
            with self.subTest(mode):
                config = self._config((236 if mode == 'poll' else 200, [NEW]), mode)
                self.stale = True
                self.released.set()
                _WhenLogged(self, 'environment is stale', lambda: self._replace(config))
                asyncio.run(config.init())
                time.sleep(0.1)
                self._check(config)

    # an answer's features are used, and a listener told of them replaces the connection: that the environment is stale,
    # which came with them and is still waiting to be handled, is dropped (1.28.4)
    def test_replaced_by_a_listener_before_the_stale_environment_is_handled(self):
        for mode in ('poll', 'stream'):  # a snapshot can't say that it is stale
            with self.subTest(mode):
                config, replaced = self._config((200 if mode == 'stream' else 236, [dict(NEW, value='old')]), mode), []
                self.stale = True
                self.released.set()

                def replace(_):
                    if not replaced:
                        replaced.append(True)
                        self._replace(config)
                config.repository().register_raw_update_listener(replace)
                stale = []
                config.register_environment_stale_listener(lambda: stale.append(True))
                asyncio.run(config.init())
                time.sleep(0.1)
                self._check(config)
                self.assertEqual((len(replaced), stale), (1, []))


class FirstWriteGivenUpTest(TestCase):  # store-first-write-given-up
    setUp, _attach, _notify = before.RedisTest.setUp, before.RedisTest._attach, before.RedisTest._notify
    _others_write, _stored, _held = before.RedisTest._others_write, before.RedisTest._stored, before.RedisTest._held

    def _writes_fail(self):
        return patch.object(self.redis, 'pipeline', side_effect=redis.ConnectionError('no juad today'))

    def _check(self, store):
        for _ in range(2):
            store.refresh()
            self.assertEqual(self._stored(), ['1:1:ling', '2:1:orm'])
            self.assertEqual(self._held(), ['1:2:ling'])
        self._others_write(_f(key='ling'), _f(fid='2', key='orm'), _f(fid='3', key='uni'))

    def _written(self, store):
        store.refresh()
        self.assertEqual(self._stored(), ['1:2:ling', '3:1:uni'])
        self.assertEqual(self._held(), ['1:2:ling', '3:1:uni'])
        self.other.flushall()
        store.refresh()
        self.assertEqual(self._stored(), [])

    def test_redis_could_not_be_read_at_first(self):
        self._others_write(_f(key='ling'), _f(fid='2', key='orm'))
        self.redis.down = True
        store = self._attach()
        self._notify(store, 'features', [_f(key='ling', version=2)])
        self.redis.down = False
        with self._writes_fail():
            self._check(store)
        self._written(store)

    def test_a_set_that_came_while_connecting(self):
        self._others_write(_f(key='ling'), _f(fid='2', key='orm'))
        self.redis.before_read = lambda: self.repo.notify('features', [_f(key='ling', version=2)])
        with self._writes_fail():
            store = self._attach()
            store.flush()
            self._check(store)
        self._written(store)

    def test_a_newer_update_meanwhile(self):  # each try is with the features as they are then
        self._others_write(_f(key='ling'), _f(fid='2', key='orm'))
        self.redis.down = True
        store = self._attach()
        self._notify(store, 'features', [_f(key='ling', version=2)])
        self.redis.down = False
        with self._writes_fail():
            store.refresh()
            self._notify(store, 'feature', _f(key='ling', version=3))
        self._others_write(_f(key='ling'), _f(fid='2', key='orm'), _f(fid='3', key='uni'))
        store.refresh()
        self.assertEqual(self._stored(), ['1:3:ling', '3:1:uni'])


class UserTest(TestCase):
    def test_keys_that_look_the_same(self):  # another-user-refused: compared by code unit
        hub = before._Hub(self)
        config = before._polling(self, hub)
        config.new_context().user_key('orm\u00e9').build_sync()
        with self.assertRaises(AnotherUserError) as raised:
            config.new_context().user_key('orme\u0301').build_sync()
        self.assertNotIn('orm', str(raised.exception).replace('information', ''))
        self.assertEqual(len(hub.contexts), 1)

    def test_starting_does_not_say_who_the_user_is(self):  # start-before-the-user
        config = before._polling(self, before._Hub(self))
        asyncio.run(config.init())
        config.new_context().user_key('orm').build_sync()
        with self.assertRaises(AnotherUserError):
            config.new_context().user_key('kwong').build_sync()

    def test_reading_while_the_context_changes(self):  # first-request-has-context
        for interval, passive in ((0, False), (0, True), (30, False), (30, True)):
            with self.subTest(interval=interval, passive=passive):
                hub = before._Hub(self)
                features = hub.answer

                def answer(handler):
                    time.sleep(0.15)
                    return features(handler)
                hub.answer = answer
                config = before._polling(self, hub, SERVER_KEY, interval, passive)
                context, done = config.new_context(), threading.Event()

                def read():
                    while not done.is_set():
                        context.feature('ling-orm').get_string
                        context.feature('tofu').get_flag
                        time.sleep(0.001)
                readers = [threading.Thread(target=read, daemon=True) for _ in range(3)]
                for reader in readers:
                    reader.start()
                time.sleep(0.05)
                for plan in ('free', 'paid'):
                    config.new_context().user_key('orm').attribute_values('plan', plan).build_sync()
                time.sleep(0.05)
                done.set()
                for reader in readers:
                    reader.join(5)
                self.assertEqual(hub.contexts, [_header('free'), _header('paid')])


class ErrorsInLogsTest(TestCase):  # errors-in-logs
    SECRETS = ('always-wonder', 'tofu-query', 'pastrykey', 'sirilak')
    setUp, _check, _logged = before.LogsTest.setUp, before.LogsTest._check, errors.ErrorsInLogsTest._logged

    def test_a_200_that_is_not_an_event_stream(self):
        url = 'http://ling:always-wonder@kwong/fh?q=tofu-query&apiKey=pastrykey&u=sirilak'
        port = errors._raw_server(self, f'HTTP/1.1 200 {url}\r\nContent-Type: {url}\r\nContent-Length: 0\r\n\r\n'
                                  .encode())
        found = before.LogsTest._use(self, f'http://ling:always-wonder@127.0.0.1:{port}/fh?q=tofu-query', 'stream')
        self._logged('other than an event stream')
        self._check('stream', *found)

    def test_a_yaml_interceptor(self):
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as file:
            file.write('flagValues:\n  ling: *always-wonder\n')
        self.addCleanup(os.unlink, file.name)
        LocalYamlValueInterceptor(file.name)
        self._logged('line 2')
        self._check('yaml')
