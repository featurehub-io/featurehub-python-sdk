# featurehub-protocol.yaml 1.7.0, feature-store.yaml 1.5.1 and rollout-strategies.yaml 2.1.1: each test names the
# conformance check or rule it is for
import asyncio
import http.server
import json
import threading
import time
from unittest import TestCase
from unittest.mock import MagicMock, patch

from featurehub_sdk.client_context import Readiness, RolloutStrategyAttribute
from featurehub_sdk.edge_service import EdgeService
from featurehub_sdk.feature_store import FeatureStore
from featurehub_sdk.featurehub_config import FeatureHubConfig, FeatureHubNotReadyError
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.strategy_matchers import MatcherRegistry
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient, _StreamingThread

CLIENT_KEY = 'default/a1b2c3/ling*orm'
SERVER_KEY = 'default/a1b2c3/lingorm'


def _f(value='kwong', fid='1', version=1, key='ling-orm'):
    return {'id': fid, 'key': key, 'type': 'STRING', 'value': value, 'version': version, 'l': False}


class _Store(FeatureStore):
    def __init__(self):
        self.closed = 0

    async def attach(self, target):
        pass

    def close(self):
        self.closed += 1


# an edge service whose first poll does what it is told to
class _Edge(EdgeService):
    def __init__(self, on_poll=lambda: None):
        self.on_poll = on_poll
        self.closed = 0

    async def poll(self):
        self.on_poll()

    def client_evaluated(self):
        return True

    def close(self):
        self.closed += 1


class InitialisationTest(TestCase):  # ready-after-timeout, providers.initialisation.after_a_timeout
    def _config(self, on_poll=lambda: None):
        self.repo, self.edge, self.store = FeatureHubRepository(), _Edge(on_poll), _Store()
        config = FeatureHubConfig('http://edge/', [CLIENT_KEY], self.repo, edge_provider=lambda r, k, u: self.edge)
        self.addCleanup(config.close)
        return config.add_store(self.store)

    def test_a_timeout_keeps_the_connection_and_the_stores(self):
        config = self._config()
        with self.assertRaises(FeatureHubNotReadyError) as raised:
            asyncio.run(config.init(wait_for_ready=0.05))
        self.assertEqual(raised.exception.readiness, Readiness.NotReady)
        self.assertEqual((self.edge.closed, self.store.closed), (0, 0))
        self.assertIs(config.get_or_create_edge_service(), self.edge)

        self.repo.notify('features', [_f()])
        self.assertEqual(self.repo.readiness, Readiness.Ready)
        self.assertEqual(config.new_context().feature('ling-orm').get_string, 'kwong')

        config.close()
        self.assertEqual((self.edge.closed, self.store.closed), (1, 1))

    def test_a_rejection_closes_them(self):
        config = self._config(lambda: self.repo.notify('failed', None))
        with self.assertRaises(FeatureHubNotReadyError) as raised:
            asyncio.run(config.init(wait_for_ready=5))
        self.assertEqual(raised.exception.readiness, Readiness.Failed)
        self.assertEqual((self.edge.closed, self.store.closed), (1, 1))

    def test_a_start_that_fails_closes_them(self):
        def fail():
            raise RuntimeError('keep silent')
        config = self._config(fail)
        with self.assertRaisesRegex(RuntimeError, 'keep silent'):
            asyncio.run(config.init(wait_for_ready=5))
        self.assertEqual((self.edge.closed, self.store.closed), (1, 1))

    # a 503 at first, and then features. MIN_POLLING_INTERVAL is lowered so the test doesn't take 5 seconds
    def _outage(self, passive):
        with patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01):
            config = FeatureHubConfig('http://edge/', [CLIENT_KEY])
            self.addCleanup(config.close)
            config.use_polling_edge_service(0.3, passive=passive)
            service = config.get_or_create_edge_service()
        ok = MagicMock(status=200, headers={}, data=b'[{"id": "e", "features": [{"id": "1", "key": "ling-orm", '
                                                    b'"type": "STRING", "value": "kwong", "version": 1}]}]')
        replies = [MagicMock(status=503, headers={}, data=b'')]
        service._request._http = MagicMock()
        service._request._http.request.side_effect = lambda **kw: replies.pop(0) if replies else ok
        with self.assertRaises(FeatureHubNotReadyError):
            asyncio.run(config.init(wait_for_ready=0.05))
        return config, service._request._http.request

    def test_active_polling_recovers_from_an_outage_at_the_start(self):
        config, _ = self._outage(passive=False)
        self.assertEqual(config.repository().wait_for_ready(5), Readiness.Ready)
        self.assertEqual(config.new_context().feature('ling-orm').get_string, 'kwong')

    def test_passive_polling_recovers_when_a_feature_is_read(self):
        config, request = self._outage(passive=True)
        context = config.new_context()
        time.sleep(0.4)
        self.assertEqual(request.call_count, 1)  # nothing is scheduled
        for _ in range(5):  # at most once an interval
            context.feature('ling-orm')
        self.assertEqual(config.repository().wait_for_ready(5), Readiness.Ready)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(context.feature('ling-orm').get_string, 'kwong')


