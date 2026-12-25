# featurehub-protocol.yaml 1.14.0 to 1.22.0, feature-store.yaml 1.6.0 to 1.11.0 and rollout-strategies.yaml 2.1.3 and
# 2.1.4: each test names the conformance check or rule it is for
import asyncio
import http.server
import io
import json
import logging
import multiprocessing
import os
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import patch

import fakeredis
import redis

from featurehub_sdk.client_context import Readiness, RolloutStrategyAttribute
from featurehub_sdk.feature_snapshot import features_sha
from featurehub_sdk.feature_store import SOURCE_REDIS_STORE, FeatureStoreTarget
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.strategy_matchers import MatcherRegistry
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _Listening, _f, _header, _plan
from featurehub_sdk.test.test_redis_store import FEATURES, KEY, SHA, _Redis
from featurehub_sdk.yaml_store import LocalYamlFeatureStore

STORE = (SOURCE_REDIS_STORE,)


# answers each GET (and PUT) with answer(handler) -> (status, body)
class _Hub:
    def __init__(self, test, answer=None, content_type='application/json'):
        self.contexts = []
        self.answer = answer or (lambda handler: (200, [{'id': 'e', 'features': [_f(
            handler.headers.get('x-featurehub') or 'kwong')]}]))
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                hub.contexts.append(self.headers.get('x-featurehub'))
                status, body = hub.answer(self)
                body = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self):
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                self.do_GET()

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        self.port = server.server_port
        self.url = f'http://127.0.0.1:{self.port}'
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)


def _polling(test, hub, key=SERVER_KEY, interval=0.0, passive=False):
    config = FeatureHubConfig(hub.url, [key])
    test.addCleanup(config.close)
    with patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01):
        config.use_polling_edge_service(interval, passive=passive)
        config.get_or_create_edge_service()
    return config


class NewContextTest(TestCase):  # new-context-single-update
    def test_single_updates_wait_for_the_full_set(self):
        for source in ((), STORE):
            with self.subTest(source=source):
                on = _Listening('ling-orm', 'uni')
                on.notify('features', [_f('free', version=5)])
                on.repo.not_ready()
                on.notify('feature', _f('paid', version=9), *source)
                on.notify('feature', _f('paid', fid='2', key='uni'), *source)
                on.notify('delete_feature', _f(version=9), *source)
                self.assertEqual((on.values, on.told, on.changed), ({'ling-orm': 'free', 'uni': None}, [], []))
                self.assertEqual(on.repo.readiness, Readiness.Stale)
                on.notify('features', [_f('paid', version=1)], *source)  # whatever the versions
                self.assertEqual(on.values, {'ling-orm': 'paid', 'uni': None})
                self.assertEqual(on.repo.readiness, Readiness.Ready)
                on.notify('feature', _f('paid again', version=2), *source)
                self.assertEqual(on.values['ling-orm'], 'paid again')

    def test_an_empty_set_stays_empty(self):
        on = _Listening('ling-orm')
        on.notify('features', [])
        on.repo.not_ready()
        on.notify('feature', _f('paid'))
        self.assertEqual(on.values, {'ling-orm': None})

    def test_raw_listeners_are_still_told(self):
        on, raw = _Listening('ling-orm'), []
        on.notify('features', [_f()])
        on.repo.register_raw_update_listener(raw.append)
        on.repo.not_ready()
        on.notify('feature', _f('paid', version=2))
        self.assertEqual(len(raw), 1)

    def test_a_listener_that_changes_the_context(self):  # context-changed-by-a-listener
        for readiness_listener in (True, False):
            with self.subTest(readiness_listener=readiness_listener):
                on, changed = _Listening('ling-orm'), []

                def change(*_):
                    if not changed:
                        changed.append(True)
                        on.repo.not_ready()
                if readiness_listener:
                    on.repo.register_readiness_listener(lambda r: change() if r == Readiness.Ready else None)
                else:
                    on.repo.register_feature_listener('ling-orm', change)
                on.notify('features', [_f('free', version=5)])
                self.assertEqual(on.repo.readiness, Readiness.Stale)
                self.assertEqual(on.repo.wait_for_ready(0.05), Readiness.Stale)
                on.notify('features', [_f('paid', version=1)])
                self.assertEqual((on.repo.readiness, on.values), (Readiness.Ready, {'ling-orm': 'paid'}))

    # with a transport: build() called by a listener is on the thread that would fetch what it waits for
    def test_a_listener_that_builds(self):
        hub = _Hub(self)
        config, built = _polling(self, hub), []

        def change(_):
            if not built:
                built.append(True)
                _plan(config, 'paid')
        config.repository().register_feature_listener('ling-orm', change)
        started = time.monotonic()
        _plan(config, 'free')
        until = time.monotonic() + 5
        while config.repository().feature('ling-orm').get_string != _header('paid') and time.monotonic() < until:
            time.sleep(0.01)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        self.assertEqual(hub.contexts, [_header('free'), _header('paid')])

    # the plan goes from free to paid and back while each request is held: neither old answer is used
    def test_there_and_back(self):
        go = threading.Event()
        self.addCleanup(go.set)
        count = []

        def answer(handler):
            count.append(1)
            number = len(count)
            if number == 1:
                go.wait(5)
            return 200, [{'id': 'e', 'features': [_f(f'answer {number}')]}]
        hub = _Hub(self, answer)
        config = _polling(self, hub)
        threads = []
        for plan in ('free', 'paid', 'free'):
            threads.append(threading.Thread(target=_plan, args=(config, plan), daemon=True))
            threads[-1].start()
            time.sleep(0.1)
        go.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(config.repository().feature('ling-orm').get_string, 'answer 2')
        self.assertEqual(hub.contexts, [_header('free')] * 2)


