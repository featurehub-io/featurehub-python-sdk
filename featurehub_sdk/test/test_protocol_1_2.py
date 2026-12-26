# featurehub-sdk-docs: featurehub-protocol.yaml 1.2.0, feature-snapshot-protocol.yaml 2.0.0, rollout-strategies.yaml 1.2.0
# (fhubWhenActive and the snapshot ETag's clock part, withdrawn in 1.3.0 / 2.1.0, are in test_protocol_1_4.py)
import datetime
import os
import unittest
from unittest import TestCase
from unittest.mock import MagicMock, patch

import urllib3

from featurehub_sdk.client_context import Readiness, RolloutStrategyAttribute
from featurehub_sdk.feature_snapshot import snapshot_sha
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.streaming_edge_service import _StreamingThread


F12 = [{'id': 'f1', 'version': 2}, {'id': 'f2', 'version': 1}]


class SnapshotShaTest(TestCase):
    # feature-snapshot-protocol.yaml encoding.snapshot_sha.test_vectors
    def test_vectors(self):
        for features, header, evaluated, sha in (
                (F12, None, True, '2eb34db18f7d62cee6c8dd3aa234034598a667982b8d9831bee7bba2c4c33852'),
                (F12, None, False, 'e17b012d96433267fa3dc02316845226adbdb7d82bcb69f987617f178be3f482'),
                (F12, 'country=nz', True, '5da6ce2616ad4cb03d94d3308a7557f2805d2de9624a63985ab267e449641876'),
                (F12, 'country=nz,userkey=fred', True,
                 'cb242c4861543ab43fff289ca2bb66b28e379bea6498e139b4f31b76f28e3f25'),
                (F12, 'shop=a%26b%2Cc%20d', True, '24cccad437b2d0f6ec32a627612c0186aed1d5642522c8fcdc2ae607cc2394b4'),
                ([], 'userkey=fred', True, 'fa72395ce672552717d0f1124c506bee7489dfc1b08e0e68c7a13bb19ed3687a'),
                ([], None, True, '47b4f8c61e15e70436a1debf458dfa0a7d6450d96e8ab384e461f47a6addee8d')):
            self.assertEqual(snapshot_sha(features, evaluated, header), sha, (header, evaluated))

    def test_the_repository_maps_the_context_into_the_sha(self):
        repo = FeatureHubRepository()
        repo.notify('features', [{'id': 'f1', 'key': 'ling', 'version': 2, 'type': 'BOOLEAN', 'value': True},
                                 {'id': 'f2', 'key': 'orm', 'version': 1, 'type': 'BOOLEAN', 'value': True}])
        self.assertEqual(repo.feature_snapshot({'userkey': 'fred', 'empty': [], 'gone': None}).sha,
                         '75d6c29325aa18ac5255ca4b4d1513249d2d9dc74c5f494dc893884aa87def88')
        self.assertEqual(repo.feature_snapshot({'city': 'Zürich', 'greeting': 'สวัสดี'}).sha,
                         'c735f8a7f7147bdb607d0c7c84e837fbe5b586150a05a2bd24b84e715e4a7936')


class DateTimeWireValueTest(TestCase):
    # featurehub-protocol.yaml date-time-wire-value
    def test_date_times_are_sent_to_the_second(self):
        from featurehub_sdk.client_context import wire_value
        self.assertEqual(wire_value(datetime.datetime(2026, 11, 17, 2, 47, 28, 456000,
                                                      tzinfo=datetime.timezone.utc)), '2026-11-17T02:47:28Z')
        self.assertEqual(wire_value(datetime.datetime(2026, 11, 17, 2, 47, 28)), '2026-11-17T02:47:28Z')


class DateTimeUtcTest(TestCase):
    # rollout-strategies.yaml matchers.utc_vectors, in a time zone other than UTC
    def test_utc_vectors(self):
        from featurehub_sdk.strategy_matchers import MatcherRegistry
        registry = MatcherRegistry()

        def match(field_type, conditional, values, supplied):
            attr = RolloutStrategyAttribute({'type': field_type, 'conditional': conditional, 'values': values,
                                             'fieldName': 'f'})
            return registry.find_matcher(attr).match(supplied, attr)

        with patch.dict(os.environ, {'TZ': 'Pacific/Auckland'}):
            import time
            if hasattr(time, 'tzset'):
                time.tzset()
            try:
                self.assertTrue(match('DATETIME', 'EQUALS', ["2021-05-05T10:00:00Z"], "2021-05-05T10:00:00"))
                self.assertTrue(match('DATETIME', 'EQUALS', ["2021-05-05T10:00:00"], "2021-05-05T10:00:00Z"))
                self.assertTrue(match('DATETIME', 'GREATER', ["2021-05-05T10:00:00Z"], "2021-05-05T10:00:01.5"))
                self.assertTrue(match('DATE', 'EQUALS', ["2020-06-15"], "2020-06-15T23:30:00"))
                self.assertFalse(match('DATETIME', 'EQUALS', ["2021-05-05T10:00:00Z"], "2021-05-05 10:00:00Z"))
                self.assertFalse(match('DATE', 'EQUALS', ["2020-06-15"], 1592179200000))
            finally:
                os.environ.pop('TZ', None)
                if hasattr(time, 'tzset'):
                    time.tzset()