class LateDeleteTest(TestCase):  # late-delete, repository.notifications.deleteFeature.which
    def _after(self, deleted, held=None, event='delete_feature'):
        repo = FeatureHubRepository()
        repo.notify('features', [held or _f(fid='2'), _f('pastry', '9', key='fwend')])
        self.changed = []
        repo.register_features_changed_listener(self.changed.append)
        repo.notify(event, deleted)
        self.assertTrue(repo.feature('fwend').exists)
        return repo.feature('ling-orm').exists

    def test_a_delete_of_another_id_leaves_it(self):
        for event in ('delete_feature', 'deleteFeature'):
            self.assertTrue(self._after({'id': '1', 'key': 'ling-orm', 'version': 9}, event=event))
            self.assertEqual(self.changed, [])

    def test_a_delete_of_its_id_removes_it(self):
        for deleted in ({'id': '2', 'key': 'ling-orm'}, {'id': '2'}, {'id': '2', 'key': 'chago'}):
            with self.subTest(deleted):
                self.assertFalse(self._after(deleted))
                self.assertEqual(self.changed, [['ling-orm']])

    def test_the_keys_are_compared_if_either_has_no_id(self):
        without_id = {k: v for k, v in _f().items() if k != 'id'}
        self.assertFalse(self._after({'key': 'ling-orm'}))
        self.assertFalse(self._after({'id': '1', 'key': 'ling-orm'}, held=without_id))
        self.assertTrue(self._after({'key': 'chago'}))
        self.assertTrue(self._after({}, held=without_id))


class FailedRefreshTest(TestCase):  # failed-refresh, polling_transport.failed_refresh
    def test_a_refresh_that_fails_does_not_fail_the_read(self):
        class Bad(_Edge):
            def refresh_if_stale(self):
                raise RuntimeError('always wonder')

        for key in (CLIENT_KEY, SERVER_KEY):
            with self.subTest(key):
                config = FeatureHubConfig('http://edge/', [key], edge_provider=lambda r, k, u: Bad())
                config.repository().notify('features', [_f()])
                with self.assertLogs('featurehub_sdk', 'WARNING'):
                    self.assertEqual(config.new_context().feature('ling-orm').get_string, 'kwong')

    # a refresh that could not start its thread is over: the next read tries again
    def test_a_thread_that_cannot_start_does_not_stop_later_refreshes(self):
        service = PollingEdgeService('http://edge/', [CLIENT_KEY], MagicMock(), 5, passive=True)
        self.addCleanup(service.close)
        service._started = True
        fetched = threading.Event()
        service._get_updates = lambda: fetched.set() or True
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(RuntimeError):
                service.refresh_if_stale()
        service.refresh_if_stale()
        self.assertTrue(fetched.wait(5))


class InvalidValuesTest(TestCase):  # each with the values in both orders
    def _check(self, field_type, conditional, values, supplied, result):
        for ordered in (values, values[::-1]):
            with self.subTest(conditional=conditional, values=ordered, supplied=supplied):
                attr = RolloutStrategyAttribute({'type': field_type, 'conditional': conditional, 'fieldName': 'f',
                                                 'values': ordered})
                self.assertEqual(MatcherRegistry().find_matcher(attr).match(supplied, attr), result)

    def test_mixed_ip_vectors(self):  # rollout-strategies.yaml matchers.mixed_ip_vectors
        ipv6, bad = ['2001:db8::/32', '10.0.0.0/8'], ['10.0.0.0/33', '10.0.0.0/8']
        for conditional, values, supplied, result in (
                ('EQUALS', ipv6, '10.1.1.1', True), ('INCLUDES', bad, '10.1.1.1', True),
                ('EQUALS', ipv6, '8.8.8.8', False), ('NOT_EQUALS', ipv6, '8.8.8.8', False),
                ('EXCLUDES', bad, '8.8.8.8', False), ('EXCLUDES', bad, '10.1.1.1', False)):
            self._check('IP_ADDRESS', conditional, values, supplied, result)

    def test_an_invalid_pattern_does_not_stop_the_others(self):  # matchers.regex: an invalid pattern never matches
        self._check('STRING', 'REGEX', ['(', 'pastr.'], 'kwong pastry', True)
        self._check('STRING', 'REGEX', ['(', 'pastr.'], 'tofu', False)
        for values, supplied, result in ((['a++', '^orm$'], 'orm', True), (['(', '^orm$'], 'orm', True),
                                         (['[z-a]', '^orm$'], 'ling', False)):  # matchers.mixed_regex_vectors
            self._check('STRING', 'REGEX', values, supplied, result)


