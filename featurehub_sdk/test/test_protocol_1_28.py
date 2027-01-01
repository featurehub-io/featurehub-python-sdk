# featurehub-protocol.yaml 1.28.0 to 1.28.6: each test names the conformance check or rule it is for
import asyncio
import contextlib
import io
import json
import threading
import time
from unittest import TestCase
from unittest.mock import patch

import redis

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_store import FeatureStoreRefusedError, FeatureStoreTarget
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig, FeatureHubNotReadyError
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm

SECRETS = ('pastrykey', 'tofu-pw', 'tofu-query', 'juad-header')
SERVER = 'default/ling/pastrykey'
CLIENT = 'default/ling/pastry*key-pastrykey'
URL = 'http://ling:tofu-pw@127.0.0.1:1/x?q=tofu-query'
BAD_URL = 'http://[ling:tofu-pw?q=tofu-query'
REDIS = 'redis://ling:tofu-pw@127.0.0.1:1/0'
HEADERS = {'X-Gateway': 'juad-header'}


# every error in the chain, those hidden by "from None" too
def _chain(err):
    found = []
    waiting = [err]
    while waiting:
        err = waiting.pop()
        if err is not None and not any(e is err for e in found):
            found.append(err)
            waiting += [err.__cause__, err.__context__, *getattr(err, 'exceptions', ())]
    return found


# what an error reporter that records local variables would send, less this file's own frames
def _recorded(err):
    text = []
    for error in _chain(err):
        text += [f'{type(error).__name__}: {error!r} {error}']
        tb = error.__traceback__
        while tb is not None:
            code = tb.tb_frame.f_code
            if code.co_filename != __file__:
                text += [f'{code.co_qualname} {name}={value!r}' for name, value in tb.tb_frame.f_locals.items()]
            tb = tb.tb_next
    return text


# assertRaises() removes the frames' local variables
def _raised(call):
    try:
        call()
    except Exception as err:
        return err
    return None


