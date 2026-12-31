# featurehub-protocol.yaml 1.28.10 and feature-store.yaml 1.14.2: each test names the conformance check or rule it is for
import asyncio
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.edge_service import EdgeService
from featurehub_sdk.feature_store import SOURCE_REDIS_STORE
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.test import test_protocol_1_28_9 as stores  # not its test cases, or they would run again
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm

LING, ORM, TOFU = stores.LING, stores.ORM, stores.TOFU


# an application's own connection. as_made(self) is called while it is being made
class _Own(EdgeService):
    def __init__(self, repository, as_made=None):
        self.repository, self.closed, self.told, self.polled, self.fails = repository, 0, [], 0, 0
        if as_made is not None:
            as_made(self)

    async def poll(self):
        self.polled += 1

    async def context_change(self, header, attributes=None):
        self.told.append(header)
        if self.fails:
            self.fails -= 1
            raise OSError('no juad today')
        self.repository.receiver_for_context(header).notify('features', [_f(header)])

    def close(self):
        self.closed += 1


def _failed(edge):
    edge.repository.notify('failed', None)


# makes a config whose connections are made by each of these in turn, and then by the last of them
def _config(test, *makers, key=CLIENT_KEY):
    makers, asked = list(makers), []

    def provider(repository, keys, url):
        asked.append(True)
        return (makers.pop(0) if len(makers) > 1 else makers[0])(repository)
    config = FeatureHubConfig('http://chago.invalid', [key], edge_provider=provider)
    test.addCleanup(config.close)
    return config, provider, asked


class ReplacedWhileBeingMadeTest(TestCase):  # replaced-while-being-made
    def test_the_older_is_closed(self):
        for first in (True, False):  # whether it is the first connection of all
            for only_the_provider in (False, True):
                for another_provider in (False, True):
                    with self.subTest(first=first, only_the_provider=only_the_provider, another=another_provider):
                        made = []

                        def maker(as_made=None):
                            def make(repository):
                                made.append(_Own(repository, as_made))
                                return made[-1]
                            return make
                        makers = [] if first else [maker()]
                        config, provider, _ = _config(self, *makers, maker(_failed), maker(), key=SERVER_KEY)
                        repository, replaced = config.repository(), []

                        def replace():
                            if not replaced:
                                replaced.append(True)
                                config.edge_service_provider(
                                    (lambda r, k, u: maker()(r)) if another_provider else provider)
                                if not only_the_provider:
                                    config.get_or_create_edge_service()
                        if not first:
                            config.get_or_create_edge_service()
                            config.edge_service_provider(provider)
                            made.clear()
                        repository.register_connection_failed_listener(replace)
                        context = _orm(config)
                        self.assertEqual(len(made), 2)
                        # the one that reported is the one closed, whichever was finished first
                        newest = config.get_or_create_edge_service()
                        older = next(e for e in made if e is not newest)
                        self.assertEqual((older.closed, newest.closed), (1, 0))
                        self.assertFalse(repository.connection_failed)
                        context.build_sync()
                        asyncio.run(config.init())
                        self.assertEqual((older.told, older.polled), ([], 0))
                        self.assertEqual((newest.told, newest.polled), ([_header('free')], 1))
                        self.assertEqual(repository.readiness, Readiness.Ready)

    def test_the_same_object_is_not_closed(self):
        made = []

        def make(repository):
            if not made:
                made.append(_Own(repository))
                _failed(made[0])
            return made[0]
        config, provider, _ = _config(self, make)

        def replace():
            config.edge_service_provider(provider)
            config.get_or_create_edge_service()
        config.repository().register_connection_failed_listener(replace)
        edge = config.get_or_create_edge_service()
        self.assertIs(edge, made[0])
        self.assertEqual((edge.closed, edge._replaced), (0, False))
        self.assertFalse(config.repository().connection_failed)

    # there is no connection yet for what a listener reads: another isn't made for it
    def test_a_listener_reads_a_feature(self):
        for first in (True, False):
            with self.subTest(first=first):
                config, provider, asked = _config(self, *([] if first else [_Own]), lambda r: _Own(r, _failed))
                if not first:
                    config.get_or_create_edge_service()
                    config.edge_service_provider(provider)
                    asked.clear()
                read = []
                config.repository().register_connection_failed_listener(
                    lambda: read.append(config.new_context().feature('ling-orm').get_string))
                edge = config.get_or_create_edge_service()
                deadline = time.monotonic() + 5  # the listener waits for the connection to be made
                while not read and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertEqual((len(asked), read, edge.closed), (1, [None], 0))
                self.assertIs(config.get_or_create_edge_service(), edge)

    # the listener closes the config instead
    def test_closed_while_being_made(self):
        made = []

        def make(repository):
            made.append(_Own(repository, _failed))
            return made[-1]
        config, _, _ = _config(self, make)
        config.repository().register_connection_failed_listener(config.close)
        config.get_or_create_edge_service()
        self.assertEqual([e.closed for e in made], [1])
        self.assertIsNone(config._current_edge_service())

    # the older one can't be made, but the one that replaced it was
    def test_the_older_can_not_be_made(self):
        newest = []

        def broken(repository):
            repository.notify('failed', None)
            raise ValueError('no juad today')

        def make(repository):
            newest.append(_Own(repository))
            return newest[-1]
        config, provider, _ = _config(self, broken, make)

        def replace():
            config.edge_service_provider(provider)
            config.get_or_create_edge_service()
        config.repository().register_connection_failed_listener(replace)
        self.assertIs(config.get_or_create_edge_service(), newest[0])
        self.assertEqual((len(newest), newest[0].closed, config.repository().connection_failed), (1, 0, False))