class LockOnlyChangeTest(TestCase):  # lock-only-change, repository.update_rule
    def test_another_lock_at_the_same_version_is_applied(self):
        for send in (lambda repo, f: repo.notify('features', [f]), lambda repo, f: repo.notify('feature', f)):
            repo = FeatureHubRepository()
            repo.notify('features', [_f()])
            told, changed = [], []
            repo.register_feature_listener('ling-orm', lambda f: told.append(f.locked))
            repo.register_features_changed_listener(changed.append)
            for _ in range(2):
                send(repo, {**_f(), 'l': True})
            self.assertTrue(repo.feature('ling-orm').locked)
            self.assertEqual((told, changed), ([True], [['ling-orm']]))

    def test_an_absent_lock_is_false(self):
        repo = FeatureHubRepository()
        repo.notify('features', [_f()])
        changed = []
        repo.register_features_changed_listener(changed.append)
        for lock in ({}, {'l': None}):
            repo.notify('features', [{**{k: v for k, v in _f().items() if k != 'l'}, **lock}])
        self.assertEqual(changed, [])


# a FeatureHub that counts what it is asked. statuses are for the first requests, after which it answers 200
class _FeatureHub:
    def __init__(self, test, *statuses, streaming=False):
        self.statuses, self.requests, self.open = list(statuses), [], 0
        self._lock = threading.Lock()
        self._closing = threading.Event()
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                with hub._lock:
                    hub.requests.append(self.headers.get('x-featurehub'))
                    status = hub.statuses.pop(0) if hub.statuses else 200
                body = b'' if streaming else json.dumps(
                    [{'id': 'e', 'features': [_f(self.headers.get('x-featurehub') or 'kwong')]}]).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'text/event-stream' if streaming else 'application/json')
                self.send_header('Connection', 'close')
                if streaming and status == 200:
                    self.send_header('Transfer-Encoding', 'chunked')  # so the client gets each event as it is sent
                else:
                    self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if streaming and status == 200:
                    event = b'event: features\ndata: ' + json.dumps([_f()]).encode() + b'\n\n'
                    self.wfile.write(b'%x\r\n%s\r\n' % (len(event), event))
                    self.wfile.flush()
                    hub._closing.wait(20)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{server.server_port}'
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        test.addCleanup(self._closing.set)


class PassiveAsksAgainTest(TestCase):  # passive-asks-again, passive_polling.awaiting_features
    def _config(self, key, *statuses):
        self.hub = _FeatureHub(self, *statuses)
        config = FeatureHubConfig(self.hub.url, [key])
        self.addCleanup(config.close)
        with patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01):
            config.use_polling_edge_service(0.5, passive=True)
            config.get_or_create_edge_service()
        return config

    def _read_until(self, context, value, requests):
        for _ in range(3):
            context.feature('chago')  # before the interval has passed, and one that isn't held
        self.assertEqual(len(self.hub.requests), requests)
        time.sleep(0.6)
        self.assertEqual(len(self.hub.requests), requests)
        for _ in range(3):
            context.feature('chago')
        until = time.monotonic() + 5
        while context._repository.feature('ling-orm').get_string != value and time.monotonic() < until:
            time.sleep(0.01)
        self.assertEqual(context._repository.feature('ling-orm').get_string, value)
        self.assertEqual(len(self.hub.requests), requests + 1)

    def test_after_a_failed_first_request(self):
        config = self._config(CLIENT_KEY, 503)
        asyncio.run(config.init())
        self._read_until(config.new_context(), 'kwong', 1)

    def test_after_a_context_changes_request_failed(self):
        config = self._config(SERVER_KEY, 200, 503)
        asyncio.run(config.init())
        context = config.new_context().user_key('orm').build_sync()
        self.assertEqual(config.repository().readiness, Readiness.Stale)
        self._read_until(context, 'userkey=orm', 2)
        self.assertEqual(config.repository().readiness, Readiness.Ready)


