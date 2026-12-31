# featurehub-protocol.yaml 1.28.13: each test names the conformance check or rule it is for
import asyncio
import itertools
import threading
import time
from unittest import TestCase

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.test import test_protocol_1_22 as before  # not its test cases, or they would run again
from featurehub_sdk.test import test_protocol_1_28_6 as afresh
from featurehub_sdk.test import test_protocol_1_28_9 as stores
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm
from featurehub_sdk.test.test_protocol_1_28_10 import _config, _Own
from featurehub_sdk.feature_store import SOURCE_REDIS_STORE


class SameContextTest(afresh._ShortIntervals):  # transport-context-again
    # a connection that has answered is rejected and replaced, and the new one's first request fails
    def test_the_replaced_ones_answer_does_not_count(self):
        for init in (False, True):
            with self.subTest(init=init):
                statuses = [200, 403, 503]
                hub = before._Hub(self, lambda handler: (
                    statuses.pop(0) if statuses else 200,
                    [{'id': 'e', 'features': [_f(handler.headers.get('x-featurehub'))]}]))
                config = before._polling(self, hub)
                context = _orm(config).build_sync()
                context.attribute_values('plan', 'paid').build_sync()
                self.assertTrue(config.repository().connection_failed)
                if init:
                    config.close()
                    asyncio.run(config.init())
                else:
                    config.use_polling_edge_service(0)
                    context.build_sync()
                self.assertEqual(statuses, [])
                self.assertEqual(len(hub.contexts), 3)
                context.build_sync()
                self.assertEqual(len(hub.contexts), 4)
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                context.build_sync()
                self.assertEqual(len(hub.contexts), 4)

    def test_an_own_connection(self):
        made = []

        def make(repository):
            made.append(_Own(repository))
            made[-1].fails = 1 if len(made) == 2 else 0
            return made[-1]
        config, provider, _ = _config(self, make, key=SERVER_KEY)
        context = _orm(config).build_sync()
        made[0].repository.notify('failed', None)
        config.edge_service_provider(provider)
        with self.assertRaises(OSError):
            context.build_sync()
        for told in (2, 2):
            context.build_sync()
            self.assertEqual(made[1].told, [_header('free')] * told)

    # an empty set is an answer, whatever its source is called
    def test_an_empty_set(self):
        hub = before._Hub(self, lambda handler: (200, []))
        config = before._polling(self, hub)
        context = _orm(config)
        for _ in range(3):
            context.build_sync()
        self.assertEqual(len(hub.contexts), 1)
        for source in ('featurehub', 'chago'):
            class Empty(_Own):
                async def context_change(self, header, attributes=None):
                    self.told.append(header)
                    self.repository.receiver_for_context(header)
                    self.repository.notify('features', [], source)
            config, _, _ = _config(self, Empty, key=SERVER_KEY)
            context = _orm(config)
            for _ in range(3):
                context.build_sync()
            self.assertEqual(config.get_or_create_edge_service().told, [_header('free')], source)
            self.assertEqual(config.repository().readiness, Readiness.Ready)