class RepositoryEventsTest(TestCase):
    def _feature(self, version=1, value='mango', locked=False):
        return {'id': 'f1', 'key': 'kwong-pastry', 'l': locked, 'version': version, 'type': 'STRING', 'value': value}

    # featurehub-protocol.yaml repository.notifications.feature_changes and readiness-broadcast
    def test_feature_changes_have_their_own_event(self):
        repo = FeatureHubRepository()
        feature_calls, changed = [], []
        repo.register_feature_listener('kwong-pastry', lambda f: feature_calls.append(f.get_string))
        repo.register_features_changed_listener(changed.append)
        repo.notify('features', [self._feature()])
        self.assertEqual((feature_calls, changed), (['mango'], []))  # the first full set: readiness tells it
        repo.notify('features', [self._feature()])  # nothing changed
        self.assertEqual((feature_calls, changed), (['mango'], []))
        repo.notify('features', [self._feature(2, 'mango')])  # a new version, same value
        self.assertEqual((feature_calls, changed), (['mango'], [['kwong-pastry']]))
        repo.notify('feature', self._feature(3, 'durian'))
        repo.notify('feature', self._feature(3, 'durian', locked=None))  # l null is false: no change
        repo.notify('delete_feature', {'id': 'f1', 'key': 'kwong-pastry'})
        self.assertEqual(feature_calls, ['mango', 'durian', None])
        self.assertEqual(changed, [['kwong-pastry']] * 3)

    # featurehub-protocol.yaml connection-events: readiness first
    def test_connection_events_come_after_readiness(self):
        for stop in ('failed', 'stale'):
            repo = FeatureHubRepository()
            repo.notify('features', [self._feature()])
            order = []
            repo.register_readiness_listener(lambda r: order.append(r))
            repo.register_connection_failed_listener(lambda: order.append('failed'))
            repo.register_environment_stale_listener(lambda: order.append('stale'))
            if stop == 'failed':
                repo.notify('failed', None)
            else:
                repo.mark_environment_stale()
            self.assertEqual(order, [Readiness.Ready, Readiness.Stale, stop])

    def test_the_config_exposes_the_connection_events(self):
        from featurehub_sdk.featurehub_config import FeatureHubConfig
        config = FeatureHubConfig('http://edge/', ['a/b*c'])
        told = []
        config.register_connection_failed_listener(lambda: told.append('failed'))
        config.repository().notify('failed', None)
        self.assertTrue(config.connection_failed)
        self.assertFalse(config.environment_stale)
        config.register_environment_stale_listener(lambda: told.append('stale'))
        config.repository().mark_environment_stale()
        self.assertEqual(told, ['failed', 'stale'])


class StreamingContentTypeTest(TestCase):
    def test_a_200_with_no_content_type_is_the_stream(self):
        resp = MagicMock()
        resp.headers = urllib3.HTTPHeaderDict({})
        self.assertTrue(_StreamingThread._is_event_stream(resp))
        resp.headers = urllib3.HTTPHeaderDict({'Content-Type': 'text/html'})
        self.assertFalse(_StreamingThread._is_event_stream(resp))

    def test_extra_protocol_headers_are_never_sent_when_streaming(self):
        with patch.dict(os.environ, {}, clear=True):
            thread = _StreamingThread('http://edge/', ['a/b*c'], MagicMock(),
                                      {'last-event-id': '99', 'X-FeatureHub': 'userkey=orm', 'X-Fwend': 'abu'})
        thread._http = MagicMock()
        thread._http.request.side_effect = lambda *a, **k: thread.cancel() or MagicMock(status=500)
        thread.run()
        headers = thread._http.request.call_args.kwargs['headers']
        self.assertEqual(headers['X-Fwend'], 'abu')
        self.assertNotIn('Last-Event-ID', headers)
        self.assertNotIn('x-featurehub', headers)


if __name__ == '__main__':
    unittest.main()
