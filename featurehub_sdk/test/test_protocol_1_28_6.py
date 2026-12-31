# featurehub-protocol.yaml 1.28.6: each test names the conformance check or rule it is for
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
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm


def _until(done, seconds=5):
    deadline = time.monotonic() + seconds
    while not done() and time.monotonic() < deadline:
        time.sleep(0.005)
    return done()


class _ShortIntervals(TestCase):
    def setUp(self):
        shorter = patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01)
        shorter.start()
        self.addCleanup(shorter.stop)

    # answers with each of these statuses, and then with 200 (or waits for self.release, once that is set)
    def _hub(self, *statuses):
        answers = list(statuses)

        def answer(handler):
            status = answers.pop(0) if answers else 200
            if not answers and self.hold is not None and len(self.hub.contexts) > len(statuses):
                self.hold.wait(5)
            value = handler.headers.get('x-featurehub') or 'kwong'
            return status, [{'id': 'e', 'features': [_f(value, version=20 - len(self.hub.contexts))]}]
        self.hold = None
        self.hub = before._Hub(self, answer)
        return self.hub

    def _told(self, repository):
        told = []
        repository.register_connection_failed_listener(lambda: told.append('failed'))
        repository.register_environment_stale_listener(lambda: told.append('stale'))
        repository.register_readiness_listener(told.append)
        return told

    def _flags(self, repository):
        return repository.connection_failed, repository.environment_stale


def _another_mode(config, passive=False):
    config.use_polling_edge_service(30, passive=passive)
    config.get_or_create_edge_service()


def _another_provider(config):
    config.edge_service_provider(lambda repository, keys, url: PollingEdgeService(url, keys, repository, 30))
    config.get_or_create_edge_service()


WAYS = {'mode': _another_mode, 'passive': lambda config: _another_mode(config, True), 'provider': _another_provider}


