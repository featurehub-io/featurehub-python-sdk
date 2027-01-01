# featurehub-sdk-docs feature-store.yaml 1.3.0 redis_store: each test names the conformance check it is for
import asyncio
import json
import threading
import time
from unittest import TestCase
from unittest.mock import patch

import fakeredis
import redis

from featurehub_sdk.feature_snapshot import features_sha
from featurehub_sdk.feature_store import FeatureStoreRefusedError, FeatureStoreTarget, SOURCE_LOCAL_YAML_STORE, SOURCE_REDIS_STORE, \
    FeaturesReceived
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.redis_store import RedisFeatureStore

KEY = 'default/a1b2c3/ling*orm'
FEATURES = 'featurehub_a1b2c3'
SHA = 'featurehub_a1b2c3_sha'


def _f(fid, version=1, value='mango'):
    return {'id': fid, 'key': f'{fid}-key', 'l': False, 'version': version, 'type': 'STRING', 'value': value}


# Redis with something to do once, just before the features are next read, or an outage
class _Redis(fakeredis.FakeRedis):
    before_read = None
    down = False

    def execute_command(self, *args, **options):
        if self.down:
            raise redis.ConnectionError('no juad today')
        if args[0] in ('GET', 'MGET') and FEATURES in args and self.before_read is not None:
            action, self.before_read = self.before_read, None
            action()
        return super().execute_command(*args, **options)

    def pipeline(self, *args, **kwargs):
        if self.down:
            raise redis.ConnectionError('no juad today')
        return super().pipeline(*args, **kwargs)