class StackTracesTest(TestCase):  # stack-traces
    def _check(self, error, call):
        with patch.dict('os.environ', clear=False) as env:
            for name in [n for n in env if n.startswith('FEATUREHUB_')]:
                del env[name]
            raised = _raised(call)
        self.assertIsInstance(raised, error)
        recorded = _recorded(raised)
        self.assertEqual([line for line in recorded if any(secret in line for secret in SECRETS)], [])
        return raised

    def test_creating_a_config(self):
        for name, error, call in (
                ('no key', TypeError, lambda: FeatureHubConfig(URL, [], headers=HEADERS)),
                ('no url', TypeError, lambda: FeatureHubConfig('', [SERVER])),
                ('mixed keys', TypeError, lambda: FeatureHubConfig(URL, [SERVER, CLIENT])),
                ('not text', TypeError, lambda: FeatureHubConfig(URL, [SERVER, 1])),
                ('bad url', ValueError, lambda: FeatureHubConfig(BAD_URL, [SERVER])),
                ('both', TypeError, lambda: FeatureHubConfig(URL, [SERVER], features_url=URL)),
                ('read only', ValueError, lambda: FeatureHubConfig.read_only(RedisFeatureStore(url=REDIS), SERVER)),
                ('read only, no environment', ValueError,
                 lambda: FeatureHubConfig.read_only(RedisFeatureStore(url=REDIS), 'pastrykey*'))):
            with self.subTest(name):
                self.assertTrue(str(self._check(error, call)))  # it still says what is wrong

    def test_choosing_a_connection(self):
        repository = FeatureHubRepository()
        for name, call in (
                ('no default', lambda: FeatureHubConfig(URL, [SERVER], headers=HEADERS).new_context()),
                ('init', lambda: asyncio.run(FeatureHubConfig(URL, [SERVER]).init())),
                ('snapshots', lambda: FeatureHubConfig(features_url=URL).new_context()),
                ('several keys', lambda: FeatureHubConfig(URL, [CLIENT, CLIENT + '2']).new_context()),
                ('streaming', lambda: StreamingEdgeClient(URL, [SERVER], repository, HEADERS)),
                ('polling', lambda: PollingEdgeService(URL, [SERVER], repository, 1, HEADERS))):
            with self.subTest(name):
                self._check(ValueError, call)

    def test_not_ready(self):
        for key in (SERVER, CLIENT):
            with self.subTest(key):
                config = FeatureHubConfig(URL, [key], headers=HEADERS)
                self.addCleanup(config.close)
                config.use_polling_edge_service(0)
                self._check(FeatureHubNotReadyError, lambda: asyncio.run(config.init(wait_for_ready=0.1)))
        hub = before._Hub(self, lambda handler: (403, b''))
        config = FeatureHubConfig(hub.url.replace('//', '//ling:tofu-pw@'), [SERVER])
        config.use_polling_edge_service(0)
        self._check(FeatureHubNotReadyError, lambda: asyncio.run(config.init(wait_for_ready=1)))

    def test_updating(self):
        self._check(ValueError, lambda: FeatureUpdater('', CLIENT))
        self._check(ValueError, lambda: FeatureUpdater(URL, ''))
        self._check(ValueError, lambda: FeatureUpdater(URL, CLIENT, HEADERS).update('ling'))

    def test_a_redis_store(self):
        self._check(ValueError, lambda: RedisFeatureStore(url='nothing://ling:tofu-pw@h'))
        self._check(ValueError, lambda: RedisFeatureStore(url=REDIS, refresh_interval=0))
        self._check(ValueError, lambda: RedisFeatureStore(redis.Redis.from_url(REDIS), refresh_interval=0))
        target = FeatureStoreTarget(FeatureHubRepository(), host=URL, api_key=SERVER)
        self._check(FeatureStoreRefusedError, lambda: asyncio.run(RedisFeatureStore(url=REDIS).attach(target)))
        self.assertNotIn('tofu', repr(FeatureStoreTarget(None, features_url=URL)))

    def test_the_applications_own_errors_are_as_they_were(self):
        def provider(*_):
            raise KeyError('chago')
        config = FeatureHubConfig(URL, [SERVER], edge_provider=provider)
        raised = _raised(config.new_context)
        self.assertIsInstance(raised, KeyError)
        frames, tb = [], raised.__traceback__
        while tb is not None:
            frames.append(tb.tb_frame.f_code.co_name)
            tb = tb.tb_next
        self.assertEqual(frames[-1], 'provider')


