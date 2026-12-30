import asyncio
import json
import os
import unittest
from unittest import TestCase
from unittest.mock import MagicMock, patch

import urllib3

from featurehub_sdk.client_context import ServerEvalFeatureContext, ClientEvalFeatureContext
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.polling_request import FetchOutcome
from featurehub_sdk.snapshot_request import SnapshotRequest, snapshot_url

FEATURES = [{'id': 'f1', 'key': 'kwong-pastry', 'l': False, 'version': 1, 'type': 'STRING', 'value': 'mango'}]


def _response(status, body=None, etag=None):
    resp = MagicMock(name=f"status-{status}")
    resp.status = status
    resp.headers = urllib3.HTTPHeaderDict({'etag': etag} if etag else {})
    resp.data = json.dumps(body).encode('utf-8') if body is not None else b''
    return resp


class SnapshotUrlTest(TestCase):
    # feature-snapshot-protocol.yaml client.request.example
    def test_example(self):
        self.assertEqual(snapshot_url('https://my.app/api/features?app=web',
                                      {'userkey': ['fred'], 'country': ['nz'], 'tags': ['a', 'b']}),
                         'https://my.app/api/features?app=web&country=nz&tags=a&tags=b&userkey=fred')

    def test_no_context_is_the_url_unchanged(self):
        self.assertEqual(snapshot_url('https://my.app/features', {}), 'https://my.app/features')
        self.assertEqual(snapshot_url('https://my.app/features', None), 'https://my.app/features')

    def test_an_attribute_replaces_a_url_parameter_and_values_are_encoded(self):
        self.assertEqual(snapshot_url('https://my.app/features?userkey=x&app=web', {'userkey': ['omu&co ling']}),
                         'https://my.app/features?app=web&userkey=omu%26co%20ling')


class SnapshotRequestTest(TestCase):
    def setUp(self):
        self.repo = FeatureHubRepository()
        self.request = SnapshotRequest('https://my.app/features', self.repo, {'X-Chago': 'tofu'}, send_context=True)
        self.request._http = MagicMock()

    def _sent_headers(self):
        return self.request._http.request.call_args.kwargs['headers']

    def test_200_loads_the_features_and_keeps_the_etag(self):
        self.request._http.request.return_value = _response(200, {'features': FEATURES, 'sha': 'a' * 64})
        self.assertEqual(self.request.fetch(lambda: True).outcome, FetchOutcome.FEATURES)
        self.assertEqual(self.repo.feature('kwong-pastry').get_string, 'mango')
        self.assertEqual(self._sent_headers()['Accept'], 'application/json')
        self.assertEqual(self._sent_headers()['X-Chago'], 'tofu')
        self.assertNotIn('If-None-Match', self._sent_headers())
        # no ETag header: the snapshot's sha in quotes
        self.request._http.request.return_value = _response(304)
        self.assertEqual(self.request.fetch(lambda: True).outcome, FetchOutcome.UNCHANGED)
        self.assertEqual(self._sent_headers()['If-None-Match'], '"' + 'a' * 64 + '"')

    # feature-snapshot-protocol.yaml client-no-sha
    def test_no_etag_and_no_sha_is_no_if_none_match(self):
        self.request._http.request.return_value = _response(200, {'features': FEATURES})
        self.request.fetch(lambda: True)
        self.assertTrue(self.repo.is_ready())
        self.request.fetch(lambda: True)
        self.assertNotIn('If-None-Match', self._sent_headers())

    # feature-snapshot-protocol.yaml client-if-none-match-per-url
    def test_after_a_context_change_no_if_none_match_is_sent(self):
        self.request._http.request.return_value = _response(200, FEATURES, etag='"juad"')
        self.request.fetch(lambda: True)
        self.assertTrue(self.request.change_context('plan=free,userkey=orm', {'userkey': ['orm'], 'plan': ['free']}))
        self.request.fetch(lambda: True)
        self.assertNotIn('If-None-Match', self._sent_headers())
        self.assertEqual(self.request._http.request.call_args.kwargs['url'], 'https://my.app/features?plan=free&userkey=orm')

    # feature-snapshot-protocol.yaml client-discards-stale-context
    def test_a_response_after_the_context_changed_is_not_loaded(self):
        def respond(**kwargs):
            self.request.change_context('plan=gold,userkey=orm', {'userkey': ['orm'], 'plan': ['gold']})
            return _response(200, FEATURES)

        self.request._http.request.side_effect = respond
        self.assertEqual(self.request.fetch(lambda: True).outcome, FetchOutcome.DISCARDED)
        self.assertFalse(self.repo.is_ready())

    # feature-snapshot-protocol.yaml client-rejection and client-retry
    def test_statuses(self):
        for status in (401, 403, 404, 408):
            self.request._http.request.return_value = _response(status)
            self.assertEqual(self.request.fetch(lambda: True).outcome, FetchOutcome.REJECTED, status)
        for status in (429, 500, 503):
            self.request._http.request.return_value = _response(status)
            self.assertEqual(self.request.fetch(lambda: True).outcome, FetchOutcome.FAILED, status)

    def test_a_body_that_is_not_a_snapshot_is_a_failure(self):
        self.request._http.request.return_value = _response(200, {'features': 'chago'})
        self.assertEqual(self.request.fetch(lambda: True).outcome, FetchOutcome.FAILED)
        self.assertFalse(self.repo.is_ready())

    def test_without_send_context_the_url_never_changes(self):
        request = SnapshotRequest('https://my.app/features', self.repo)
        request.change_context('plan=free,userkey=orm', {'userkey': ['orm'], 'plan': ['free']})
        self.assertEqual(request.url(), 'https://my.app/features')

    def test_a_rejection_stops_polling_and_notifies_failure(self):
        repo = FeatureHubRepository()
        request = SnapshotRequest('https://my.app/features', repo)
        request._http = MagicMock()
        request._http.request.return_value = _response(401)
        poller = PollingEdgeService('https://my.app/features', [], repo, 0, request=request)
        asyncio.run(poller.poll())
        self.assertTrue(repo.connection_failed)
        asyncio.run(poller.poll())
        self.assertEqual(request._http.request.call_count, 1)