class StartsAfreshTest(_ShortIntervals):  # replaced-connection-starts-afresh
    def _stopped(self, status, *more):
        self._hub(200, status, *more)
        config = before._polling(self, self.hub, interval=0.05)
        context = _orm(config).build_sync()
        repository = config.repository()
        self.assertTrue(_until(lambda: any(self._flags(repository))))
        self.assertEqual(repository.readiness, Readiness.Stale)
        return config, context, repository

    def test_replaced(self):
        for status in (403, 236):
            for how, replace in WAYS.items():
                with self.subTest(status, how=how):
                    config, context, repository = self._stopped(status)
                    self.hold = threading.Event()
                    self.addCleanup(self.hold.set)
                    replace(config)
                    self.assertEqual((self._flags(repository), repository.readiness), ((False, False), Readiness.Stale))
                    self.assertEqual(repository.feature('ling-orm').get_string, _header('free'))
                    self.hold.set()
                    asyncio.run(config.init(wait_for_ready=3))
                    self.assertEqual((self._flags(repository), repository.readiness), ((False, False), Readiness.Ready))
                    requests = len(self.hub.contexts)
                    context.attribute_values('plan', 'paid').build_sync()
                    self.assertEqual(self.hub.contexts[requests:], [_header('paid')])
                    self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                    self.assertEqual(repository.readiness, Readiness.Ready)

    def test_a_read_once_the_interval_has_passed(self):
        config, context, repository = self._stopped(403)
        _another_mode(config, passive=True)
        context.feature('ling-orm')
        self.assertTrue(_until(lambda: repository.readiness == Readiness.Ready, 2))
        requests, edge = len(self.hub.contexts), config.get_or_create_edge_service()
        self.assertTrue(_until(lambda: edge._completed == edge._requested))
        edge._last_fetch -= 100
        context.feature('ling-orm')
        self.assertTrue(_until(lambda: len(self.hub.contexts) == requests + 1, 2))

    def test_the_new_one_stops_too(self):
        for status, event in ((403, 'failed'), (236, 'stale')):
            for how, replace in WAYS.items():
                with self.subTest(status, how=how):
                    config, context, repository = self._stopped(status, status)
                    told = self._told(repository)
                    self.assertEqual(told, [event, Readiness.Stale])
                    replace(config)
                    asyncio.run(config.init())
                    self.assertTrue(_until(lambda: any(self._flags(repository)), 2))
                    time.sleep(0.05)
                    self.assertEqual(told.count(event), 2)
                    self.assertEqual(repository.readiness, Readiness.Stale)

    def test_the_plan_changes_while_it_is_stopped(self):
        for status in (403, 236):
            for how, replace in WAYS.items():
                with self.subTest(status, how=how):
                    config, context, repository = self._stopped(status)
                    context.attribute_values('plan', 'paid').build_sync()
                    self.assertEqual(len(self.hub.contexts), 2)
                    replace(config)
                    asyncio.run(config.init(wait_for_ready=3))
                    self.assertEqual(self.hub.contexts[2:3], [_header('paid')])
                    self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                    self.assertEqual(repository.readiness, Readiness.Ready)

    def test_stopped_before_any_features(self):
        for how, replace in WAYS.items():
            with self.subTest(how):
                self._hub(403)
                config = before._polling(self, self.hub, CLIENT_KEY, interval=30)
                told = []
                config.repository().register_readiness_listener(told.append)
                asyncio.run(config.init())
                replace(config)
                self.assertEqual(self._flags(config.repository()), (False, False))
                asyncio.run(config.init(wait_for_ready=3))
                self.assertEqual(told, [Readiness.NotReady, Readiness.Failed, Readiness.NotReady, Readiness.Ready])

    def test_only_closed_or_not_made(self):
        for status in (403, 236):
            with self.subTest(status):
                config, context, repository = self._stopped(status)
                flags = self._flags(repository)
                config.get_or_create_edge_service().close()
                self.assertEqual(self._flags(repository), flags)
                with self.assertRaises(ValueError):
                    config.use_polling_edge_service(-1)
                self.assertEqual(self._flags(repository), flags)

                def broken(*_):
                    raise ValueError('no juad today')
                config.edge_service_provider(broken)
                with self.assertRaises(ValueError):
                    config.get_or_create_edge_service()
                self.assertEqual(self._flags(repository), flags)
                config.close()
                self.assertEqual(self._flags(repository), flags)
                with self.assertRaises(ValueError):
                    asyncio.run(config.init())
                self.assertEqual(self._flags(repository), flags)

    # nothing_from_the_old_one: the old one's answer comes once it has been replaced, and before it has been closed
    def test_the_old_one_stops_before_it_is_closed(self):
        for streaming in (False, True):
            for status in (403, 236):
                with self.subTest(status, streaming=streaming):
                    asked, release = threading.Event(), threading.Event()
                    self.addCleanup(release.set)

                    def answer(handler):
                        if len(hub.contexts) > 1:
                            return 200, [{'id': 'e', 'features': [_f('new')]}]
                        asked.set()
                        release.wait(5)
                        if streaming and status == 236:
                            return 200, b'event: config\ndata: {"edge.stale": true}\n\n'
                        return status, [{'id': 'e', 'features': [_f('old', version=9)]}]
                    hub = before._Hub(self, answer, 'text/event-stream')
                    config = FeatureHubConfig(hub.url, [CLIENT_KEY], edge_provider=lambda repository, keys, url: (
                        StreamingEdgeClient(url, keys, repository) if streaming else
                        PollingEdgeService(url, keys, repository, 30)))
                    self.addCleanup(config.close)
                    old = config.get_or_create_edge_service()
                    threading.Thread(target=lambda: asyncio.run(old.poll()), daemon=True).start()
                    self.assertTrue(asked.wait(5))
                    with patch.object(old, 'close'):
                        _another_mode(config)
                    release.set()
                    time.sleep(0.1)
                    asyncio.run(config.init(wait_for_ready=3))
                    old.close()
                    repository = config.repository()
                    self.assertEqual((self._flags(repository), repository.readiness), ((False, False), Readiness.Ready))
                    self.assertEqual(repository.feature('ling-orm').get_string, 'new')

    def test_streaming(self):
        for first in (403, 'stale'):
            for how in ('polling', 'streaming'):
                with self.subTest(first, how=how):
                    def answer(handler):
                        features = [_f(version=9)]
                        if 'event-stream' not in (handler.headers.get('Accept') or ''):
                            return 200, [{'id': 'e', 'features': features}]
                        if first == 403 and len(hub.contexts) == 2:
                            return 403, b''
                        body = b'event: features\ndata: ' + json.dumps(features).encode() + b'\n\n'
                        if first == 'stale' and len(hub.contexts) == 1:
                            body += b'event: config\ndata: {"edge.stale": true}\n\n'
                        return 200, body
                    hub = before._Hub(self, answer, 'text/event-stream')
                    config = FeatureHubConfig(hub.url, [CLIENT_KEY], edge_provider=lambda repository, keys, url:
                                              StreamingEdgeClient(url, keys, repository))
                    self.addCleanup(config.close)
                    repository = config.repository()
                    with patch('featurehub_sdk.streaming_edge_service._MIN_RECONNECT_DELAY', 0.01), \
                            patch('featurehub_sdk.streaming_edge_service._StreamingThread.INITIAL_RETRY_DELAY', 0.01):
                        asyncio.run(config.init(wait_for_ready=5))
                        self.assertTrue(_until(lambda: any(self._flags(repository))))
                    if how == 'polling':
                        _another_mode(config)
                    else:
                        config.edge_service_provider(config.edge_service_provider())
                        config.get_or_create_edge_service()
                    self.assertEqual((self._flags(repository), repository.readiness), ((False, False), Readiness.Stale))
                    asyncio.run(config.init(wait_for_ready=3))
                    self.assertEqual((self._flags(repository), repository.readiness), ((False, False), Readiness.Ready))