class NotAUrlTest(TestCase):  # stack-traces and urls-in-logs, with a host that is not a valid URL
    SECRETS = (*SECRETS, 'char-siu')
    HOSTS = ('ling:tofu-pw?q=tofu-query', '//ling:tofu-pw@/?q=tofu-query',
             'http://ling:tofu-pw@h:char-siu/?q=tofu-query',
             'http://[ling:tofu-pw?q=tofu-query', 'http://ling:tofu-pw@[::char-siu]/?q=tofu-query',
             'http://ling:tofu-pw@h:99999/?q=tofu-query', 'http://ling:tofu-pw@/?q=tofu-query',
             'kwong://ling:tofu-pw@h/',
             'http://ling:tofu-pw@char-siu char-siu/',
             'http://ling:tofu-pw@' + 'kwong' * 60 + '/', 'kwong', ' ',
             SERVER,
             'http://ling:tofu-pw@h\r\nX: char-siu/', 'http://ling:tofu-pw@หลิงหลิง..char-siu/',
             # with no http:// or https://
             'fiona.invalid', 'fiona.invalid/?q=tofu-query', 'ling:tofu-pw@fiona.invalid',
             'ling:tofu-pw@fiona.invalid:8080/chago?q=tofu-query', '//ling:tofu-pw@fiona.invalid/chago',
             # a password and no host name, so that the password is read as the port
             'http://ling:tofu-pw/chago', 'https://ling:tofu-pw/chago?q=tofu-query', 'http://ling:tofu-pw',
             'http://:tofu-pw/chago', 'ling:tofu-pw/chago', 'ling:tofu-pw',
             # mistyped, so that the password is in the path
             'http://ling:1/tofu-pw@fiona.invalid', 'http:/ling:tofu-pw@fiona.invalid',
             'http:ling:tofu-pw@fiona.invalid', 'https:/ling:tofu-pw@fiona.invalid/chago?q=tofu-query',
             'http://ling:1/tofu-pw?char-siu@fiona.invalid', 'http://ling:1/tofu-pw#char-siu@fiona.invalid',
             'http://ling:1/tofu-pw%40fiona.invalid', 'http://ling:1?tofu-pw@fiona.invalid',
             # an escape in the host name
             'http://tofu-pw%40fiona.invalid/', 'http://tofu-pw%2Fx/', 'http://tofu-pw%C3%A9/',
             'tofu-pw%40fiona.invalid/', 'tofu-pw%2Fx/', 'tofu-pw%C3%A9/',
             # neither http nor https, so nothing of it is logged
             'ling://tofu-pw/chago', 'ling://tofu-pw@char-siu:8080/chago', '//tofu-pw/chago')

    def setUp(self):
        before.LogsTest.setUp(self)
        self.output = io.StringIO()
        for redirect in (contextlib.redirect_stdout(self.output),
                         contextlib.redirect_stderr(self.output)):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def _use(self, host, how):
        if how == 'update':
            return FeatureUpdater(host, CLIENT, HEADERS, timeout=0.3).update('ling', value='kwong')
        if how == 'update url':
            return FeatureUpdater(host, CLIENT).url('ling')
        if how == 'snapshot':
            config = FeatureHubConfig(features_url=host, send_context=True, headers=HEADERS)
        else:
            config = FeatureHubConfig(host, [CLIENT if how == 'stream' else SERVER], headers=HEADERS)
        self.addCleanup(config.close)
        if how != 'stream':
            config.use_polling_edge_service(0)
        try:
            asyncio.run(config.init(wait_for_ready=0.1))
        finally:
            config.close()

    def test_nothing_secret_is_written(self):
        with patch('featurehub_sdk.polling_request.PollingRequest.TIMEOUT', 0.3), \
                patch('featurehub_sdk.snapshot_request.SnapshotRequest.TIMEOUT', 0.3):
            for how in ('poll', 'snapshot', 'stream', 'update', 'update url'):
                for host in self.HOSTS:
                    with self.subTest(how, host=host):
                        err = _raised(lambda: self._use(host, how))
                        logged, written = self.logs.getvalue(), self.output.getvalue()
                        for text in (self.logs, self.output):
                            text.truncate(0)
                            text.seek(0)
                        lines = [*logged.splitlines(), *written.splitlines(), *(_recorded(err) if err else [])]
                        found = [line[:200] for line in lines if any(s in line.lower() for s in self.SECRETS)]
                        self.assertEqual(found, [])