class FeaturesUrlConfigTest(TestCase):
    def test_features_url_is_not_given_with_featurehub(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(TypeError):
                FeatureHubConfig('http://edge', features_url='https://my.app/features')
            with self.assertRaises(TypeError):
                FeatureHubConfig(api_keys=['ling*orm'], features_url='https://my.app/features')

    def test_the_environment_is_not_read_for_featurehub(self):
        with patch.dict(os.environ, {'FEATUREHUB_EDGE_URL': 'http://edge', 'FEATUREHUB_CLIENT_API_KEY': 'a/b*c'},
                        clear=True):
            config = FeatureHubConfig(features_url='https://my.app/features')
        self.assertEqual(config.get_features_url(), 'https://my.app/features')
        self.assertEqual(config.get_api_keys(), [])

    def test_modes(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):  # no default interval
                FeatureHubConfig(features_url='https://my.app/features').get_or_create_edge_service()
        with patch.dict(os.environ, {'FEATUREHUB_CONNECT_TYPE': 'streaming'}, clear=True):
            with self.assertRaises(ValueError):
                FeatureHubConfig(features_url='https://my.app/features').get_or_create_edge_service()
        with patch.dict(os.environ, {'FEATUREHUB_CONNECT_INTERVAL': '30s'}, clear=True):
            edge = FeatureHubConfig(features_url='https://my.app/features').get_or_create_edge_service()
            self.assertIsInstance(edge, PollingEdgeService)
            self.assertFalse(edge.passive)
            self.assertIsInstance(edge._request, SnapshotRequest)
        with patch.dict(os.environ, {'FEATUREHUB_CONNECT_TYPE': 'passive', 'FEATUREHUB_CONNECT_INTERVAL': '1m'},
                        clear=True):
            edge = FeatureHubConfig(features_url='https://my.app/features').get_or_create_edge_service()
            self.assertTrue(edge.passive)
            self.assertEqual(edge.interval, 60)

    def test_contexts(self):
        with patch.dict(os.environ, {}, clear=True):
            local = FeatureHubConfig(features_url='https://my.app/features')
            local.use_polling_edge_service(30)
            self.assertTrue(local.client_evaluated())
            self.assertIsInstance(local.new_context(), ClientEvalFeatureContext)
            sending = FeatureHubConfig(features_url='https://my.app/features', send_context=True)
            sending.use_polling_edge_service(30, passive=True)
            self.assertFalse(sending.client_evaluated())
            self.assertIsInstance(sending.new_context(), ServerEvalFeatureContext)
            self.assertIsInstance(sending.get_or_create_edge_service()._request, SnapshotRequest)

    def test_a_context_is_sent_as_query_parameters(self):
        with patch.dict(os.environ, {}, clear=True):
            config = FeatureHubConfig(features_url='https://my.app/features', send_context=True)
            config.use_polling_edge_service(0)
            edge = config.get_or_create_edge_service()
        edge._request._http = MagicMock()
        edge._request._http.request.return_value = _response(200, FEATURES)
        ctx = asyncio.run(config.new_context().user_key('ling').attribute_values('shop', ['omu&co', 'uni']).build())
        self.assertEqual(edge._request._http.request.call_args.kwargs['url'],
                         'https://my.app/features?shop=omu%26co&shop=uni&userkey=ling')
        self.assertEqual(ctx.get_string('kwong-pastry'), 'mango')


if __name__ == '__main__':
    unittest.main()