class RedisStoreConformanceTest(TestCase):
    def setUp(self):
        self.server = fakeredis.FakeServer()
        self.redis = _Redis(server=self.server)
        self.other = fakeredis.FakeRedis(server=self.server)  # another process
        self.repo = FeatureHubRepository()
        self.from_store = []
        self.repo.register_raw_update_listener(
            lambda u: self.from_store.append(self._ids(u.features)) if u.source == SOURCE_REDIS_STORE else None)

    def _attach(self, **kwargs):
        store = RedisFeatureStore(self.redis, **{'backoff': 0, 'retry_update_count': 3, **kwargs})
        self.addCleanup(store.close)
        asyncio.run(store.attach(FeatureStoreTarget(self.repo, 'http://edge/', KEY)))
        return store

    def _others_write(self, *features):
        self.other.set(FEATURES, json.dumps(features))
        self.other.set(SHA, features_sha(features))

    @staticmethod
    def _ids(features):
        return sorted(f"{f['id']}:{f['version']}" for f in features)

    def _stored(self):
        data = self.other.get(FEATURES)
        if data is None:
            return None
        features = json.loads(data)
        self.assertEqual(self.other.get(SHA).decode(), features_sha(features))
        return self._ids(features)

    def _held(self):
        return self._ids(self.repo.extract_feature_state())

    def test_follows_first(self):  # redis-follows-first
        self._others_write(_f('ling', 1, 'old'), _f('tofu'))

        def featurehub_answers():
            self.repo.notify('features', [_f('ling', 2), _f('orm'), _f('fiona')])
            self.repo.notify('feature', _f('orm', 2))
            self.repo.notify('delete_feature', {'id': 'fiona', 'key': 'fiona-key'})
        self.redis.before_read = featurehub_answers
        self._attach().flush()
        self.assertEqual(self.from_store, [])
        self.assertEqual(self._held(), ['ling:2', 'orm:2'])
        self.assertEqual(self._stored(), ['ling:2', 'orm:2'])

    def test_no_lone_feature(self):  # redis-no-lone-feature
        store = self._attach()
        self.repo.notify('feature', _f('ling'))
        store.flush()
        self.assertIsNone(self._stored())
        self.assertIsNone(self.other.get(SHA))
        self.repo.notify('features', [_f('ling'), _f('orm')])
        store.flush()
        for lost in ([FEATURES, SHA], [FEATURES]):  # the sha can outlive its features
            self.other.delete(*lost)
            self.repo.notify('feature', _f('ling', 2))
            store.flush()
            self.assertEqual(self._stored(), ['ling:2', 'orm:1'])

    def test_what_was_loaded_is_the_base_without_a_full_set(self):
        self._others_write(_f('ling'), _f('orm'))
        store = self._attach()
        self.other.flushall()
        self.repo.notify('feature', _f('ling', 2))
        store.flush()
        self.assertEqual(self._stored(), ['ling:2', 'orm:1'])

    def test_what_was_loaded_is_known_and_kept_up_to_date(self):
        self._others_write(_f('ling'), _f('orm'))
        store = self._attach()
        self.redis.down = True
        with self.assertLogs('featurehub_sdk', level='ERROR'):
            self.repo.notify('feature', _f('ling', 2))
            store.flush()
        self.redis.down = False
        self.other.flushall()
        self.repo.notify('feature', _f('orm', 2))
        store.flush()
        self.assertEqual(self._stored(), ['ling:2', 'orm:2'])

    def test_a_deletion_writes_what_redis_lost(self):
        store = self._attach()
        self.repo.notify('features', [_f('ling'), _f('orm')])
        store.flush()
        self.other.flushall()
        self.repo.notify('delete_feature', {'id': 'ling', 'key': 'ling-key'})
        store.flush()
        self.assertEqual(self._stored(), ['orm:1'])

    def test_refresh_only_reads(self):  # redis-refresh-only-reads
        store = self._attach()
        self.repo.notify('features', [_f('ling')])
        store.flush()
        self.other.flushall()
        store.refresh()
        self.assertEqual(self.other.keys(), [])
        self.assertEqual(self._held(), ['ling:1'])
        self.repo.notify('features', [_f('ling')])
        store.flush()
        self.assertEqual(self._stored(), ['ling:1'])

    def test_only_featurehubs_features(self):  # redis-featurehub-only
        store = self._attach()
        self.repo.notify('features', [_f('ling')], SOURCE_LOCAL_YAML_STORE)
        store.flush()
        self.assertEqual(self.other.keys(), [])

    def test_unreachable(self):  # redis-unreachable
        self.redis.down = True
        with self.assertLogs('featurehub_sdk', level='ERROR'):
            store = self._attach()
        self.assertFalse(store.connected)
        with self.assertLogs('featurehub_sdk', level='ERROR'):
            self.repo.notify('features', [_f('ling')])
            store.flush()
        self.assertEqual(self._held(), ['ling:1'])
        self.redis.down = False
        store.refresh()  # the first read that succeeds does what attaching would have (store-late-first-read)
        self.assertTrue(store.connected)
        self.assertEqual(self._stored(), ['ling:1'])
        self.repo.notify('feature', _f('ling', 2))
        store.flush()
        self.assertEqual(self._stored(), ['ling:2'])

    def test_undelivered_by_a_write(self):  # redis-undelivered
        store = self._attach()
        self.repo.notify('features', [_f('ling'), _f('orm')])
        store.flush()
        self._others_write(_f('ling', 5), _f('orm'))
        self.repo.notify('feature', _f('orm', 2))
        store.flush()
        self.assertEqual(self._held(), ['ling:1', 'orm:2'])
        store.refresh()
        store.refresh()
        self.assertEqual(self._held(), ['ling:5', 'orm:2'])
        self.assertEqual(self.from_store, [['ling:5', 'orm:2']])

    def test_undelivered_at_the_start(self):  # redis-undelivered
        self._others_write(_f('ling', 5))
        self.redis.before_read = lambda: self.repo.notify('features', [_f('ling', 1)])
        store = self._attach()
        store.flush()
        self.assertEqual(self._held(), ['ling:1'])
        store.refresh()
        store.refresh()
        self.assertEqual(self._held(), ['ling:5'])
        self.assertEqual(self.from_store, [['ling:5']])

    def test_refresh_keeps_an_update_waiting_to_be_written(self):  # redis-refresh-keeps-newer
        store = self._attach()
        self.repo.notify('features', [_f('ling')])
        store.flush()
        self._others_write(_f('ling'), _f('tofu'))
        self.redis.before_read = lambda: self.repo.notify('feature', _f('orm'))
        store.refresh()
        self.assertIn('orm:1', self._held())
        store.flush()
        self.assertEqual(self._stored(), ['ling:1', 'orm:1', 'tofu:1'])
        store.refresh()
        self.assertEqual(self._held(), ['ling:1', 'orm:1', 'tofu:1'])

    # applied to the repository, but its listeners (this store is one) not told yet
    def test_refresh_keeps_an_update_the_store_has_not_been_told_of(self):  # redis-refresh-keeps-newer
        applied, carry_on = threading.Event(), threading.Event()

        def slow(update):
            if not isinstance(update, FeaturesReceived):
                applied.set()
                carry_on.wait(5)
        self.repo.register_raw_update_listener(slow)  # told before the store
        store = self._attach()
        self.repo.notify('features', [_f('ling')])
        store.flush()
        self._others_write(_f('ling'), _f('tofu'))
        featurehub = threading.Thread(target=self.repo.notify, args=('feature', _f('orm')))
        featurehub.start()
        self.assertTrue(applied.wait(5))
        store.refresh()
        self.assertIn('orm:1', self._held())  # tofu has come too if orm has been written by now
        carry_on.set()
        featurehub.join()
        store.flush()
        store.refresh()
        self.assertEqual(self._held(), ['ling:1', 'orm:1', 'tofu:1'])

    def test_refresh_keeps_what_could_not_be_written(self):  # redis-refresh-keeps-newer
        store = self._attach()
        self.repo.notify('features', [_f('ling'), _f('fiona')])
        store.flush()
        self.redis.down = True
        with self.assertLogs('featurehub_sdk', level='ERROR'):
            self.repo.notify('feature', _f('orm'))
            self.repo.notify('delete_feature', {'id': 'fiona', 'key': 'fiona-key'})
            store.flush()
        self.redis.down = False
        self._others_write(_f('ling', 2), _f('fiona'))
        store.refresh()
        self.assertEqual(self._held(), ['ling:2', 'orm:1'])

    # sets up ling and orm, then sends update while Redis is down, so its write is given up
    def _give_up(self, *update):
        store = self._attach()
        self.repo.notify('features', [_f('ling'), _f('orm')])
        store.flush()
        self.redis.down = True
        with self.assertLogs('featurehub_sdk', level='ERROR'):
            self.repo.notify(*update)
            store.flush()
        self.redis.down = False
        return store

    def test_a_removal_given_up(self):  # redis-removal-given-up
        for update in (('delete_feature', {'id': 'orm', 'key': 'orm-key'}), ('delete_feature', {'key': 'orm-key'}),
                       ('features', [_f('ling')])):
            with self.subTest(update):
                self.other.flushall()
                self.repo = FeatureHubRepository()
                store = self._give_up(*update)
                self._others_write(_f('ling', 2), _f('orm'))
                store.refresh()
                self.assertEqual(self._held(), ['ling:2'])
                self.assertEqual(self._stored(), ['ling:2', 'orm:1'])  # a refresh only reads
                self.repo.notify('feature', _f('fiona'))
                store.flush()
                self.assertEqual(self._stored(), ['fiona:1', 'ling:2'])
                self._others_write(_f('ling', 2), _f('fiona'), _f('orm'))  # forgotten, after a write that succeeds
                store.refresh()
                self.assertIn('orm:1', self._held())

    def test_a_removal_given_up_keeps_a_newer_copy(self):  # redis-removal-given-up
        store = self._give_up('delete_feature', {'id': 'orm', 'key': 'orm-key'})
        self._others_write(_f('ling'), _f('orm', 2))
        store.refresh()
        self.assertEqual(self._held(), ['ling:1', 'orm:2'])
        self.repo.notify('feature', _f('fiona'))
        store.flush()
        self.assertEqual(self._stored(), ['fiona:1', 'ling:1', 'orm:2'])

    def test_a_removal_given_up_is_forgotten_when_featurehub_sends_it_again(self):  # redis-removal-given-up
        for update in (('feature', _f('orm')), ('features', [_f('ling'), _f('orm')])):
            with self.subTest(update):
                self.other.flushall()
                self.repo = FeatureHubRepository()
                store = self._give_up('delete_feature', {'id': 'orm', 'key': 'orm-key'})
                self.repo.notify(*update)
                store.flush()
                self.assertEqual(self._stored(), ['ling:1', 'orm:1'])

    def test_a_removal_given_up_is_forgotten_even_if_sending_it_again_is_given_up(self):  # redis-removal-given-up
        store = self._give_up('delete_feature', {'id': 'orm', 'key': 'orm-key'})
        self.redis.down = True
        with self.assertLogs('featurehub_sdk', level='ERROR'):
            self.repo.notify('feature', _f('orm'))
            store.flush()
        self.redis.down = False
        self.repo.notify('feature', _f('fiona'))
        store.flush()
        self.assertEqual(self._stored(), ['fiona:1', 'ling:1', 'orm:1'])

    # the version last seen is the one the write found, if another process had stored a newer one
    def test_a_removal_given_up_of_a_version_only_the_write_saw(self):  # redis-removal-given-up
        for update in (('delete_feature', {'id': 'orm', 'key': 'orm-key'}), ('features', [_f('ling')])):
            with self.subTest(update):
                self.other.flushall()
                self.repo = FeatureHubRepository()
                store = self._attach(retry_update_count=1)
                self.repo.notify('features', [_f('ling'), _f('orm')])
                store.flush()
                self._others_write(_f('ling'), _f('orm', 2))
                read = store._read_features

                def lose_the_race(client=None):
                    features = read(client)
                    self._others_write(_f('ling', 2), _f('orm', 2))
                    return features
                with patch.object(store, '_read_features', lose_the_race), \
                        self.assertLogs('featurehub_sdk', level='ERROR'):
                    self.repo.notify(*update)
                    store.flush()
                store.refresh()
                self.assertEqual(self._held(), ['ling:2'])
                self.assertEqual(self._stored(), ['ling:2', 'orm:2'])
                self.repo.notify('feature', _f('fiona'))
                store.flush()
                self.assertEqual(self._stored(), ['fiona:1', 'ling:2'])

    # the version last seen is FeatureHub's, if that never reached Redis
    def test_a_removal_given_up_after_an_update_given_up(self):  # redis-removal-given-up
        for update in (('delete_feature', {'id': 'orm', 'key': 'orm-key'}), ('features', [_f('ling')])):
            with self.subTest(update):
                self.other.flushall()
                self.repo = FeatureHubRepository()
                store = self._give_up('feature', _f('orm', 3))
                self.redis.down = True
                with self.assertLogs('featurehub_sdk', level='ERROR'):
                    self.repo.notify(*update)
                    store.flush()
                self.redis.down = False
                self._others_write(_f('ling', 2), _f('orm', 3))
                store.refresh()
                self.assertEqual(self._held(), ['ling:2'])

    def test_a_single_update_first(self):  # redis-single-update-first
        self._others_write(_f('ling'), _f('orm'))
        removed = []
        self.repo.register_feature_listener('fiona-key', lambda f: None if f.exists else removed.append(f.key))
        self.redis.before_read = lambda: self.repo.notify('feature', _f('fiona'))
        self._attach()
        self.assertTrue(self.repo.is_ready())
        self.assertEqual(self._held(), ['fiona:1', 'ling:1', 'orm:1'])
        self.assertEqual(self._stored(), ['fiona:1', 'ling:1', 'orm:1'])
        self.assertEqual(removed, [])

    def test_a_single_update_first_while_its_listeners_are_still_being_told(self):  # redis-single-update-first
        self._others_write(_f('ling'))
        told, carry_on = threading.Event(), threading.Event()

        def slow(update):
            told.set()
            carry_on.wait(5)
        self.repo.register_raw_update_listener(slow)  # told before the store
        featurehub = threading.Thread(target=self.repo.notify, args=('feature', _f('fiona')))

        def featurehub_answers():
            featurehub.start()
            told.wait(5)
        self.redis.before_read = featurehub_answers
        self._attach()
        # the store knows of it, so what Redis has doesn't wait for a listener of the application's
        self.assertTrue(told.is_set() and not carry_on.is_set())
        self.assertEqual(self._held(), ['fiona:1', 'ling:1'])
        carry_on.set()
        featurehub.join()
        deadline = time.monotonic() + 5
        while not self.repo.is_ready() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self._held(), ['fiona:1', 'ling:1'])

    def test_refresh_records_what_is_stored(self):  # redis-refresh-records-stored
        store = self._attach()
        self.repo.notify('features', [_f('ling')])
        store.flush()
        self._others_write(_f('ling'), _f('tofu'))
        self.redis.before_read = lambda: self.repo.notify('features', [_f('ling'), _f('orm')])
        store.refresh()
        store.flush()
        self.assertEqual(self._stored(), ['ling:1', 'orm:1'])

    def test_a_write_is_tried_again_after_losing_the_connection(self):
        store = self._attach()
        write, failures = store._write_once, [redis.ConnectionError('gone'), redis.WatchError()]

        def flaky(*args):
            if failures:
                raise failures.pop()
            write(*args)
        with patch.object(store, '_write_once', flaky):
            self.repo.notify('features', [_f('ling')])
            store.flush()
        self.assertEqual(self._stored(), ['ling:1'])

    def test_an_invalid_feature_does_not_stop_the_rest(self):
        store = self._attach()
        self.repo.notify('features', [_f('ling'), {'id': 'uni', 'key': 'uni'}, {**_f('orm'), 'version': None}])
        store.flush()
        self.assertEqual(self._stored(), ['ling:1'])

    def test_close(self):
        store = self._attach(backoff=30)
        self.redis.down = True
        with self.assertLogs('featurehub_sdk', level='ERROR'):
            self.repo.notify('features', [_f('ling')])
            started = time.monotonic()
            thread = store._thread
            store.close()
            store.close()
        self.assertLess(time.monotonic() - started, 4)
        self.assertFalse(thread.is_alive())
        self.assertFalse(store.connected)
        self.redis.down = False
        self.repo.notify('features', [_f('ling')])
        self.assertEqual(self.other.keys(), [])
        self.assertTrue(self.redis.ping())  # a client given to it stays usable
        with self.assertRaises(FeatureStoreRefusedError):
            asyncio.run(store.attach(FeatureStoreTarget(self.repo, 'http://edge/', KEY)))

    def test_a_listener_told_of_a_refresh_can_close_the_store(self):
        store = self._attach(refresh_interval=0.05)
        closed = threading.Event()

        def close(update):
            store.close()
            closed.set()
        self.repo.register_raw_update_listener(close)
        self._others_write(_f('ling'))
        self.assertTrue(closed.wait(5))