# Python's own init() is what a provider's initialisation would be: there is no OpenFeature provider yet
class AlreadyRunningTest(TestCase):  # already-running
    MODES = (('stream', CLIENT_KEY), ('active', CLIENT_KEY), ('passive', CLIENT_KEY),
             ('active', SERVER_KEY), ('passive', SERVER_KEY))

    def _config(self, mode, key, first=None, stale=False):
        def answer(handler):
            if first is not None and len(self.hub.contexts) == 1:
                first.wait(5)
            features = [_f(handler.headers.get('x-featurehub') or 'kwong')]
            if mode == 'stream':
                return 200, b'event: features\ndata: ' + json.dumps(features).encode() + b'\n\n' + (
                    b'event: config\ndata: {"edge.stale": true}\n\n' if stale else b'')
            return 236 if stale else 200, [{'id': 'e', 'features': features}]
        self.hub = before._Hub(self, answer, 'text/event-stream')  # polling doesn't look at it
        config = FeatureHubConfig(self.hub.url, [key])
        self.addCleanup(config.close)
        if mode == 'stream':
            with patch.dict('os.environ', {'FEATUREHUB_SSE_INITIAL_RETRY_DELAY': '30s'}):
                config.get_or_create_edge_service()
        else:
            config.use_polling_edge_service(30, passive=mode == 'passive')
        return config

    # the features are older than the polling interval
    def _interval_passes(self, config, mode):
        if mode == 'passive':
            config.get_or_create_edge_service()._last_fetch -= 100

    def _init_again(self, config, mode, requests):
        edge = config.get_or_create_edge_service()
        for wait in (None, 1):
            self._interval_passes(config, mode)
            asyncio.run(config.init(wait_for_ready=wait))
            time.sleep(0.1)
            self.assertEqual(len(self.hub.contexts), requests)
        self.assertIs(config.get_or_create_edge_service(), edge)

    def _started(self, mode, key, **how):
        config = self._config(mode, key, **how)
        context = _orm(config)
        if key == SERVER_KEY:
            context.build_sync()
        asyncio.run(config.init(wait_for_ready=5))
        self.assertEqual(len(self.hub.contexts), 1)
        return config, context

    def test_running(self):
        for mode, key in self.MODES:
            with self.subTest(mode, client='*' in key):
                config, _ = self._started(mode, key)
                self._init_again(config, mode, 1)
                self.assertEqual(config.repository().readiness, Readiness.Ready)

    def test_features_after_the_first_had_timed_out(self):
        for mode, key in self.MODES:
            with self.subTest(mode, client='*' in key):
                released = threading.Event()
                self.addCleanup(released.set)
                config = self._config(mode, key, first=released)
                with self.assertRaises(FeatureHubNotReadyError):
                    asyncio.run(config.init(wait_for_ready=0.2))
                released.set()
                self.assertEqual(config.repository().wait_for_ready(5), Readiness.Ready)
                edge = config.get_or_create_edge_service()
                if mode != 'stream':  # the features are held a moment before the request has ended
                    with edge._cond:
                        self.assertTrue(edge._cond.wait_for(lambda: edge._last_fetch is not None, 5))
                self._init_again(config, mode, 1)

    def test_updates_have_stopped_for_good(self):
        for mode, key in self.MODES:
            with self.subTest(mode, client='*' in key):
                config, _ = self._started(mode, key, stale=True)
                deadline = time.monotonic() + 5
                while not config.environment_stale and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(config.environment_stale)
                self._init_again(config, mode, 1)

    # init() is a documented way to connect again: one request, with the user's current context. passive polling needs
    # none until a flag is read after the interval
    def test_the_connection_alone_was_closed(self):
        for mode, key in self.MODES:
            with self.subTest(mode, client='*' in key):
                config, context = self._started(mode, key)
                expected = [None]
                if key == SERVER_KEY:
                    context.attribute_values('plan', 'paid').build_sync()
                    expected = [_header('free'), _header('paid')]
                if mode != 'passive':
                    expected.append(expected[-1])
                edge = config.get_or_create_edge_service()
                edge.close()
                if mode == 'stream':
                    edge._streaming_thread.join(5)
                asyncio.run(config.init(wait_for_ready=5))
                deadline = time.monotonic() + 5
                while len(self.hub.contexts) < len(expected) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self._init_again(config, mode, len(expected))
                self.assertEqual(self.hub.contexts, expected)
                if mode == 'passive':
                    self._interval_passes(config, mode)
                    for _ in range(3):
                        context.feature('ling-orm')
                    time.sleep(0.1)
                    self.assertEqual(self.hub.contexts, expected + expected[-1:])

    # with an interval of 0 nothing else asks again, so init() does, as the README says: once, with the current context
    def test_an_interval_of_zero(self):
        for passive in (True, False):
            for key in (CLIENT_KEY, SERVER_KEY):
                with self.subTest(passive=passive, client='*' in key):
                    hub = before._Hub(self)
                    config, expected = before._polling(self, hub, key, passive=passive), [None]
                    if key == SERVER_KEY:
                        _orm(config).build_sync()
                        _orm(config, 'paid').build_sync()
                        expected = [_header('free'), _header('paid')]
                    asyncio.run(config.init(wait_for_ready=5))
                    self.assertEqual(hub.contexts, expected)
                    edge = config.get_or_create_edge_service()
                    asyncio.run(config.init(wait_for_ready=5))
                    time.sleep(0.1)
                    self.assertEqual(hub.contexts, expected + expected[-1:])
                    self.assertIs(config.get_or_create_edge_service(), edge)

    # the same user's plan changes, with the interval passed and flags being read while it does
    def test_a_changed_plan_makes_one_request(self):
        for mode in ('active', 'passive'):
            with self.subTest(mode):
                config, context = self._started(mode, SERVER_KEY)
                self._interval_passes(config, mode)
                answer, asked, release = self.hub.answer, threading.Event(), threading.Event()
                self.addCleanup(release.set)

                def slowly(handler):
                    asked.set()
                    release.wait(5)
                    return answer(handler)
                self.hub.answer = slowly
                context.attribute_values('plan', 'paid')
                changing = threading.Thread(target=context.build_sync, daemon=True)
                changing.start()
                self.assertTrue(asked.wait(5))
                for _ in range(3):
                    context.feature('ling-orm')
                release.set()
                changing.join(5)
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                time.sleep(0.1)
                self.assertEqual(self.hub.contexts, [_header('free'), _header('paid')])