class OneConnectionTest(TestCase):  # one-connection, transport.one_connection
    def _start(self, config):
        start = threading.Barrier(20)

        def run():
            start.wait()
            asyncio.run(config.init(wait_for_ready=10))
        threads = [threading.Thread(target=run) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)

    def test_threads_starting_at_once_share_one_connection(self):
        made, attached = [], []

        class Slow(_Edge):
            def __init__(self):
                time.sleep(0.05)  # so every thread gets here, unless making it is guarded
                super().__init__()
                made.append(self)

        class Store(_Store):
            async def attach(self, target):
                attached.append(1)
                await asyncio.sleep(0.05)

        config = FeatureHubConfig('http://edge/', [CLIENT_KEY], edge_provider=lambda r, k, u: Slow())
        config.repository().notify('features', [_f()])
        config.add_store(Store())
        for starts in (1, 2):  # and the same when it is started again after close()
            self._start(config)
            self.assertEqual((len(made), len(attached)), (starts, starts))
            config.close()
            self.assertEqual([edge.closed for edge in made], [1] * starts)

    def test_threads_starting_at_once_open_one_stream(self):
        hub = _FeatureHub(self, streaming=True)
        config = FeatureHubConfig(hub.url, [CLIENT_KEY])
        self.addCleanup(config.close)
        self._start(config)
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        self.assertEqual(len(hub.requests), 1)

    def test_the_streaming_client_starts_one_thread(self):
        started = []

        class Slow:
            stopped = failed = cancelled = False
            ident = None

            def is_alive(self):
                alive = self.ident is not None
                time.sleep(0.02)
                return alive

            def start(self):
                started.append(1)
                self.ident = 1

        with patch('featurehub_sdk.streaming_edge_service._StreamingThread', side_effect=lambda *a: Slow()):
            client = StreamingEdgeClient('http://edge/', [CLIENT_KEY], MagicMock())
            threads = [threading.Thread(target=lambda: asyncio.run(client.poll())) for _ in range(20)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual(len(started), 1)

    def test_nothing_connects_after_close(self):
        for mode, key in (('stream', CLIENT_KEY), ('active', CLIENT_KEY), ('passive', CLIENT_KEY),
                          ('active', SERVER_KEY), ('passive', SERVER_KEY)):
            with self.subTest(mode=mode, key=key):
                hub = _FeatureHub(self, streaming=mode == 'stream')
                config = FeatureHubConfig(hub.url, [key])
                self.addCleanup(config.close)
                if mode != 'stream':
                    with patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01):
                        config.use_polling_edge_service(0.1, passive=mode == 'passive')
                        config.get_or_create_edge_service()
                asyncio.run(config.init(wait_for_ready=10))
                before = config.new_context()
                config.close()
                time.sleep(0.2)
                requests = len(hub.requests)
                with patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01):
                    for context in (before, config.new_context()):
                        self.assertIs(context.user_key('ling'), context)
                        self.assertEqual(context.feature('ling-orm').get_string, 'kwong')
                        asyncio.run(context.build())
                        context.build_sync()
                        self.assertEqual(context.feature('ling-orm').get_string, 'kwong')
                    time.sleep(0.3)
                self.assertEqual(len(hub.requests), requests)

    # closing a stream that is quiet, as most are most of the time, used to wait for the next data on it
    def test_closing_a_quiet_stream_does_not_wait(self):
        hub = _FeatureHub(self, streaming=True)
        config = FeatureHubConfig(hub.url, [CLIENT_KEY])
        asyncio.run(config.init(wait_for_ready=10))
        thread = config.get_or_create_edge_service()._streaming_thread
        time.sleep(0.2)  # so it is waiting for data
        started = time.monotonic()
        with self.assertNoLogs('featurehub_sdk', 'WARNING'):
            config.close()
            self.assertLess(time.monotonic() - started, 2)
            thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_a_retry_that_was_waiting_does_not_connect(self):
        hub = _FeatureHub(self, *[503] * 9, streaming=True)
        with patch.object(_StreamingThread, 'STATUS_RETRY_DELAY', 0.3):
            config = FeatureHubConfig(hub.url, [CLIENT_KEY])
            asyncio.run(config.init())
        until = time.monotonic() + 5
        while not hub.requests and time.monotonic() < until:
            time.sleep(0.01)
        config.close()
        time.sleep(0.5)
        self.assertEqual(len(hub.requests), 1)

    # closed by another thread while init() or build() is starting the connection
    def test_closed_while_starting(self):
        for start in (lambda config: config.init(), lambda config: config.new_context().build()):
            edge = _Edge(lambda: config.close())
            config = FeatureHubConfig('http://edge/', [CLIENT_KEY], edge_provider=lambda r, k, u: edge)
            asyncio.run(start(config))
            self.assertEqual(edge.closed, 2)  # by close(), and once the start that it raced with is over

    # init() is the application asking to start again. contexts made before it use the new connection
    def test_init_after_close_starts_again(self):
        hub = _FeatureHub(self)
        config = FeatureHubConfig(hub.url, [SERVER_KEY])
        self.addCleanup(config.close)
        config.use_polling_edge_service(0)
        asyncio.run(config.init())
        context = config.new_context()
        config.close()
        asyncio.run(config.init())
        self.assertEqual(len(hub.requests), 2)
        context.user_key('orm').build_sync()
        self.assertEqual(context.feature('ling-orm').get_string, 'userkey=orm')
        self.assertEqual(len(hub.requests), 3)
