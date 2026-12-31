# featurehub-protocol.yaml 1.28.11: each test names the conformance check or rule it is for
import asyncio
import threading
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_store import SOURCE_LOCAL_YAML_STORE
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.test import test_protocol_1_22 as before  # not its test cases, or they would run again
from featurehub_sdk.test import test_protocol_1_28_9 as stores
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm
from featurehub_sdk.test.test_protocol_1_28_10 import _config, _failed, _Own

WAIT = 1.5  # far longer than anything here takes, unless it hangs


# a listener that has another thread do this, and waits for it. .hung is whether it had to give up. the first time only
class _Waits:
    def __init__(self, action, when=lambda *args: True):
        self.action, self.when, self.called, self.hung, self.error = action, when, 0, False, None
        self.finished = threading.Event()

    def __call__(self, *args):
        if self.called or not self.when(*args):
            return
        self.called += 1

        def run():
            try:
                self.action()
            except Exception as err:
                self.error = err
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(WAIT)
        self.hung = thread.is_alive()
        self.finished.set()


class NoLocksTest(TestCase):  # connection_events.no_locks, listeners-still-true
    def _check(self, listener):
        self.assertTrue(listener.finished.wait(WAIT * 2))
        self.assertEqual((listener.called, listener.hung, listener.error), (1, False, None))

    # an application's own connection, which fails once it has been made, or while it is being made
    def test_the_connection_fails(self):
        for as_made in (False, True):
            for replaces in (True, False):
                for register in ('connection_failed', 'readiness'):
                    with self.subTest(as_made=as_made, replaces=replaces, register=register):
                        made = []

                        def maker(report):
                            def make(repository):
                                made.append(_Own(repository, report))
                                return made[-1]
                            return make
                        config, provider, _ = _config(self, maker(_failed if as_made else None), maker(None),
                                                      key=SERVER_KEY)
                        repository = config.repository()

                        def act():
                            if replaces:
                                config.edge_service_provider(provider)
                                config.get_or_create_edge_service()
                            _orm(config, 'paid').build_sync().feature('ling-orm')
                        listener = _Waits(act, lambda *args: repository.connection_failed)
                        getattr(repository, f'register_{register}_listener')(listener)
                        edge = config.get_or_create_edge_service()
                        if not as_made:
                            _failed(edge)
                        self._check(listener)
                        self.assertEqual(len(made), 2 if replaces else 1)
                        context = _orm(config, 'paid').build_sync()
                        self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                        newest = config.get_or_create_edge_service()
                        self.assertEqual([e.closed for e in made if e is not newest], [1] if replaces else [])
                        self.assertEqual((newest.closed, newest.told), (0, [_header('paid')]))

    # the replacement is told the user's context while it is being made, which tells the listeners that it is Stale
    def test_carry_on(self):
        class Own(_Own):
            def carry_on(self, header, attributes, started):
                if header is not None:
                    self.context_header = header
                    self.repository.receiver_for_context(header)
        config, provider, _ = _config(self, lambda r: Own(r), key=SERVER_KEY)
        context = _orm(config).build_sync()
        config.close()
        context.attribute_values('plan', 'paid')
        config._user_context.change(_header('paid'), {'userkey': ['orm'], 'plan': ['paid']})
        listener = _Waits(lambda: context.attribute_values('plan', 'gold').build_sync(),
                          lambda readiness: readiness == Readiness.Stale)
        config.repository().register_readiness_listener(listener)
        config._closed = False
        edge = config.get_or_create_edge_service()
        self._check(listener)
        self.assertEqual(edge.context_header, _header('gold'))  # changed while it was being made, and not lost

    # polling: the plan changes, and a listener is told that what is held is Stale, or the key is rejected
    def test_polling(self):
        for status in (200, 403):
            for passive in (False, True):
                with self.subTest(status, passive=passive):
                    def answer(handler):
                        plan = handler.headers.get('x-featurehub')
                        return status if plan == _header('paid') else 200, [{'id': 'e', 'features': [_f(plan)]}]
                    hub = before._Hub(self, answer)
                    config = before._polling(self, hub, interval=30, passive=passive)
                    context = _orm(config).build_sync()

                    def act():
                        config.use_polling_edge_service(60, passive=passive)
                        config.get_or_create_edge_service()
                        _orm(config, 'gold').build_sync().feature('ling-orm')
                    listener = _Waits(act, lambda readiness: readiness == Readiness.Stale)
                    config.repository().register_readiness_listener(listener)
                    context.attribute_values('plan', 'paid').build_sync()
                    self._check(listener)
                    self.assertEqual(context.feature('ling-orm').get_string, _header('gold'))

    # the provider reads a feature itself, with no listener being told anything
    def test_a_provider_that_uses_the_config(self):
        read = []

        def make(repository):
            read.append(config.new_context().feature('ling-orm').get_string)
            return _Own(repository)
        config, _, asked = _config(self, make)
        thread = threading.Thread(target=config.get_or_create_edge_service, daemon=True)
        thread.start()
        thread.join(WAIT)
        self.assertFalse(thread.is_alive())
        self.assertEqual((read, len(asked)), ([None], 1))

    # threads that start a config together still make one connection, and each has it
    def test_one_connection(self):
        making, release, made = threading.Event(), threading.Event(), []

        def make(repository):
            made.append(_Own(repository))
            making.set()
            release.wait(5)
            return made[-1]
        config, _, _ = _config(self, make)
        got = []
        threads = [threading.Thread(target=lambda: got.append(config.get_or_create_edge_service()), daemon=True)
                   for _ in range(8)]
        for thread in threads:
            thread.start()
        self.assertTrue(making.wait(5))
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual((len(made), len(got)), (1, 8))
        self.assertTrue(all(edge is made[0] for edge in got))

    # another thread starts the config just as a listener is told something: what it starts is polled
    def test_started_as_a_listener_is_told(self):
        made = []

        def make(repository):
            made.append(_Own(repository, _failed if not made else None))
            return made[-1]
        config, _, _ = _config(self, make)
        listener = _Waits(lambda: asyncio.run(config.init()))
        config.repository().register_connection_failed_listener(listener)
        config.get_or_create_edge_service()
        self._check(listener)
        newest = config.get_or_create_edge_service()
        self.assertEqual((newest.polled, newest.closed), (1, 0))
        self.assertEqual([e.closed for e in made if e is not newest], [1] * (len(made) - 1))

    # the config is closed while a connection is being made on another thread
    def test_closed_while_being_made(self):
        making, release, made = threading.Event(), threading.Event(), []

        def make(repository):
            made.append(_Own(repository))
            making.set()
            release.wait(5)
            return made[-1]
        config, _, _ = _config(self, make)
        thread = threading.Thread(target=config.get_or_create_edge_service, daemon=True)
        thread.start()
        self.assertTrue(making.wait(5))
        config.close()
        release.set()
        thread.join(5)
        self.assertEqual([e.closed for e in made], [1])


