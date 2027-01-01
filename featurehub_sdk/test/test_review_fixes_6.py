# what was found reviewing the listener thread and overlapping connections (protocol 1.28.12)
import asyncio
import sys
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_store import FeatureStoreTarget, SOURCE_REDIS_STORE
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.test import test_protocol_1_22 as before
from featurehub_sdk.test import test_protocol_1_28_6 as afresh
from featurehub_sdk.test import test_protocol_1_28_9 as stores
from featurehub_sdk.test.test_protocol_1_13 import _f
from featurehub_sdk.test.test_protocol_1_28_10 import _config, _Own

LING, ORM, TOFU = stores.LING, stores.ORM, stores.TOFU


def _start(action):
    thread = threading.Thread(target=action, daemon=True)
    thread.start()
    return thread


class OverlappingConnectionsTest(TestCase):
    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    # one thread is making a connection, and another waits for it
    def test_who_waits_for_it_is_told_that_it_was_replaced(self):
        for closes in (True, False):
            with self.subTest(closes=closes):
                making, release = threading.Event(), threading.Event()
                self.addCleanup(release.set)

                def older(repository):
                    making.set()
                    release.wait(10)
                    return _Own(repository)
                config, provider, _ = _config(self, older, _Own)
                _start(config.get_or_create_edge_service)
                self.assertTrue(making.wait(5))
                got = []
                waiter = _start(lambda: got.append(config.get_or_create_edge_service()))
                time.sleep(0.05)
                if closes:
                    config.close()
                else:
                    config.edge_service_provider(provider)
                waiter.join(2)
                self.assertEqual(len(got), 1)
                self.assertEqual(isinstance(got[0], _Own), not closes)

    # replaced while it is told which user it is for, it reports a failure
    def test_what_a_replaced_one_reports_as_it_carries_on(self):
        for again in (False, True):  # it is told once more, as the context has changed
            with self.subTest(again=again):
                carrying_on, release, made = threading.Event(), threading.Event(), []
                self.addCleanup(release.set)

                class Older(_Own):
                    times = 0

                    def carry_on(self, header, attributes, started):
                        self.times += 1
                        if again and self.times == 1:
                            config._user_context.change('plan=paid', {'plan': ['paid']})
                            return
                        carrying_on.set()
                        release.wait(5)
                        self.repository.notify('failed', None)
                config, provider, _ = _config(self, Older, _Own)
                thread = _start(lambda: made.append(config.get_or_create_edge_service()))
                self.assertTrue(carrying_on.wait(5))
                config.edge_service_provider(provider)
                newest = config.get_or_create_edge_service()
                config.repository().notify('features', [_f()])
                release.set()
                thread.join(5)
                self.assertEqual(made, [newest])
                self.assertFalse(config.repository().connection_failed)
                self.assertEqual(config.repository().readiness, Readiness.Ready)

    def test_a_replaced_one_that_exits_is_closed(self):
        for error in (KeyboardInterrupt, SystemExit, ValueError):
            with self.subTest(error=error):
                made, got = [], []

                class Exits(_Own):
                    def __init__(self, repository):
                        super().__init__(repository)
                        made.append(self)

                    def carry_on(self, header, attributes, started):
                        config.close()
                        raise error('no juad today')
                config, _, _ = _config(self, Exits)
                try:
                    config.get_or_create_edge_service()
                except (KeyboardInterrupt, SystemExit) as err:
                    got.append(type(err))
                self.assertEqual(got, [] if error is ValueError else [error])
                self.assertEqual([e.closed for e in made], [1])

    # the connection has failed, or its environment is stale, and two replacements overlap. neither can be made
    def test_neither_can_be_made(self):
        for older_first in (True, False):
            for event in ('failed', 'stale'):
                with self.subTest(older_first=older_first, event=event):
                    repository, told = FeatureHubRepository(), []
                    if event == 'failed':
                        repository.notify('failed', None)
                    else:
                        repository.mark_environment_stale()
                    before = repository.readiness
                    undo = [repository.new_connection()[1], repository.new_connection()[1]]
                    repository.register_readiness_listener(told.append)
                    for one in undo if older_first else reversed(undo):
                        (one() or (lambda: None))()
                    self.assertEqual((repository.readiness, repository.connection_failed, repository.environment_stale),
                                     (before, event == 'failed', event == 'stale'))
                    self.assertEqual(told[-1], before)
                    # and the next one starts afresh
                    repository.new_connection()[0]()
                    self.assertEqual((repository.readiness, repository.connection_failed, repository.environment_stale),
                                     (Readiness.NotReady, False, False))

    # the older one was made, though it had been replaced, and the newer one can't be
    def test_the_newer_can_not_be_made(self):
        repository, told = FeatureHubRepository(), []
        repository.register_readiness_listener(told.append)
        repository.notify('failed', None)
        (tell, _), (_, undo) = repository.new_connection(), repository.new_connection()
        tell()
        (undo() or (lambda: None))()
        self.assertEqual((repository.readiness, repository.connection_failed), (Readiness.Failed, True))
        self.assertEqual(told[-1], Readiness.Failed)

    # a store had brought features. the replacement brings its own and fails, and can't be made
    def test_it_brought_features(self):
        for brings in (True, False):
            with self.subTest(brings=brings):
                def broken(repository):
                    if brings:
                        repository.notify('features', [_f('pastry', version=2)])
                        repository.notify('failed', None)
                    raise ValueError('no juad today')
                config, provider, _ = _config(self, _Own, broken)
                config.get_or_create_edge_service()
                repository = config.repository()
                repository.notify('failed', None)
                repository.notify('features', [_f()], SOURCE_REDIS_STORE)
                self.assertEqual(repository.readiness, Readiness.Failed)
                config.edge_service_provider(provider)
                with self.assertRaises(ValueError):
                    config.get_or_create_edge_service()
                self.assertEqual(repository.readiness, Readiness.Stale if brings else Readiness.Failed)
                self.assertTrue(repository.connection_failed)

    # the older of two that overlap brought them, and failed
    def test_the_older_brought_features(self):
        repository = FeatureHubRepository()
        repository.notify('failed', None)
        repository.new_connection()
        repository.notify('features', [_f()])
        repository.notify('failed', None)
        (repository.new_connection()[1]() or (lambda: None))()
        self.assertEqual((repository.readiness, repository.connection_failed), (Readiness.Stale, True))

    # a listener told that the connection has failed replaces it while init() waits
    def test_replaced_while_it_is_waited_for(self):
        made = []

        class Own(_Own):
            async def poll(self):
                number = len(made)
                made.append(self)
                threading.Timer(0.05, self.repository.notify,
                                ('failed', None) if number == 0 else ('features', [_f()])).start()
        config, provider, _ = _config(self, Own)

        def replace():
            time.sleep(0.05)  # init() has seen that it failed by then
            config.edge_service_provider(provider)
            asyncio.run(config.get_or_create_edge_service().poll())
        config.repository().register_connection_failed_listener(replace)
        asyncio.run(config.init(wait_for_ready=5))
        self.assertEqual([e.closed for e in made], [1, 0])
        self.assertEqual(config.repository().readiness, Readiness.Ready)

    # it can't wait for longer than it was asked to
    def test_a_replacement_that_does_not_answer(self):
        repository = FeatureHubRepository()
        repository.register_connection_failed_listener(lambda: repository.new_connection()[0]())
        threading.Timer(0.05, repository.notify, ('failed', None)).start()
        started = time.monotonic()
        self.assertEqual(repository.wait_for_ready(0.3), Readiness.NotReady)
        self.assertLess(time.monotonic() - started, 1)


