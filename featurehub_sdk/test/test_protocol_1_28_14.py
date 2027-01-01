# featurehub-protocol.yaml 1.28.14 and feature-store.yaml 1.14.5: each test names the conformance check it is for
import asyncio
import itertools
from unittest import TestCase

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_snapshot import features_sha
from featurehub_sdk.feature_store import SOURCE_REDIS_STORE
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.test import test_protocol_1_22 as before  # not its test cases, or they would run again
from featurehub_sdk.test import test_protocol_1_28_6 as afresh
from featurehub_sdk.test import test_protocol_1_28_9 as stores
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm
from featurehub_sdk.test.test_protocol_1_28_10 import _config, _Own

OWN_STORE = 'fwend-cache-store'
STORES = (SOURCE_REDIS_STORE, OWN_STORE)


class RenamedFeatureStoreTest(TestCase):  # renamed-feature-store
    @staticmethod
    def _values(repository):
        return {f['key']: (f['id'], f['version'], f['value']) for f in repository.extract_feature_state()}

    # the store has another feature under the key that one was renamed to
    def test_the_renamed_one_keeps_its_key(self):
        for source, held, other, first in itertools.product(STORES, (1, 2), (1, 5), (True, False)):
            with self.subTest(source=source, held=held, other=other, first=first):
                repository = FeatureHubRepository()
                repository.notify('features', [_f('kwong', version=held, key='juad')])
                stored = [_f('old', key='tofu'), _f('deleted', fid='2', key='juad', version=other)]
                repository.notify('features', stored if first else stored[::-1], source)
                self.assertEqual(self._values(repository), {'juad': ('1', held, 'kwong')})

    def test_a_key_held_twice(self):
        for source, first in itertools.product(STORES, (True, False)):
            with self.subTest(source=source, first=first):
                repository = FeatureHubRepository()
                repository.notify('features', [_f('one', key='ling'), _f('two', fid='2', key='orm')])
                stored = [_f('newer', key='ling', version=2), _f('old', fid='2', key='ling')]
                repository.notify('features', stored if first else stored[::-1], source)
                self.assertEqual(self._values(repository), {'ling': ('1', 2, 'newer'), 'orm': ('2', 1, 'two')})

    # 3 features held, and every set a store can have of them, up to the versions held
    def test_every_arrangement(self):
        keys, held = ('ling', 'orm', 'tofu', 'juad'), {'1': 2, '2': 1, '3': 2}
        features = [_f(f'kwong {i}', fid=i, key=k, version=v) for (i, v), k in zip(held.items(), keys)]
        repository, told = FeatureHubRepository(), []
        repository.notify('features', features)
        repository.register_features_changed_listener(told.append)
        expected = self._values(repository)
        copies = [[f if (k, v) == (f['key'], f['version']) else dict(f, key=k, version=v, value='old')
                   for k in keys for v in range(1, f['version'] + 1)] for f in features]
        wrong = []
        for source in STORES:
            for chosen in itertools.product(*copies):
                for order in itertools.permutations(chosen):
                    repository.notify('features', [dict(f) for f in order], source)
                    if self._values(repository) != expected or told:
                        wrong.append([(f['id'], f['key'], f['version']) for f in order])
                        repository = FeatureHubRepository()
                        repository.notify('features', features)
                        repository.register_features_changed_listener(told.append)
                        told.clear()
        self.assertEqual((len(wrong), wrong[:3]), (0, []))


class ZeroIntervalTest(TestCase):  # polling-zero-interval
    # the first request fails: initialising again makes one more. so does each time after that, as the README says
    # (providers.context_change.single_context.one_user_enforced.already_running), and reading a flag makes none
    def test_initialised_again(self):
        for passive, snapshots, closes in itertools.product((False, True), (False, True), (False, True)):
            with self.subTest(passive=passive, snapshots=snapshots, closes=closes):
                statuses, features = [503], [_f()]
                hub = before._Hub(self, lambda handler: (
                    statuses.pop() if statuses else 200,
                    {'features': features, 'sha': features_sha(features)} if snapshots else
                    [{'id': 'e', 'features': features}]))
                if snapshots:
                    config = FeatureHubConfig(features_url=hub.url)
                    self.addCleanup(config.close)
                    config.use_polling_edge_service(0, passive=passive)
                else:
                    config = before._polling(self, hub, CLIENT_KEY, passive=passive)
                asyncio.run(config.init())
                for _ in range(3):
                    asyncio.run(config.new_context().build())
                    config.new_context().feature('ling-orm')
                first = len(hub.contexts)
                for more in (1, 2, 3):
                    asyncio.run(config.init())
                    self.assertEqual(config.new_context().feature('ling-orm').get_string, 'kwong')
                    self.assertEqual(len(hub.contexts), first + more)
                if closes:  # it is a new connection then
                    config.close()
                    asyncio.run(config.init())
                    self.assertEqual(len(hub.contexts), first + 4)