class StoreNoLocksTest(stores._Store):  # no_locks, for features that a store brings
    def test_a_refresh(self):
        self._others_write(stores.LING)
        store = self._attach()
        for register, version in (('features_changed', 2), ('raw_update', 3)):
            with self.subTest(register):
                listener = _Waits(store.refresh)
                getattr(self.repo, f'register_{register}_listener')(listener)
                self._others_write(dict(stores.LING, version=version))
                store.refresh()
                self.assertEqual((listener.called, listener.hung, listener.error), (1, False, None))
                self.assertEqual(self._held(), [f'1:{version}:ling'])
                self._notify(store, 'feature', dict(stores.ORM, version=version))
                self.assertEqual(self._stored(), [f'1:{version}:ling', f'2:{version}:orm'])

    # two threads refresh at once, and the one that read first is the last to give the repository what it read
    def test_an_older_read(self):
        self._others_write(stores.LING)
        store = self._attach()
        self._others_write(dict(stores.LING, version=2))
        notify = self.repo.notify_stored_features

        def later(*args):
            self._others_write(dict(stores.LING, version=2), stores.TOFU)
            with patch.object(self.repo, 'notify_stored_features', notify):
                store.refresh()
            return notify(*args)
        with patch.object(self.repo, 'notify_stored_features', later):
            store.refresh()
        self.assertEqual(self._held(), ['1:2:ling', '3:1:tofu'])
        self.assertEqual(store._last_sha, self.repo.features_sha)

    def test_a_first_write_that_was_given_up(self):
        self.redis.down = True
        store = self._attach()
        self._notify(store, 'features', [stores.LING])
        self.redis.down = False
        self._others_write(stores.TOFU)
        write = store._write

        # another process adds one as it is written, so the repository is then given it
        def later(*args):
            with patch.object(store, '_write', write):
                self._others_write(stores.TOFU, stores.ORM)
                return write(*args)
        listener = _Waits(store.refresh)
        self.repo.register_features_changed_listener(listener)
        with patch.object(store, '_write', later):
            store.refresh()
        self.assertEqual((listener.called, listener.hung, listener.error), (1, False, None))
        self.assertEqual(self._held(), ['1:1:ling', '2:1:orm'])

    def test_read_only(self):
        self._others_write(stores.LING)
        store = RedisFeatureStore(self.redis)
        config = FeatureHubConfig.read_only(store, before.KEY)
        self.addCleanup(config.close)
        asyncio.run(config.init(wait_for_ready=5))
        listener = _Waits(store.refresh)
        config.repository().register_features_changed_listener(listener)
        self._others_write(dict(stores.LING, version=2))
        store.refresh()
        self.assertEqual((listener.called, listener.hung, listener.error), (1, False, None))