class StartsAfreshTest(TestCase):  # replaced-connection-starts-afresh
    # it brings features, and then can't be made
    def test_features_and_then_an_error(self):
        for event in ('failed', 'stale'):
            for had in (False, True):
                with self.subTest(event, had=had):
                    def broken(repository):
                        repository.notify('features', [_f('new', version=2)])
                        raise ValueError('no juad today')
                    config, provider, _ = _config(self, _Own, broken, _Own)
                    config.get_or_create_edge_service()
                    repository, told = config.repository(), []
                    if had:
                        repository.notify('features', [_f()])
                    if event == 'failed':
                        repository.notify('failed', None)
                    else:
                        repository.mark_environment_stale()
                    repository.register_readiness_listener(told.append)
                    config.edge_service_provider(provider)
                    with self.assertRaises(ValueError):
                        config.get_or_create_edge_service()
                    self.assertEqual((repository.connection_failed, repository.environment_stale),
                                     (event == 'failed', event == 'stale'))
                    self.assertEqual((repository.readiness, told[-1]), (Readiness.Stale, Readiness.Stale))
                    self.assertEqual(repository.feature('ling-orm').get_string, 'new')
                    config.get_or_create_edge_service()
                    repository.notify('features', [_f('newer', version=3)])
                    self.assertEqual((repository.readiness, told[-1]), (Readiness.Ready, Readiness.Ready))

    # rejected before any features, and a store then brings some
    def test_a_store_has_brought_features(self):
        for makes in (True, False):
            with self.subTest(makes=makes):
                def broken(repository):
                    raise ValueError('no juad today')
                config, provider, _ = _config(self, _Own, _Own if makes else broken)
                config.get_or_create_edge_service()
                repository, told = config.repository(), []
                repository.register_readiness_listener(told.append)
                repository.notify('failed', None)
                repository.notify('features', [_f('stored')], SOURCE_REDIS_STORE)
                config.edge_service_provider(provider)
                if makes:
                    config.get_or_create_edge_service()
                    self.assertEqual(repository.readiness, Readiness.Stale)
                    self.assertEqual(repository.feature('ling-orm').get_string, 'stored')
                    repository.notify('features', [_f('new', version=2)])
                    self.assertEqual(told, [Readiness.NotReady, Readiness.Failed, Readiness.Stale, Readiness.Ready])
                else:
                    with self.assertRaises(ValueError):
                        config.get_or_create_edge_service()
                    self.assertEqual((repository.readiness, told), (Readiness.Failed, [Readiness.NotReady,
                                                                                       Readiness.Failed]))