class OutOfDateStoreTest(TestCase):  # renamed-feature-store, store-does-not-undo-renames
    def test_a_stores_older_copy_is_ignored(self):
        for status in ('features', 'feature'):
            for older in (_f('a', key='orm'), _f('a', key='ling', type='JSON')):
                with self.subTest(status=status, older=older):
                    on = _Listening('ling', 'orm', 'uni')
                    on.notify('features', [_f('a', key='ling')])
                    on.notify(status, [older] if status == 'features' else older, *STORE)
                    self.assertEqual((on.values, on.told), ({'ling': 'a', 'orm': None, 'uni': None}, []))
                    newer = _f('b', key='uni', version=2)
                    on.notify(status, [newer] if status == 'features' else newer, *STORE)
                    self.assertEqual(on.values, {'ling': None, 'orm': None, 'uni': 'b'})

    def test_featurehub_renames_the_stores(self):
        on = _Listening('ling', 'orm')
        on.notify('features', [_f('a', key='orm')], *STORE)
        on.notify('features', [_f('a', key='ling')])
        self.assertEqual(on.values, {'ling': 'a', 'orm': None})

    def test_another_feature_with_the_new_key(self):
        for version in (1, 5):
            for order in (1, -1):
                with self.subTest(version=version, order=order):
                    on = _Listening('ling', 'orm')
                    on.notify('features', [_f('a', key='ling')])
                    on.notify('features', [_f('a', key='orm'),
                                           _f('b', fid='2', key='ling', version=version)][::order], *STORE)
                    self.assertEqual(on.values, {'ling': 'a', 'orm': None})

    def test_not_after_a_context_change(self):
        on = _Listening('ling', 'orm')
        on.notify('features', [_f('free', key='ling')])
        on.repo.not_ready()
        on.notify('features', [_f('paid', key='orm')], *STORE)
        self.assertEqual(on.values, {'ling': None, 'orm': 'paid'})


class InvalidVersionTest(TestCase):  # version-not-a-number
    def test_only_that_feature_is_ignored(self):
        for version in ('kwong', '5', None, True, float('nan')):
            for source in ((), STORE):
                with self.subTest(version=version, source=source):
                    on = _Listening('ling', 'orm')
                    on.notify('features', [_f('a', key='ling', version=2),
                                           _f('b', fid='2', key='orm', version=version)], *source)
                    self.assertEqual(on.values, {'ling': 'a', 'orm': None})
                    on.notify('feature', _f('c', key='ling', version=version), *source)
                    self.assertEqual(on.values, {'ling': 'a', 'orm': None})