class AnsweredTest(TestCase):  # transport-context-again
    # an application's own connection brings a full set, and then raises
    def test_a_full_set_and_then_an_error(self):
        for source, asked in (('featurehub', 1), ('chago', 1), (OWN_STORE, 2), (None, 2)):
            for replaced in (False, True):
                with self.subTest(source=source, replaced=replaced):
                    made = []

                    class Own(_Own):
                        def __init__(self, repository):
                            super().__init__(repository)
                            made.append(self)

                        async def context_change(self, header, attributes=None):
                            if replaced and self is made[0]:
                                return await super().context_change(header, attributes)
                            self.told.append(header)
                            self.repository.receiver_for_context(header)
                            if source is not None:
                                self.repository.notify('features', [_f(header)], source)
                            if len(self.told) == 1:
                                raise OSError('no juad today')
                    config, provider, _ = _config(self, Own, key=SERVER_KEY)
                    context = _orm(config)
                    if replaced:
                        context.build_sync()
                        config.edge_service_provider(provider)
                    with self.assertRaises(OSError):
                        context.build_sync()
                    for _ in range(3):
                        context.build_sync() if source is not None or len(made[-1].told) < 2 else None
                    self.assertEqual(len(made[-1].told), asked)


class ChangedByAListenerTest(TestCase):  # context-changed-by-a-listener
    # a snapshot of the application's own server, which is sent the context
    def test_snapshots(self):
        plans = []

        def answer(handler):
            plan = next(p for p in ('gold', 'paid', 'free') if p in handler.path)
            plans.append(plan)
            features = [_f(plan)]
            return 200, {'features': features, 'sha': features_sha(features)}
        for passive in (False, True):
            with self.subTest(passive=passive):
                plans.clear()
                config = FeatureHubConfig(features_url=before._Hub(self, answer).url, send_context=True)
                self.addCleanup(config.close)
                config.use_polling_edge_service(30, passive=passive)
                self._change(config, lambda: plans[-1])

    def _change(self, config, last):
        context, done = _orm(config).build_sync(), []
        self.assertEqual(context.feature('ling-orm').get_string, 'free')
        values = []
        config.repository().register_feature_listener('ling-orm', lambda f: values.append(f.get_string))

        def listener(readiness):
            if readiness == Readiness.Stale and not done:
                done.append(1)
                context.attribute_values('plan', 'gold').build_sync()
                done.append(2)
        config.repository().register_readiness_listener(listener)
        context.attribute_values('plan', 'paid').build_sync()
        self.assertTrue(afresh._until(lambda: len(done) == 2 and values and values[-1] == 'gold'))
        self.assertEqual((values, last()), (['gold'], 'gold'))
        self.assertEqual(context.feature('ling-orm').get_string, 'gold')

    # it is told of something as the connection for paid is made
    def test_as_the_connection_is_made(self):
        for event in ('connection_failed', 'environment_stale'):
            with self.subTest(event):
                made, done = [], []

                def make(repository):
                    made.append(_Own(repository))
                    if len(made) == 2:
                        if event == 'connection_failed':
                            repository.notify('failed', None)
                        else:
                            repository.mark_environment_stale()
                    return made[-1]
                config, provider, _ = _config(self, make, key=SERVER_KEY)
                context = _orm(config).build_sync()

                def listener():
                    context.attribute_values('plan', 'gold').build_sync()
                    done.append(1)
                getattr(config.repository(), f'register_{event}_listener')(listener)
                config.edge_service_provider(provider)
                context.attribute_values('plan', 'paid').build_sync()
                self.assertTrue(afresh._until(lambda: done))
                self.assertEqual(made[1].told[-1], _header('gold'))
                self.assertEqual(context.feature('ling-orm').get_string, _header('gold'))
                self.assertNotIn(_header('paid'), made[1].told[1:])


class OwnStoreTest(stores._Store):  # own-store-is-a-store
    def test_the_redis_store_does_not_take_it_for_featurehubs(self):
        for source, stored in ((OWN_STORE, []), ('fwend-cache', ['1:1:ling'])):
            for full_first in (True, False):
                with self.subTest(source=source, full_first=full_first):
                    stores._Store.setUp(self)
                    store = self._attach()
                    self.repo.notify('features', [stores.LING], source)
                    if not full_first:
                        self.repo.notify('feature', dict(stores.LING, version=2), source)
                        stored = [s.replace(':1:', ':2:') for s in stored]
                    store.flush()
                    self.assertEqual(self._stored(), stored)

    def test_featurehub_has_not_answered(self):
        statuses = [503]
        hub = before._Hub(self, lambda handler: (statuses.pop() if statuses else 200, [{'id': 'e', 'features': [_f(
            handler.headers.get('x-featurehub'))]}]))
        config = before._polling(self, hub)
        context = _orm(config)
        config.repository().notify('features', [_f('stored')], OWN_STORE)
        for requests in (1, 2, 2):
            context.build_sync()
            self.assertEqual(len(hub.contexts), requests)
        self.assertEqual(context.feature('ling-orm').get_string, _header('free'))