# transport-context-again: a store (a local file, say) brings features for the context, and the first request fails
class SameContextTest(TestCase):
    def test_polling(self):
        for interval in (0, 30):
            for passive in (False, True):
                with self.subTest(interval=interval, passive=passive):
                    answers, held = [503], []

                    def answer(handler):
                        held.append((repository.readiness, context.feature('ling-orm').get_string))
                        return answers.pop(0) if answers else 200, [{'id': 'e', 'features': [_f('from featurehub')]}]
                    hub = before._Hub(self, answer)
                    config = before._polling(self, hub, interval=interval, passive=passive)
                    repository, context = config.repository(), _orm(config)

                    context.build_sync()
                    repository.notify('features', [_f('stored')], SOURCE_LOCAL_YAML_STORE)
                    self.assertEqual(repository.readiness, Readiness.Ready)
                    context.build_sync()
                    self.assertEqual(held[1], (Readiness.Ready, 'stored'))
                    self.assertEqual((len(held), context.feature('ling-orm').get_string), (2, 'from featurehub'))
                    context.build_sync()
                    self.assertEqual((len(held), repository.readiness), (2, Readiness.Ready))

    def test_an_own_connection(self):
        held, made = [], []

        class Own(_Own):
            async def context_change(self, header, attributes=None):
                held.append((self.repository.readiness, self.repository.feature('ling-orm').get_string))
                await super().context_change(header, attributes)

        def make(repository):
            made.append(Own(repository))
            made[0].fails = 2
            return made[0]
        config, _, _ = _config(self, make, key=SERVER_KEY)
        repository, context = config.repository(), _orm(config)
        with self.assertRaises(OSError):
            context.build_sync()
        repository.notify('features', [_f('stored')], SOURCE_LOCAL_YAML_STORE)
        with self.assertRaises(OSError):
            context.build_sync()
        self.assertEqual((repository.readiness, context.feature('ling-orm').get_string), (Readiness.Ready, 'stored'))
        context.build_sync()
        self.assertEqual(held[1:], [(Readiness.Ready, 'stored')] * 2)
        self.assertEqual(context.feature('ling-orm').get_string, _header('free'))
        context.build_sync()
        self.assertEqual(len(held), 3)
        context.attribute_values('plan', 'paid').build_sync()  # another context's are not in use for it
        self.assertEqual(held[3][0], Readiness.Stale)
