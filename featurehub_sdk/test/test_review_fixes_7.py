# what was found reviewing the fixes in test_review_fixes_6.py and protocol 1.28.13
import asyncio
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_store import FeatureStoreTarget
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.test import test_protocol_1_22 as before  # not its test cases, or they would run again
from featurehub_sdk.test import test_protocol_1_28_6 as afresh
from featurehub_sdk.test import test_protocol_1_28_9 as stores
from featurehub_sdk.test.test_protocol_1_13 import SERVER_KEY, _f
from featurehub_sdk.test.test_protocol_1_28_10 import _config, _Own
from featurehub_sdk.test import test_review_fixes_6 as overlapping
from featurehub_sdk.test.test_review_fixes_6 import _start

LING, ORM, TOFU = stores.LING, stores.ORM, stores.TOFU


class ChangedBackTest(TestCase):
    # a listener told that the user's plan is changing changes it back, to the one the connection has already
    def test_a_listener_changes_it_back(self):
        for own in (True, False):
            for first in ({'plan': 'free'}, {}):  # {}: an anonymous user with no attributes
                with self.subTest(own=own, first=first):
                    if own:
                        config, _, _ = _config(self, _Own, key=SERVER_KEY)
                        asked = config.get_or_create_edge_service().told
                    else:
                        def later(handler):  # or the listener may not be told that it was Stale
                            time.sleep(0.05)
                            return 200, [{'id': 'e', 'features': [_f(handler.headers.get('x-featurehub') or '')]}]
                        hub = before._Hub(self, later)
                        config, asked = before._polling(self, hub, interval=30), hub.contexts
                    context, done = config.new_context(), []
                    for name, value in first.items():
                        context.attribute_values(name, value)
                    context.build_sync()
                    if own and not first:
                        config.repository().notify('features', [_f('')])
                    self.assertEqual(config.repository().readiness, Readiness.Ready)

                    def listener(readiness):
                        if readiness == Readiness.Stale and not done:
                            done.append(1)
                            context.attribute_values('plan', first.get('plan')).build_sync()
                            done.append(2)
                    config.repository().register_readiness_listener(listener)
                    context.attribute_values('plan', 'paid').build_sync()
                    self.assertTrue(afresh._until(lambda: len(done) == 2))
                    self.assertTrue(afresh._until(lambda: config.repository().readiness == Readiness.Ready, 2))
                    self.assertEqual(asked[-1] or '', 'plan=free' if first else '')
                    config.repository().notify('feature', _f('updated', version=5))
                    self.assertEqual(context.feature('ling-orm').get_string, 'updated')


class ClosingTest(TestCase):
    # one that was replaced while it was being made is given again, just as it is about to be closed
    def test_given_again_as_it_is_closed(self):
        for slow_close in (False, True):
            with self.subTest(slow_close=slow_close):
                making, release, closing = threading.Event(), threading.Event(), threading.Event()
                self.addCleanup(release.set)

                class Reused(_Own):
                    open = True

                    def carry_on(self, header, attributes, started):
                        self.open = True

                    def close(self):
                        if slow_close:
                            closing.set()
                            time.sleep(0.2)
                        super().close()
                        self.open = False
                reused = []

                def older(repository):
                    reused.append(Reused(repository))
                    making.set()
                    release.wait(5)
                    return reused[0]
                config, provider, _ = _config(self, older, _Own)
                real = config._newest_instead_of

                def give_it_again():
                    config.edge_service_provider(lambda *args: reused[0])
                    config.get_or_create_edge_service()

                if not slow_close:
                    get = config.get_or_create_edge_service

                    def newest(edge):
                        def meanwhile():
                            found = get()
                            config.get_or_create_edge_service = get
                            give_it_again()
                            return found
                        config.get_or_create_edge_service = meanwhile
                        return real(edge)
                    config._newest_instead_of = newest
                thread = _start(config.get_or_create_edge_service)
                self.assertTrue(making.wait(5))
                config.edge_service_provider(provider)
                config.get_or_create_edge_service()
                release.set()
                if slow_close:
                    self.assertTrue(closing.wait(5))
                    give_it_again()
                thread.join(5)
                self.assertIs(config.get_or_create_edge_service(), reused[0])
                self.assertTrue(reused[0].open)
                self.assertFalse(reused[0]._replaced)

    # closing it, as the newest is in use, reports a failure
    def test_what_it_reports_as_it_is_closed(self):
        for error in (None, KeyboardInterrupt):
            with self.subTest(error=error):
                making, release = threading.Event(), threading.Event()
                self.addCleanup(release.set)

                class Reports(_Own):
                    def carry_on(self, header, attributes, started):
                        making.set()
                        release.wait(5)
                        if error is not None:
                            raise error('no juad today')

                    def close(self):
                        super().close()
                        self.repository.notify('failed', None)
                config, provider, _ = _config(self, Reports, _Own)

                def older():
                    try:
                        config.get_or_create_edge_service()
                    except KeyboardInterrupt:
                        pass
                thread = _start(older)
                self.assertTrue(making.wait(5))
                config.edge_service_provider(provider)
                config.get_or_create_edge_service()
                config.repository().notify('features', [_f()])
                release.set()
                thread.join(5)
                self.assertEqual((config.repository().readiness, config.repository().connection_failed),
                                 (Readiness.Ready, False))

    # a connection that was in use is replaced before its listeners are told, and the next one can't be made
    def test_replaced_before_its_listeners_are_told(self):
        made = []

        def make(repository):
            made.append(_Own(repository))
            if len(made) == 2:
                repository.notify('features', [_f()])
            if len(made) == 3:
                raise ValueError('no juad today')
            return made[-1]
        config, provider, _ = _config(self, make)
        config.get_or_create_edge_service()
        repository = config.repository()
        repository.notify('failed', None)
        config.edge_service_provider(provider)
        real, errors, in_one_step = repository.new_connection, [], []

        def new_connection():
            made_it, undo = real()

            def replaced_first(tell):
                def told():
                    repository.new_connection = real
                    config.edge_service_provider(provider)
                    try:
                        config.get_or_create_edge_service()
                    except ValueError as err:
                        errors.append(err)
                    if tell is not None:
                        tell()
                return told

            def in_use():
                in_one_step.append(config._lock._is_owned())  # so another thread can't replace it before this
                return replaced_first(made_it())
            return in_use, undo
        repository.new_connection = new_connection
        try:
            config.get_or_create_edge_service()
        except ValueError as err:
            errors.append(err)
        self.assertTrue(errors)
        self.assertEqual(in_one_step, [True])
        self.assertEqual((repository.readiness, repository.connection_failed), (Readiness.Ready, False))