class StoreOrderTest(stores._Store):
    # a listener of the application's sends another update as it is told of one
    def test_a_listener_sends_another_update(self):
        store = self._attach()
        given, real = [], store._on_update

        def recorded(update):
            if len(update.features) == 2:
                time.sleep(0.05)  # any listener of the application's could be called meanwhile
            given.append(sorted(f['key'] for f in update.features))
            real(update)
        recorded._quick = True
        store._remove_listener()
        store._remove_listener = self.repo.register_raw_update_listener(recorded)
        self.repo.register_raw_update_listener(
            lambda update: len(update.features) == 2 and self.repo.notify('features', [LING]))
        self.repo.notify('features', [LING, ORM])
        self.assertTrue(afresh._until(lambda: len(given) == 2))
        store.flush()
        self.assertEqual(given, [['ling', 'orm'], ['ling']])
        self.assertEqual(self._stored(), ['1:1:ling'])

    # two threads bring updates: the store is given each as the repository applies it, so in the same order
    def test_two_threads(self):
        self.addCleanup(sys.setswitchinterval, sys.getswitchinterval())
        sys.setswitchinterval(1e-6)
        repository, given, late = FeatureHubRepository(), [0], []
        repository.notify('features', [_f()])

        def quick(update):
            given.append(update.feature['version'])
            if repository.feature('ling-orm').get_version != max(given):
                late.append(given[-1])
        quick._quick = True
        repository.register_raw_update_listener(quick)
        for thread in [_start(lambda n=n: [repository.notify('feature', _f(version=v)) for v in range(n, 3000, 3)])
                       for n in (2, 3, 4)]:
            thread.join(10)
        self.assertEqual(len(given), 2999)
        self.assertEqual(late, [])

    # another process's features were read by a write that failed, and Redis is then emptied
    def _seen(self, *others):
        store = self._attach()
        self._others_write(*others)
        with self._failing(), self.assertLogs('featurehub_sdk', level='ERROR'):
            self._notify(store, 'features', [LING, ORM])
        self.other.flushall()
        return store

    def test_a_full_set_leaves_one_out(self):
        store = self._seen(LING, TOFU)
        self._notify(store, 'features', [ORM])
        self.assertEqual(self._stored(), ['2:1:orm', '3:1:tofu'])

    def test_a_deletion_with_only_a_key(self):
        for deleted in ({'key': 'ling'}, {'key': 'ling', 'id': '1'}):
            with self.subTest(deleted):
                stores._Store.setUp(self)
                store = self._seen(dict(LING, key='fwend'))
                self._notify(store, 'delete_feature', deleted)
                self.assertEqual(self._stored(), ['2:1:orm'])


class ReadOnlyOrderTest(stores._Store):
    def _read_only(self):
        store = RedisFeatureStore(self.redis, backoff=0)
        self.addCleanup(store.close)
        asyncio.run(store.attach(FeatureStoreTarget(self.repo, 'http://edge/', before.KEY, read_only=True)))
        return store

    # an older read is given to the repository last
    def test_two_refreshes(self):
        self._others_write(LING)
        store = self._read_only()
        self._others_write(dict(LING, version=2))
        real, reading = self.repo.replace_features, []

        def replace(*args, **kwargs):
            if not reading:
                reading.append(1)
                self._others_write(dict(LING, version=3))
                store.refresh()
            return real(*args, **kwargs)
        with patch.object(self.repo, 'replace_features', replace):
            store.refresh()
        self.assertEqual(self._held(), ['1:3:ling'])
        self._others_write(dict(LING, version=4))
        store.refresh()
        self.assertEqual(self._held(), ['1:4:ling'])