class OneUserTest(TestCase):  # another-user-refused
    def _refused(self, config, hub, *user):
        requests, context = len(hub.contexts), config.new_context()
        for key in user:
            context.user_key(key)
        with self.assertRaises(ValueError) as raised:
            context.build_sync()
        for name in ('orm', 'kwong'):
            self.assertNotIn(name, str(raised.exception))
        self.assertEqual(len(hub.contexts), requests)
        self.assertEqual(config.repository().readiness, Readiness.Ready)

    def test_another_user_signing_in_and_signing_out(self):
        hub = _Hub(self)
        for first, others in (('orm', (['kwong'], [], [''])), ('', (['kwong'],)), (None, (['kwong'],))):
            for passive in (False, True):
                with self.subTest(first=first, passive=passive):
                    config = _polling(self, hub, passive=passive)
                    context = config.new_context()
                    if first is not None:
                        context.user_key(first)
                    context.attribute_values('plan', 'free').build_sync()
                    for other in others:
                        self._refused(config, hub, *other)
                    held = config.repository().feature('ling-orm').get_string
                    context.attribute_values('plan', 'paid').build_sync()  # the user's own plan may change
                    self.assertNotEqual(config.repository().feature('ling-orm').get_string, held)

    def test_the_context_goes_back_to_what_it_was(self):
        hub = _Hub(self)
        config = _polling(self, hub)
        context = config.new_context().user_key('orm').attribute_values('plan', 'free').build_sync()
        with self.assertRaises(ValueError):
            context.user_key('kwong').attribute_values('plan', 'paid').build_sync()
        context.build_sync()
        self.assertEqual(hub.contexts, [_header('free')])

    def test_a_new_connection_may_be_for_another_user(self):
        hub = _Hub(self)
        config = _polling(self, hub)
        config.new_context().user_key('orm').build_sync()
        config.close()
        asyncio.run(config.init())
        config.new_context().user_key('kwong').build_sync()
        self.assertEqual(hub.contexts[-1], 'userkey=kwong')

    def test_a_client_evaluated_key_is_for_any_number(self):
        config = _polling(self, _Hub(self), CLIENT_KEY)
        for user in ('orm', 'kwong', 'fiona'):
            config.new_context().user_key(user).build_sync()

    def test_a_snapshot_with_the_context(self):
        hub = _Hub(self, lambda handler: (200, [_f(handler.path)]))
        config = FeatureHubConfig(features_url=hub.url + '/features', send_context=True)
        self.addCleanup(config.close)
        config.use_polling_edge_service(0)
        config.new_context().user_key('orm').build_sync()
        self._refused(config, hub, 'kwong')


class WaitingTest(TestCase):
    def test_initialisation_with_an_interval_of_0(self):  # initialisation-zero-interval
        for key in (SERVER_KEY, CLIENT_KEY):
            for passive in (False, True):
                with self.subTest(key=key, passive=passive):
                    hub = _Hub(self, lambda handler: (503, b''))
                    started = time.monotonic()
                    with self.assertRaises(Exception):
                        asyncio.run(_polling(self, hub, key, passive=passive).init(wait_for_ready=8))
                    self.assertLess(time.monotonic() - started, 3)
                    self.assertEqual(len(hub.contexts), 1)

    def test_waiting_asks_again_with_passive_polling(self):  # waiting-asks-again
        answers = [503, 200]
        hub = _Hub(self)
        features = hub.answer
        times = []

        def answer(handler):
            times.append(time.monotonic())
            return (answers.pop(0), features(handler)[1])
        hub.answer = answer
        config = _polling(self, hub, CLIENT_KEY, 0.5, passive=True)
        asyncio.run(config.init(wait_for_ready=5))
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        self.assertEqual(len(times), 2)
        self.assertGreater(times[1] - times[0], 0.45)

    def test_first_request_has_the_context(self):  # first-request-has-context
        for interval, passive in ((0, False), (0, True), (30, False), (30, True)):
            hub = _Hub(self)
            _plan(_polling(self, hub, SERVER_KEY, interval, passive), 'free')
            self.assertEqual(hub.contexts, [_header('free')])

    def test_reading_before_initialisation_asks_for_nothing(self):  # read-before-initialisation
        hub = _Hub(self)
        config = _polling(self, hub, SERVER_KEY, 30, passive=True)
        self.assertIsNone(config.repository().feature('ling-orm').get_string)
        time.sleep(0.1)
        self.assertEqual(hub.contexts, [])

    def test_a_236_that_cannot_be_read(self):  # stale-unreadable-body
        answers = [(236, b'omu&co'), (236, [{'id': 'e', 'features': [_f()]}])]
        hub = _Hub(self, lambda handler: answers.pop(0))
        config = _polling(self, hub, CLIENT_KEY, 0.2)
        asyncio.run(config.init())
        time.sleep(1)  # a poll, and time for others
        self.assertEqual(config.repository().feature('ling-orm').get_string, 'kwong')
        self.assertEqual(len(hub.contexts), 2)