# replaced-connection: one listener has made a new connection before the next is told of what the old one brought, which
# is then only told what is still true
class ToldLateTest(TestCase):
    def setUp(self):
        shorter = patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01)
        shorter.start()
        self.addCleanup(shorter.stop)

    def _restarted(self, status, register, restart_when):
        answers = [200, status]
        hub = before._Hub(self, lambda handler: (answers.pop(0) if answers else 200, [{'id': 'e', 'features': [_f()]}]))
        config, restarted, told = before._polling(self, hub, CLIENT_KEY, interval=0.05), [], []
        repository = config.repository()

        def restart(*args):
            if restart_when(*args) and not restarted:
                restarted.append(True)
                config.close()
                asyncio.run(config.init(wait_for_ready=5))
                self.restarted.set()
        self.restarted = threading.Event()
        getattr(repository, register)(restart)
        repository.register_readiness_listener(lambda readiness: told.append((readiness, repository.readiness)))
        repository.register_connection_failed_listener(lambda: told.append(('failed', repository.connection_failed)))
        repository.register_environment_stale_listener(lambda: told.append(('stale', repository.environment_stale)))
        asyncio.run(config.init(wait_for_ready=5))
        self.assertTrue(self.restarted.wait(2))
        time.sleep(0.1)
        self.assertEqual((repository.readiness, repository.connection_failed, repository.environment_stale),
                         (Readiness.Ready, False, False))
        return told

    def test_after_a_restart(self):
        for status, event in ((403, 'connection_failed'), (236, 'environment_stale')):
            for register, when in (('register_readiness_listener', lambda readiness: readiness == Readiness.Stale),
                                   (f'register_{event}_listener', lambda: True)):
                with self.subTest(status, register=register):
                    told = self._restarted(status, register, when)
                    self.assertEqual([t for t in told if t[1] is not True and t[0] != t[1]], [])
                    self.assertEqual(told[-1], (Readiness.Ready, Readiness.Ready))

    def test_after_the_new_plans_features_have_come(self):
        for change in ('not_ready', 'receiver_for_context'):
            with self.subTest(change):
                repository, told = FeatureHubRepository(), []
                repository.notify('features', [_f('free')])
                repository.register_readiness_listener(
                    lambda readiness: readiness == Readiness.Stale and repository.notify('features', [_f('paid')]))
                repository.register_readiness_listener(told.append)
                getattr(repository, change)(*([_header('paid')] if change == 'receiver_for_context' else []))
                self.assertEqual(told, [Readiness.Ready, Readiness.Ready])

    def test_after_a_new_connection_is_ready(self):
        repository, told = FeatureHubRepository(), []
        repository.notify('failed', None)
        repository.register_readiness_listener(
            lambda readiness: repository.notify('features', [_f()]) if readiness == Readiness.NotReady else None)
        repository.register_readiness_listener(told.append)
        repository.new_connection()[0]()()
        self.assertEqual(told, [Readiness.Failed, Readiness.Ready])