class OtherSdksTest(afresh._ShortIntervals):
    # a listener changes the user's own plan once the polling interval has passed
    def test_a_listener_changes_the_plan(self):
        for passive in (False, True):
            with self.subTest(passive=passive):
                hub = before._Hub(self)
                config = before._polling(self, hub, interval=0.02, passive=passive)
                context, read = _orm(config), []

                def listener(readiness):
                    if readiness == Readiness.Ready and not read:
                        read.append(None)
                        time.sleep(0.1)
                        context.attribute_values('plan', 'paid').build_sync()
                        read[0] = context.feature('ling-orm').get_string
                config.repository().register_readiness_listener(listener)
                context.build_sync()
                self.assertTrue(afresh._until(lambda: read and read[0] is not None))
                self.assertEqual(read, [_header('paid')])
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                self.assertEqual(config.repository().readiness, Readiness.Ready)

    # a feature was renamed, and another took its old key. the store still has the first under that key
    def test_an_old_copy_under_a_reused_key(self):
        for taken, full, version in itertools.product((True, False), ('first', 'last', None), (1, 2)):
            with self.subTest(taken=taken, full=full, version=version):  # FeatureHub may not give it a new one
                repository = FeatureHubRepository()
                repository.notify('features', [_f('old', key='tofu')])
                now = [_f('renamed', version=version, key='juad')] + ([_f('new', fid='2', key='tofu')] if taken else [])
                repository.notify('features', now)
                old = _f('old', key='tofu')
                if full:
                    others = [f for f in now if f['id'] == '2']
                    stored = [old] + others if full == 'first' else others + [old]
                    repository.notify_stored_features(stored, SOURCE_REDIS_STORE, lambda: False)
                else:
                    repository.notify('feature', old, SOURCE_REDIS_STORE)
                self.assertEqual(repository.feature('juad').get_string, 'renamed')
                self.assertEqual(repository.feature('tofu').get_string, 'new' if taken else None)

    # told that readiness is Stale as the user's plan is changing, a listener changes it again there and then
    def test_the_plan_changes_again_as_it_is_told(self):
        for source, same_object in itertools.product(('polling', 'passive', 'own', 'own, later'), (True, False)):
            with self.subTest(source=source, same_object=same_object):
                if source.startswith('own'):
                    class Own(_Own):
                        async def context_change(self, header, attributes=None):
                            if source == 'own':
                                return await super().context_change(header, attributes)
                            self.told.append(header)
                            receiver = self.repository.receiver_for_context(header)
                            threading.Timer(0.05, receiver.notify, ('features', [_f(header)])).start()
                    config, _, _ = _config(self, Own, key=SERVER_KEY)
                    asked = config.get_or_create_edge_service().told
                else:
                    hub = before._Hub(self)
                    config = before._polling(self, hub, interval=30, passive=source == 'passive')
                    asked = hub.contexts
                context, changed = _orm(config).build_sync(), []
                self.assertTrue(afresh._until(lambda: config.repository().readiness == Readiness.Ready))

                def listener(readiness):
                    if readiness == Readiness.Stale and not changed:
                        changed.append(1)
                        again = context if same_object else _orm(config)
                        again.attribute_values('plan', 'enterprise').build_sync()
                        changed.append(2)
                config.repository().register_readiness_listener(listener)
                values = []
                config.repository().register_feature_listener('ling-orm', lambda f: values.append(f.get_string))
                context.attribute_values('plan', 'paid').build_sync()
                newest = _header('enterprise')
                self.assertTrue(afresh._until(lambda: len(changed) == 2))
                self.assertTrue(afresh._until(lambda: context._repository.feature('ling-orm').get_string == newest, 2))
                time.sleep(0.15)
                self.assertEqual(context._repository.feature('ling-orm').get_string, newest)
                self.assertEqual(config.repository().readiness, Readiness.Ready)
                self.assertEqual(asked[-1], newest)
                if source.startswith('own'):
                    self.assertEqual(asked, [_header('free'), newest])
                self.assertEqual(values[-1:], [newest])
                self.assertNotIn(_header('paid'), values)

    # it builds the same context instead: that is asked for once
    def test_the_same_plan_as_it_is_told(self):
        config, _, _ = _config(self, _Own, key=SERVER_KEY)
        context, built = _orm(config).build_sync(), []

        def listener(readiness):
            if readiness == Readiness.Stale and not built:
                built.append(1)
                context.build_sync()
        config.repository().register_readiness_listener(listener)
        context.attribute_values('plan', 'paid').build_sync()
        self.assertEqual(built, [1])
        self.assertEqual(config.get_or_create_edge_service().told, [_header('free'), _header('paid')])
        self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))

    def test_initialised_again(self):
        for passive in (False, True):
            hub = before._Hub(self)
            config = before._polling(self, hub, CLIENT_KEY, passive=passive)
            for requests in (1, 2, 3):
                asyncio.run(config.init())
                self.assertEqual(len(hub.contexts), requests, passive)

    # only the newest stays open
    def test_a_listener_replaces_it_several_times(self):
        for as_made in (False, True):
            with self.subTest(as_made=as_made):
                made = []

                def make(repository):
                    edge = _Own(repository)
                    made.append(edge)
                    if as_made and len(made) == 1:
                        repository.notify('failed', None)
                    return edge
                config, provider, _ = _config(self, make)

                def listener():
                    if len(made) == 1:
                        for _ in range(3):
                            config.edge_service_provider(provider)
                            config.get_or_create_edge_service()
                config.repository().register_connection_failed_listener(listener)
                config.get_or_create_edge_service()
                if not as_made:
                    config.repository().notify('failed', None)
                self.assertTrue(afresh._until(lambda: len(made) == 4))
                self.assertTrue(afresh._until(lambda: [e.closed for e in made] == [1, 1, 1, 0]),
                                [e.closed for e in made])
                self.assertIs(config.get_or_create_edge_service(), made[-1])
                self.assertFalse(config.repository().connection_failed)

    # what "tell nobody yet" is kept for is one repository
    def test_two_repositories(self):
        told, others = [], []
        other = FeatureHubRepository()
        other.register_connection_failed_listener(lambda: others.append(1))

        def make(repository):
            other.notify('failed', None)
            told.append(list(others))
            return _Own(repository)
        config, _, _ = _config(self, make)
        config.get_or_create_edge_service()
        self.assertEqual((told, others), ([[1]], [1]))


class GivenUpLockTest(stores._Store):
    # a write that carries a lock is given up. this process keeps the lock, whatever another one stores
    def test_a_refresh_keeps_it(self):
        for full in (False, True):
            with self.subTest(full=full):
                stores._Store.setUp(self)
                store = self._attach()
                self._notify(store, 'features', [stores.LING, stores.ORM])
                locked = dict(stores.LING, l=True, version=2)
                with self._failing(), self.assertLogs('featurehub_sdk', level='ERROR'):
                    self._notify(store, 'features' if full else 'feature', [locked, stores.ORM] if full else locked)
                self._others_write(stores.LING, stores.ORM, stores.TOFU)
                store.refresh()
                self.assertTrue(self.repo.feature('ling').locked)
                self.assertTrue(self.repo.feature('tofu').exists)

    # the store has never had anything, so the next refresh writes it, the lock included
    def test_it_is_written_at_the_next_refresh(self):
        for version in (1, 2):
            with self.subTest(version=version):
                stores._Store.setUp(self)
                store = self._attach()
                with self._failing(), self.assertLogs('featurehub_sdk', level='ERROR'):
                    self._notify(store, 'features', [stores.LING, stores.ORM])
                    self._notify(store, 'feature', dict(stores.LING, l=True, version=version))
                store.refresh()
                self.assertEqual({f['key']: (f['l'], f['version']) for f in store._read_features()},
                                 {'ling': (True, version), 'orm': (False, 1)})
                self.assertTrue(self.repo.feature('ling').locked)