# in a process forked from one that was polling. reports through the pipe whether it gets features
def _in_a_fork(config, hub_contexts, how, pipe):
    try:
        config.repository().feature('ling-orm')
        if how == 'build':
            config.new_context().user_key('orm').attribute_values('plan', 'paid').build_sync()
        else:
            asyncio.run(config.init())
            time.sleep(0.5)
        pipe.send(config.repository().feature('ling-orm').get_string)
    except BaseException as e:
        pipe.send(repr(e))
    os._exit(0)


class ForkTest(TestCase):  # a pre-forking server (gunicorn, uwsgi): the parent's polling thread isn't in the child
    def _forked(self, config, how):
        fork = multiprocessing.get_context('fork')
        ours, theirs = fork.Pipe()
        child = fork.Process(target=_in_a_fork, args=(config, None, how, theirs), daemon=True)
        child.start()
        try:
            self.assertTrue(ours.poll(8), 'the forked process is stuck')
            return ours.recv()
        finally:
            child.kill()
            child.join(5)

    def test_polling_after_a_fork(self):
        for how, key, expected in (('build', SERVER_KEY, _header('paid')), ('init', CLIENT_KEY, 'second')):
            with self.subTest(how):
                hub = _Hub(self)
                config = _polling(self, hub, key, 30)
                if how == 'build':
                    _plan(config, 'free')
                else:
                    asyncio.run(config.init(wait_for_ready=5))
                    hub.answer = lambda handler: (200, [{'id': 'e', 'features': [_f('second', version=2)]}])
                self.assertEqual(self._forked(config, how), expected)