class PendingReadTest(stores._Store):
    # what another thread does once a refresh has read Redis, and before the repository has what it read
    def _meanwhile(self, name, action):
        real, done = getattr(self.repo, name), []

        def paused(*args, **kwargs):
            if not done:
                done.append(1)
                action()
            return real(*args, **kwargs)
        return patch.object(self.repo, name, paused)

    # Redis goes back to what it had, which has been seen
    def test_it_goes_back(self):
        for read_only in (False, True):
            with self.subTest(read_only=read_only):
                stores._Store.setUp(self)
                self._others_write(LING)
                store = overlapping.ReadOnlyOrderTest._read_only(self) if read_only else self._attach()

                def back():
                    self._others_write(LING)
                    store.refresh()
                self._others_write(LING, TOFU)
                with self._meanwhile('replace_features' if read_only else 'notify_stored_features', back):
                    store.refresh()
                self.assertEqual(self._held(), ['1:1:ling'])
                store.refresh()
                self.assertEqual(self._held(), ['1:1:ling'])
                self._others_write(LING, ORM)
                store.refresh()
                self.assertEqual(self._held(), ['1:1:ling', '2:1:orm'])

    # FeatureHub sends a feature, and its write is given up
    def test_a_write_is_given_up(self):
        store = self._attach()
        self._notify(store, 'features', [LING])
        self._others_write(LING, TOFU)

        def given_up():
            with self._failing(), self.assertLogs('featurehub_sdk', level='ERROR'):
                self._notify(store, 'feature', ORM)
        with self._meanwhile('notify_stored_features', given_up):
            store.refresh()
        self.assertIn('2:1:orm', self._held())
        store.refresh()
        self.assertEqual(self._held(), ['1:1:ling', '2:1:orm', '3:1:tofu'])

    # a repository of your own can't check which read is the newest: an older one is given to it last
    def test_a_repository_of_your_own(self):
        given = []

        class Own:
            meanwhile = None

            def notify(self, status, features, source=None):
                meanwhile, self.meanwhile = self.meanwhile, None
                if meanwhile is not None:
                    meanwhile()
                given.append([f['version'] for f in features])
        own = Own()
        self._others_write(LING)
        store = RedisFeatureStore(self.redis, backoff=0)
        self.addCleanup(store.close)
        asyncio.run(store.attach(FeatureStoreTarget(own, 'http://edge/', before.KEY, read_only=True)))
        self._others_write(dict(LING, version=2))

        def newer():
            self._others_write(dict(LING, version=3))
            _start(store.refresh).join(5)
        own.meanwhile = newer
        store.refresh()
        self.assertEqual(given, [[1], [3], [2], [3]])
        store.refresh()
        self.assertEqual(len(given), 4)  # nothing is new


class QuickFirstTest(TestCase):
    # a full set that changes nothing: no listener of the application's is told before the SDK's own has been
    def test_a_repeated_full_set(self):
        repository, told, slow_told = FeatureHubRepository(), [], threading.Event()
        repository.notify('features', [_f()])

        def quick(update):
            slow_told.wait(0.2)
            told.append('quick')
        quick._quick = True

        def slow(update):
            told.append('slow')
            slow_told.set()
        repository.register_raw_update_listener(slow)
        repository.register_raw_update_listener(quick)
        repository.notify('features', [_f()])
        self.assertTrue(slow_told.wait(5))
        self.assertEqual(told, ['quick', 'slow'])