class OwnTransportTest(TestCase):  # replaced_connection.own_transport
    def test_a_provider_that_returns_nothing(self):
        def nothing(repository):
            return None
        for ask in (lambda config: config.get_or_create_edge_service(), lambda config: config.new_context(),
                    lambda config: asyncio.run(config.init())):
            with self.subTest():
                config, _, asked = _config(self, nothing)
                with self.assertRaises(ValueError):
                    ask(config)
                self.assertEqual(len(asked), 1)

    def test_it_is_told_the_context_again(self):  # transport-context-again
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                made = []

                def make(repository):
                    made.append(_Own(repository))
                    made[-1].fails = 0 if replaced and len(made) == 1 else 1
                    return made[-1]
                config, provider, _ = _config(self, make, key=SERVER_KEY)
                context = _orm(config)
                if replaced:
                    context.build_sync()
                    config.edge_service_provider(provider)
                with self.assertRaises(OSError):
                    context.build_sync()
                context.feature('ling-orm')
                asyncio.run(config.init())
                self.assertEqual(made[-1].told, [_header('free')])
                context.build_sync()
                self.assertEqual(made[-1].told, [_header('free')] * 2)
                context.attribute_values('plan', 'paid').build_sync()
                self.assertEqual(made[-1].told, [_header('free')] * 2 + [_header('paid')])
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))


class ListenersStillTrueTest(TestCase):  # listeners-still-true
    # the first listener replaces the connection, and the new one can't be made. on another thread that is only found
    # out once the listeners after it have been looked at
    def _run(self, event, had_features, on_a_thread):
        looked_at = threading.Event()

        def broken(repository):
            if on_a_thread:
                looked_at.wait(5)
            raise ValueError('no juad today')
        config, provider, _ = _config(self, _Own, broken)
        config.get_or_create_edge_service()
        repository, told, threads = config.repository(), [], []
        if had_features:
            repository.notify('features', [_f()])

        def replace():
            being_made = threading.Event()

            def start():
                config.edge_service_provider(lambda *args: (being_made.set(), provider(*args))[1])
                try:
                    config.get_or_create_edge_service()
                except ValueError:
                    pass
            if on_a_thread:
                threads.append(threading.Thread(target=start, daemon=True))
                threads[0].start()
                self.assertTrue(being_made.wait(5))
            else:
                start()
        tell = (lambda: repository.notify('failed', None)) if event == 'connection_failed' else \
            repository.mark_environment_stale
        return repository, told, replace, tell, looked_at, threads

    def test_the_replacement_can_not_be_made(self):
        for event in ('connection_failed', 'environment_stale'):
            for had_features in (False, True):
                for on_a_thread in (False, True):
                    with self.subTest(event, had_features=had_features, on_a_thread=on_a_thread):
                        repository, told, replace, tell, looked_at, threads = \
                            self._run(event, had_features, on_a_thread)
                        register = getattr(repository, f'register_{event}_listener')
                        register(replace)
                        register(lambda: told.append(event))
                        tell()
                        looked_at.set()
                        for thread in threads:
                            thread.join(5)
                        self.assertEqual(told, [event])
                        self.assertTrue(getattr(repository, event))

    # the same for a readiness listener. Failed is the only readiness that a replacement changes
    def test_a_readiness_listener(self):
        for on_a_thread in (False, True):
            with self.subTest(on_a_thread=on_a_thread):
                repository, told, replace, tell, looked_at, threads = \
                    self._run('connection_failed', False, on_a_thread)
                repository.register_readiness_listener(
                    lambda readiness: replace() if readiness == Readiness.Failed else None)
                repository.register_readiness_listener(told.append)
                tell()
                looked_at.set()
                for thread in threads:
                    thread.join(5)
                self.assertEqual(told, [Readiness.NotReady, Readiness.Failed])