class LogsTest(TestCase):  # urls-in-logs
    SECRETS = ('char-siu-pw', 'tofu-query', 'pastrykey', 'sirilak')

    def setUp(self):
        self.logs = io.StringIO()
        handler, root = logging.StreamHandler(self.logs), logging.getLogger()
        handler.setLevel(1)
        handler.setFormatter(logging.Formatter('%(name)s %(message)s'))
        level = root.level
        root.addHandler(handler)
        root.setLevel(1)
        names = ('featurehub_sdk', 'urllib3', 'sseclient')
        levels = {name: logging.getLogger(name).level for name in names}

        def restore():
            root.removeHandler(handler)
            root.setLevel(level)
            for name, was in levels.items():
                logging.getLogger(name).setLevel(was)
        self.addCleanup(restore)
        for name in names:
            logging.getLogger(name).setLevel(1)

    def _check(self, what, *errors):
        text = self.logs.getvalue() + ''.join(errors)
        for secret in self.SECRETS:
            lines = [line for line in text.splitlines() if secret in line]
            self.assertEqual(lines[:2], [], what)
        self.logs.truncate(0)
        self.logs.seek(0)

    def _use(self, host, how):
        errors = []
        try:
            if how == 'update':
                FeatureUpdater(host, 'default/a1b2c3/pastrykey').update('ling-orm', value='sirilak')
                return errors
            if how == 'snapshot':
                config = FeatureHubConfig(features_url=host, send_context=True)
            else:
                config = FeatureHubConfig(host, ['default/a1b2c3/pastrykey' if how == 'poll'
                                                 else 'default/a1b2c3/pastry*key-pastrykey'])
            try:
                if how == 'stream':
                    asyncio.run(config.init())
                    time.sleep(0.15)
                else:
                    config.use_polling_edge_service(0)
                    config.new_context().user_key('sirilak').build_sync()
            finally:
                config.close()
        except Exception as e:
            errors.append(f'{e!r} {e}')
        return errors

    def test_requests(self):
        for how in ('poll', 'snapshot', 'stream', 'update'):
            for status in (200, 403, 503, None, 'refused url'):
                hub = _Hub(self, lambda handler: (status, [{'id': 'e', 'features': [_f('sirilak')]}]),
                           'text/event-stream' if how == 'stream' else 'application/json')
                port = {None: 1, 'refused url': 'tofu-query'}.get(status, hub.port)
                errors = self._use(f'http://ling:char-siu-pw@127.0.0.1:{port}/fh?q=tofu-query', how)
                self._check((how, status), *errors)

    def test_bodies_that_repeat_the_url(self):
        url = 'http://ling:char-siu-pw@kwong/fh?q=tofu-query&apiKey=pastrykey&u=sirilak'
        bodies = [url.encode(), [url], {'features': [url]}, {'features': url}]
        for field in ('id', 'key', 'version', 'type', 'value', 'l', 'strategies'):
            bodies.append([{**_f(), field: url}])
        for missing in ('id', 'version', 'type', 'value', 'l'):
            bodies.append([{k: v for k, v in _f(key=url).items() if k != missing}])
        for how in ('poll', 'snapshot', 'stream'):
            for body in bodies:
                def answer(handler, body=body):
                    if how == 'stream':
                        text = body if isinstance(body, bytes) else json.dumps(body).encode()
                        return 200, b'event: features\ndata: ' + text + b'\n\nevent: feature\ndata: ' + \
                            (json.dumps(body[0]).encode() if isinstance(body, list) else text) + b'\n\n'
                    if how == 'poll' and isinstance(body, list):
                        return 200, [{'id': 'e', 'features': body}]
                    return 200, body
                hub = _Hub(self, answer, 'text/event-stream' if how == 'stream' else 'application/json')
                self._check((how, body), *self._use(hub.url + '/fh', how))

    def test_redis(self):
        errors = []
        for url in ('redis://ling:char-siu-pw@127.0.0.1:tofu-query/0', 'char-siu-pw://tofu-query'):
            with self.assertRaises(ValueError) as raised:
                RedisFeatureStore(url=url)
            errors.append(repr(raised.exception))
        store = RedisFeatureStore(url='redis://ling:char-siu-pw@127.0.0.1:1/0', backoff=0, retry_update_count=1)
        asyncio.run(store.attach(FeatureStoreTarget(FeatureHubRepository(), 'http://edge/', KEY)))
        store.close()
        self._check('redis', *errors)

    def test_an_applications_own_requests_are_still_logged(self):
        import urllib3
        urllib3.PoolManager().request('GET', _Hub(self).url + '/ling')
        self.assertIn('/ling', self.logs.getvalue())


