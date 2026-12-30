# problems found in the last reviews of PR 28, each with the check that failed before its fix
import asyncio
import json
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test.test_protocol_1_13 import CLIENT_KEY, SERVER_KEY, _f, _header
from featurehub_sdk.test.test_protocol_1_25 import _orm
from featurehub_sdk.test.test_redis_store import FEATURES


# an edge_provider that makes one edge service, and gives it each time
class ReusedEdgeServiceTest(TestCase):
    def _config(self, passive):
        made = []

        def provider(repository, api_keys, edge_url):
            if not made:
                made.append(PollingEdgeService(edge_url, api_keys, repository, 30, passive=passive))
            return made[0]
        self.hub = before._Hub(self)
        config = FeatureHubConfig(self.hub.url, [SERVER_KEY], edge_provider=provider)
        self.addCleanup(config.close)
        return config

    def _check(self, config, context):
        self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        self.assertEqual(self.hub.contexts[-1], _header('paid'))

    def test_the_plan_changes_after_a_restart(self):
        for passive in (True, False):
            with self.subTest(passive=passive):
                config = self._config(passive)
                context = _orm(config).build_sync()
                config.close()
                asyncio.run(config.init(wait_for_ready=5))
                context.attribute_values('plan', 'paid').build_sync()
                self._check(config, context)

    def test_the_plan_changes_while_it_is_closed(self):
        for passive in (True, False):
            with self.subTest(passive=passive):
                config = self._config(passive)
                context = _orm(config).build_sync()
                config.close()
                context.attribute_values('plan', 'paid').build_sync()
                self.assertEqual(self.hub.contexts, [_header('free')])  # it is closed, so it asks for nothing
                asyncio.run(config.init(wait_for_ready=5))
                self._check(config, context)
                self.assertEqual(self.hub.contexts, [_header('free'), _header('paid')])

    def test_streaming(self):
        made = []

        def provider(repository, api_keys, edge_url):
            if not made:
                made.append(StreamingEdgeClient(edge_url, api_keys, repository))
            return made[0]
        hub = before._Hub(self, lambda handler: (
            200, b'event: features\ndata: ' + json.dumps([_f(version=len(hub.contexts))]).encode() + b'\n\n'),
            'text/event-stream')
        config = FeatureHubConfig(hub.url, [CLIENT_KEY], edge_provider=provider)
        self.addCleanup(config.close)
        with patch.dict('os.environ', {'FEATUREHUB_SSE_INITIAL_RETRY_DELAY': '30s'}):
            asyncio.run(config.init(wait_for_ready=5))
            config.close()
            asyncio.run(config.init(wait_for_ready=5))
        deadline = time.monotonic() + 2
        while len(hub.contexts) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(hub.contexts), 2)


# the plan changes when polling has already stopped for good: the next connection's features are the new plan's, so they
# replace those held, whatever the versions
class ChangedAfterStoppingTest(TestCase):
    def setUp(self):
        shorter = patch('featurehub_sdk.edge_service.MIN_POLLING_INTERVAL', 0.01)
        shorter.start()
        self.addCleanup(shorter.stop)

    def test_the_next_connections_features_are_used(self):
        for status in (404, 236):
            for how in ('restart', 'mode'):
                with self.subTest(status, how=how):
                    answers = [(200, 5), (status, 5)]

                    def answer(handler, answers=answers):
                        code, version = answers.pop(0) if answers else (200, 4)
                        value = handler.headers.get('x-featurehub')
                        return code, [{'id': 'e', 'features': [_f(value, version=version)]}]
                    hub = before._Hub(self, answer)
                    config = before._polling(self, hub, interval=0.05)
                    context = _orm(config).build_sync()
                    repository = config.repository()
                    deadline = time.monotonic() + 5
                    while not (repository.connection_failed or repository.environment_stale) \
                            and time.monotonic() < deadline:
                        time.sleep(0.01)
                    context.attribute_values('plan', 'paid').build_sync()
                    self.assertEqual(hub.contexts, [_header('free')] * 2)  # it has stopped, so it asks for nothing
                    if how == 'restart':
                        config.close()
                    else:
                        config.use_polling_edge_service(30)
                    asyncio.run(config.init(wait_for_ready=5))
                    self.assertEqual(hub.contexts[2], _header('paid'))
                    self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                    if how == 'restart':
                        self.assertEqual(repository.readiness, Readiness.Ready)


# redis_store.on_update.full_set_with_older: only a newer version that is held is kept, not one that is the same
class SameVersionTest(TestCase):
    setUp, _attach, _notify = before.RedisTest.setUp, before.RedisTest._attach, before.RedisTest._notify
    _others_write = before.RedisTest._others_write

    def test_what_featurehub_sent_last_is_kept(self):
        first = dict(_f('1', version=3), l=False)
        for what, second in (('lock', dict(first, l=True)), ('type', dict(first, type='NUMBER', value=1)),
                             ('strategy', dict(first, strategies=[{'id': 'juad', 'value': '2', 'attributes': []}]))):
            with self.subTest(what):
                SameVersionTest.setUp(self)
                store = self._attach()
                self._notify(store, 'features', [first])
                self._notify(store, 'features', [second])
                stored = json.loads(self.other.get(FEATURES))
                self._others_write(*stored, _f(fid='2', key='uni'))
                store.refresh()

                def ours(features):
                    return [{k: f.get(k) for k in second} for f in features if f['id'] == second['id']]
                self.assertEqual(ours(self.repo.extract_feature_state()), [second])
                self.other.flushall()
                self._notify(store, 'feature', _f(fid='3', key='chago'))  # which writes all of them again
                self.assertEqual(ours(json.loads(self.other.get(FEATURES))), [second])