# an application's own connection, as the README says to write one
class _OwnConnection(EdgeService):
    def __init__(self, repository, made):
        self._repository, self.sent, self.taken = repository, [], []
        self._use('')
        made.append(self)

    def _use(self, header):
        self._header, self.receiver = header, self._repository.receiver_for_context(header)

    def carry_on(self, header, attributes, started):
        if header is not None:
            self.context_header = header
            self._use(header)

    async def poll(self):
        self.sent.append(self._header)
        self.taken.append(self.receiver.notify('features', [_f(self._header, version=9)]))

    async def context_change(self, header, attributes=None):
        self._use(header)
        await self.poll()


class OwnConnectionTest(TestCase):  # replaced-connection-carries-on, for an application's own connection
    # what the new one fetches for the user's context is used at once, without the context being built again
    def test_replaced(self):
        for plan in ('free', 'paid'):  # paid: it changes while the config is closed
            with self.subTest(plan):
                made = []

                def make(repository, keys, url):
                    return _OwnConnection(repository, made)
                config = FeatureHubConfig('http://chago.invalid', [SERVER_KEY], edge_provider=make)
                self.addCleanup(config.close)
                context, repository = _orm(config).build_sync(), config.repository()
                if plan == 'paid':
                    config.close()
                    context.attribute_values('plan', 'paid').build_sync()
                else:
                    config.edge_service_provider(make)
                asyncio.run(config.init(wait_for_ready=1))
                new = made[-1]
                self.assertEqual(len(made), 2)
                self.assertEqual((new.sent, new.taken), ([_header(plan)], [True]))
                self.assertEqual(repository.readiness, Readiness.Ready)
                self.assertEqual(context.feature('ling-orm').get_string, _header(plan))
                # building it again, unchanged, fetches nothing more
                context.build_sync()
                self.assertEqual(len(new.sent), 1)