class RedisTest(TestCase):
    def setUp(self):
        self.server = fakeredis.FakeServer()
        self.redis = _Redis(server=self.server)
        self.other = fakeredis.FakeRedis(server=self.server)  # another process
        self.repo = FeatureHubRepository()

    def _attach(self, **kwargs):
        store = RedisFeatureStore(self.redis, **{'backoff': 0, 'retry_update_count': 2, **kwargs})
        self.addCleanup(store.close)
        asyncio.run(store.attach(FeatureStoreTarget(self.repo, 'http://edge/', KEY)))
        return store

    def _notify(self, store, *args):
        self.repo.notify(*args)
        store.flush()

    def _others_write(self, *features):
        self.other.set(FEATURES, json.dumps(features))
        self.other.set(SHA, features_sha([f for f in features if f.get('id')]) if features != ({},) else 'tofu')

    def _stored(self):
        return sorted(f"{f['id']}:{f['version']}:{f['key']}" for f in json.loads(self.other.get(FEATURES) or '[]'))

    def _held(self):
        return sorted(f"{f['id']}:{f['version']}:{f['key']}" for f in self.repo.extract_feature_state())

    def test_nothing_valid(self):  # store-nothing-valid, store-set-with-nothing-valid
        for read_only in (False, True):
            with self.subTest(read_only=read_only):
                self.repo = FeatureHubRepository()
                self._others_write(_f(key='ling'))
                if read_only:
                    config = FeatureHubConfig.read_only(RedisFeatureStore(self.redis), KEY)
                    self.addCleanup(config.close)
                    asyncio.run(config.init(wait_for_ready=5))
                    self.repo = config.repository()
                    store = config._attachments[0].store if hasattr(config, '_attachments') else None
                else:
                    store = self._attach()
                self.assertEqual(self._held(), ['1:1:ling'])
                self._others_write({})
                if store is not None:
                    store.refresh()
                self.assertEqual(self._held(), ['1:1:ling'])
                self.other.set(FEATURES, json.dumps([_f(key='ling', version=2)]))  # repaired, with the same sha
                if store is not None:
                    store.refresh()
                    self.assertEqual(self._held(), ['1:2:ling'])

    def test_a_refresh_keeps_renames(self):  # redis-refresh-keeps-renames
        self._others_write(_f(key='orm'), _f(fid='2', key='uni'))
        store = self._attach()
        self.redis.down = True
        self._notify(store, 'features', [_f(key='ling'), _f(fid='2', key='uni')])
        self.redis.down = False
        self._others_write(_f(key='orm'), _f(fid='2', key='uni', version=2))
        store.refresh()
        store.refresh()
        self.assertEqual(self._held(), ['1:1:ling', '2:2:uni'])

    def test_emptied_after_a_merge(self):  # redis-emptied-after-merge
        store = self._attach()
        self._notify(store, 'features', [_f(key='ling'), _f(fid='2', key='orm')])
        self._others_write(_f(fid='2', key='orm'), _f(fid='3', key='uni'))
        self._notify(store, 'feature', _f(fid='2', key='orm', version=2))
        self.other.flushall()
        self._notify(store, 'feature', _f(fid='2', key='orm', version=3))
        self.assertEqual(self._stored(), ['2:3:orm', '3:1:uni'])
        store.refresh()
        self.assertEqual(self._held(), ['2:3:orm', '3:1:uni'])

    def test_a_full_set_removes_what_could_not_be_written(self):  # redis-removes-unwritten
        for version, kept in ((1, []), (2, ['2:2:orm'])):
            with self.subTest(version=version):
                self.other.flushall()
                self.repo = FeatureHubRepository()
                store = self._attach()
                self._notify(store, 'features', [_f(key='ling')])
                self.redis.down = True
                self._notify(store, 'feature', _f(fid='2', key='orm'))
                self.redis.down = False
                self._others_write(_f(key='ling'), _f(fid='2', key='orm', version=version), _f(fid='3', key='uni'))
                self._notify(store, 'features', [_f(key='ling')])
                self.assertEqual(self._stored(), ['1:1:ling', *kept, '3:1:uni'])
                store.refresh()
                self.assertEqual([f for f in self._held() if f.startswith('2')], kept)
                store.close()

    def test_an_older_full_set_keeps_the_newer_version(self):  # redis-older-set-keeps-newer
        for emptied in (False, True):
            for key, expected in (('ling', '1:5:ling'), ('orm', '1:1:orm')):
                with self.subTest(emptied=emptied, key=key):
                    self.other.flushall()
                    self.repo = FeatureHubRepository()
                    store = self._attach()
                    self._notify(store, 'features', [_f(key='ling')])
                    self.redis.down = True
                    self._notify(store, 'feature', _f(key='ling', version=5))
                    self.redis.down = False
                    if emptied:
                        self.other.flushall()
                    self._notify(store, 'features', [_f(key=key)])
                    self.assertEqual(self._held(), [expected])
                    if key == 'ling' or emptied:  # a stored copy with the same version isn't replaced (write.merge)
                        self.assertEqual(self._stored(), [expected])
                    store.close()

    def test_a_late_first_read(self):  # store-late-first-read
        later = {'refresh': None, 'feature': ('feature', _f(key='ling', version=2)),
                 'features': ('features', [_f(key='ling', version=2)]),
                 'delete': ('delete_feature', {'id': '9', 'key': 'chago'})}
        for stored in (False, True):
            for name, update in later.items():
                with self.subTest(stored=stored, first=name):
                    self.other.flushall()
                    self.repo = FeatureHubRepository()
                    if stored:
                        self._others_write(_f(key='ling'), _f(fid='2', key='orm'))
                    self.redis.down = True
                    store = self._attach()
                    self._notify(store, 'features', [_f(key='ling')])
                    self.redis.down = False
                    if update is None:
                        store.refresh()
                    else:
                        self._notify(store, *update)
                    expected = ['1:2:ling' if name.startswith('feature') else '1:1:ling']
                    self.assertEqual(self._stored(), expected)
                    store.refresh()
                    self.assertEqual(self._held(), expected)
                    store.close()

    def test_a_refused_store_stays_open(self):  # store-refused-stays-open
        store = RedisFeatureStore(self.redis)
        hub = _Hub(self)
        first, second = _polling(self, hub, CLIENT_KEY), _polling(self, hub, CLIENT_KEY)
        first.add_store(store)
        asyncio.run(first.init(wait_for_ready=5))
        second.add_store(store)
        with self.assertLogs('featurehub_sdk', level='ERROR') as logs:
            asyncio.run(second.init(wait_for_ready=5))
        self.assertIn("another config's", logs.output[0])
        second.close()
        first.repository().notify('feature', _f(version=7))
        store.flush()
        self.assertEqual(self._stored(), ['1:7:ling-orm'])