class HostNameTest(TestCase):  # featurehub_edge.request_url.host_name_escapes: no slashes, and more after the first two
    def test_refused(self):
        for between in ('', '/', '//\\/', '//\\\\', '///\\'):
            for host in ('tofu%61x', 'ling:juad@tofu%61x', 'ling@tofu%C3%A9'):
                url = f'http:{between}{host}/'
                for make in (lambda: FeatureHubConfig(url, [CLIENT_KEY]), lambda: FeatureUpdater(url, CLIENT_KEY),
                             lambda: FeatureHubConfig(features_url=url)):
                    with self.subTest(url), patch('socket.getaddrinfo') as looked_up:
                        self.assertRaises(ValueError, make)
                        looked_up.assert_not_called()


class StoreTest(stores._Store):
    # store-first-write-keeps-others: a try reads another process's features and fails, and the store is then emptied
    def test_the_first_write_is_tried_until_it_succeeds(self):
        read, sent = RedisFeatureStore._read_if_new, []

        def first_read(store):
            if not sent:
                sent.append(True)
                self.repo.notify('features', [LING, ORM])
                found = read(store)
                self._others_write(TOFU)
                return found
            return read(store)
        with patch.object(RedisFeatureStore, '_read_if_new', first_read), self._failing():
            store = self._attach()
            store.flush()
            store.refresh()
        self.assertEqual(self._stored(), ['3:1:tofu'])
        self.other.flushall()
        store.refresh()
        self.assertLessEqual({'1:1:ling', '2:1:orm'}, set(self._stored()))

    # store-never-filled: FeatureHub's set is given up by a write that reads what another process has stored
    def _seen(self, *features):
        self.setUp()
        store = self._attach()
        self._others_write(*features)
        with self._failing():
            self._notify(store, 'features', [LING, ORM])
        self.other.flushall()
        store.refresh()
        self.assertEqual(self._stored(), [])
        return store

    def test_an_empty_set_counts_as_seen(self):
        self._seen()

    def test_what_was_seen_is_not_written_back_older(self):
        newer = dict(LING, version=5, value='always wonder')
        for update, expected in ((('feature', dict(ORM, version=2)), ['1:5:ling', '2:2:orm', '3:1:tofu']),
                                 (('feature', dict(LING, version=6)), ['1:6:ling', '2:1:orm', '3:1:tofu']),
                                 (('delete_feature', {'id': '3', 'key': 'tofu'}), ['1:5:ling', '2:1:orm']),
                                 (('delete_feature', {'id': '1', 'key': 'ling'}), ['2:1:orm', '3:1:tofu'])):
            with self.subTest(update):
                store = self._seen(newer, TOFU)
                self._notify(store, *update)
                self.assertEqual(self._stored(), expected)
                store.refresh()
                self.assertEqual(self._held(), expected)

    # redis-refresh-keeps-renames: the rename comes as a single feature while the store attaches
    def test_the_first_load_keeps_a_rename(self):
        for before_the_read in (True, False):
            with self.subTest(before_the_read=before_the_read):
                self.setUp()
                self._others_write(_f('kwong', key='fwend'), ORM)
                read, sent = RedisFeatureStore._read_if_new, []

                def first_read(store):
                    found = None if before_the_read else read(store)
                    if not sent:
                        sent.append(True)
                        self.repo.notify('feature', _f('pastry', key='ling'))
                    return read(store) if before_the_read else found
                with patch.object(RedisFeatureStore, '_read_if_new', first_read):
                    store = self._attach()
                for _ in range(2):
                    self.assertEqual(self._held(), ['1:1:ling', '2:1:orm'])
                    self.assertEqual(self.repo.feature('ling').get_string, 'pastry')
                    self.assertIsNone(self.repo.feature('fwend').get_string)
                    store.refresh()