class ListenersStillTrueTest(_ShortIntervals):  # listeners-still-true
    def _run(self, status, act, *more):
        self._hub(200, status, *more)
        config = before._polling(self, self.hub, CLIENT_KEY, interval=0.05)
        repository, acted, told = config.repository(), [], []
        done = threading.Event()

        def first():
            if not acted:
                acted.append(True)
                act(config)
                done.set()
        event = 'connection_failed' if status == 403 else 'environment_stale'
        register = getattr(repository, f'register_{event}_listener')
        register(first)
        register(lambda: told.append(getattr(repository, event)))
        asyncio.run(config.init())
        self.assertTrue(done.wait(5))
        time.sleep(0.1)
        return told

    # the new connection's own thread has told both before the first one's goes on
    def _replace(self, config):
        _another_mode(config)
        asyncio.run(config.init())
        time.sleep(0.1)

    def test_replaced(self):
        for status in (403, 236):
            with self.subTest(status):
                self.assertEqual(self._run(status, self._replace), [])

    def test_the_new_one_stops_too(self):
        for status in (403, 236):
            with self.subTest(status):
                self.assertEqual(self._run(status, self._replace, status), [True])

    def test_only_closed(self):
        for status in (403, 236):
            with self.subTest(status):
                self.assertEqual(self._run(status, lambda config: config.get_or_create_edge_service().close()), [True])


class HostNameTest(TestCase):  # featurehub_edge.request_url.host_name_escapes
    def test_refused(self):
        for host in ('tofu%40fiona.invalid', 'tofu%2Fx', 'tofu%C3%A9', 'ling:juad@tofu%2Fx'):
            for url in (f'http://{host}/', f'HTTPS://{host}', f'//{host}/', host, f'{host}/chago?q=1'):
                for name, make in (
                        ('config', lambda: FeatureHubConfig(url, [CLIENT_KEY])),
                        ('snapshots', lambda: FeatureHubConfig(features_url=url)),
                        ('polling', lambda: PollingEdgeService(url, [CLIENT_KEY], FeatureHubRepository(), 0)),
                        ('streaming', lambda: StreamingEdgeClient(url, [CLIENT_KEY], FeatureHubRepository())),
                        ('updater', lambda: FeatureUpdater(url, CLIENT_KEY))):
                    # nor looked up: a DNS server would be sent the password
                    with self.subTest(name, url=url), patch('socket.getaddrinfo') as looked_up:
                        with self.assertRaises(ValueError) as raised:
                            make()
                        looked_up.assert_not_called()
                        self.assertNotIn('tofu', str(raised.exception).lower())

    def test_not_refused(self):  # elsewhere, and in an IPv6 zone
        for url in ('http://ling%40:to%2Ffu@fiona.invalid/a%20b?c=%C3%A9', 'http://[fe80::1%25en0]:80/', 'http://h/%40',
                    'http://h?a=%40', 'http://h#%40'):
            with self.subTest(url):
                FeatureHubConfig(url, [CLIENT_KEY])
                FeatureHubConfig(features_url=url)
                FeatureUpdater(url, CLIENT_KEY)


class PassiveReadTest(_ShortIntervals):  # passive-read-as-a-request-ends
    def test_reads_without_a_pause(self):
        for interval in (30, 0):
            with self.subTest(interval):
                for _ in range(5):
                    self._hub()
                    config = before._polling(self, self.hub, SERVER_KEY, interval=interval, passive=True)
                    context, stop = _orm(config), threading.Event()

                    def read():
                        while not stop.is_set():
                            context.feature('ling-orm')
                    readers = [threading.Thread(target=read, daemon=True) for _ in range(1)]
                    for reader in readers:
                        reader.start()
                    context.build_sync()
                    context.attribute_values('plan', 'paid').build_sync()
                    time.sleep(0.01)
                    stop.set()
                    for reader in readers:
                        reader.join(5)
                    config.close()
                    self.assertEqual(self.hub.contexts, [_header('free'), _header('paid')])