class YamlTest(TestCase):  # yaml-after-featurehub
    def setUp(self):
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as file:
            file.write('flagValues:\n  ling-orm: from the file\n  tofu: only in the file\n')
        self.addCleanup(os.unlink, file.name)
        self.file = file.name

    def _attach(self, repo):
        asyncio.run(LocalYamlFeatureStore(self.file).attach(FeatureStoreTarget(repo, 'http://edge/', KEY)))

    def test_ignored_after_featurehubs_features(self):
        for changing in (False, True):
            with self.subTest(changing=changing):
                on, raw = _Listening('ling-orm', 'tofu'), []
                on.repo.register_raw_update_listener(raw.append)
                on.notify('features', [_f()])
                if changing:
                    on.repo.not_ready()
                on.notify('ack', None)
                raw.clear()
                with self.assertLogs('featurehub_sdk', level='WARNING'):
                    self._attach(on.repo)
                self.assertEqual((on.values, on.told, raw), ({'ling-orm': 'kwong', 'tofu': None}, [], []))
                self.assertEqual(on.repo.readiness, Readiness.Stale if changing else Readiness.Ready)

    def test_used_after_a_rejected_key(self):
        on = _Listening('ling-orm', 'tofu')
        on.notify('failed', None)
        self._attach(on.repo)
        self.assertEqual(on.values, {'ling-orm': 'from the file', 'tofu': 'only in the file'})


class RequestTest(TestCase):
    def test_an_applications_if_none_match_is_never_sent(self):  # snapshot-client-if-none-match
        for name in ('If-None-Match', 'if-none-match'):
            sent = []

            def answer(handler):
                sent.append(handler.headers.get_all('If-None-Match'))
                return 200, [_f()]
            hub = _Hub(self, answer)
            config = FeatureHubConfig(features_url=hub.url + '/features', headers={name: '"juad"'})
            config.use_polling_edge_service(0)
            asyncio.run(config.init(wait_for_ready=5))
            config.close()
            self.assertEqual(sent, [None])


class RegexTest(TestCase):  # rollout-strategies.yaml 2.1.3 and 2.1.4
    def test_escapes(self):
        for pattern, value, matches in (
                (r'^\x$', 'x', True), (r'^\x4$', 'x4', True), (r'^\u$', 'u', True), (r'^\u12$', 'u12', True),
                (r'^\u{2}$', 'uu', True), (r'^\u{2}$', '\x02', False), (r'^[\u{2}]$', '{', True),
                (r'^\\u{2}$', '\\uu', True), (r'^\u0041$', 'A', True), (r'^\x41$', 'A', True),
                (r'^(?<a>x)\k<a>$', 'xx', True)):
            with self.subTest(pattern):
                attribute = RolloutStrategyAttribute({'conditional': 'REGEX', 'fieldName': 'ling', 'type': 'STRING',
                                                      'values': [pattern]})
                self.assertEqual(MatcherRegistry().find_matcher(attribute).match(value, attribute), matches)
