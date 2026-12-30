import asyncio
import json
import unittest
from unittest import TestCase
from unittest.mock import MagicMock

import urllib3

from featurehub_sdk.feature_updater import FeatureUpdater, FeatureUpdateOutcome
from featurehub_sdk.featurehub_config import FeatureHubConfig


def _response(status, headers=None):
    resp = MagicMock(name=f"status-{status}")
    resp.status = status
    resp.headers = urllib3.HTTPHeaderDict(headers or {})
    return resp


class FeatureUpdaterTest(TestCase):
    def setUp(self):
        self.updater = FeatureUpdater('http://chago/edge?shop=omu', 'default/env/ling*orm', {'X-Fwend': 'abu'})
        self.updater._http = MagicMock()
        self.updater._http.request.return_value = _response(200)

    def _sent(self):
        call = self.updater._http.request.call_args
        return call.args, call.kwargs, json.loads(call.kwargs['body'])

    # featurehub-protocol.yaml feature-update-request
    def test_the_request(self):
        self.updater.update('kwong pastry/1', 'mango')
        _, kwargs, body = self._sent()
        self.assertEqual((kwargs['method'], kwargs['url']),
                         ('PUT', 'http://chago/edge/features/default/env/ling*orm/kwong%20pastry%2F1?shop=omu'))
        self.assertEqual(kwargs['headers']['Content-Type'], 'application/json')
        self.assertEqual(kwargs['headers']['X-Fwend'], 'abu')
        self.assertNotIn('x-featurehub', kwargs['headers'])
        self.assertNotIn('sdk_version', kwargs['url'])
        self.assertEqual(body, {'value': 'mango'})

    def test_bodies(self):
        self.updater.update('juad', {'shop': 'omu&co'})
        self.assertEqual(self._sent()[2], {'value': '{"shop": "omu&co"}'})  # a JSON feature's value is its text
        self.updater.update('keep-silent', False, lock=True)
        self.assertEqual(self._sent()[2], {'value': False, 'lock': True})
        self.updater.update('keep-silent', lock=False)
        self.assertEqual(self._sent()[2], {'lock': False})
        self.updater.update('chago', update_value=True)  # clears the value
        self.assertEqual(self._sent()[2], {'updateValue': True})
        with self.assertRaises(ValueError):
            self.updater.update('chago')

    # featurehub-protocol.yaml feature-update-outcomes
    def test_outcomes(self):
        expected = {200: FeatureUpdateOutcome.APPLIED, 201: FeatureUpdateOutcome.APPLIED,
                    202: FeatureUpdateOutcome.UNCHANGED, 400: FeatureUpdateOutcome.INVALID,
                    403: FeatureUpdateOutcome.FORBIDDEN, 404: FeatureUpdateOutcome.NOT_FOUND,
                    412: FeatureUpdateOutcome.NOT_POSSIBLE, 503: FeatureUpdateOutcome.UNAVAILABLE,
                    500: FeatureUpdateOutcome.FAILED, 418: FeatureUpdateOutcome.FAILED}
        for status, outcome in expected.items():
            self.updater._http.request.return_value = _response(status, {'Retry-After': '30'})
            result = self.updater.update('ling', True)
            self.assertEqual(result.outcome, outcome, status)
            self.assertEqual(result.status, status)
            self.assertEqual(result.success, status in (200, 201, 202))
            self.assertEqual(result.retry_after, 30.0 if status == 503 else None)
        self.assertEqual(self.updater._http.request.call_count, len(expected))  # nothing is retried
        self.assertFalse(self.updater._http.request.call_args.kwargs['retries'])

    def test_a_network_error_is_a_failure_not_an_exception(self):
        self.updater._http.request.side_effect = urllib3.exceptions.NewConnectionError(None, "refused")
        result = asyncio.run(self.updater.update_async('ling', True))
        self.assertEqual(result.outcome, FeatureUpdateOutcome.FAILED)
        self.assertIsNone(result.status)

    def test_from_a_config(self):
        updater = FeatureHubConfig('http://chago/', ['default/env/ling*orm'], headers={'X-Fwend': 'abu'}) \
            .feature_updater()
        self.assertEqual(updater.url('tofu'), 'http://chago/features/default/env/ling*orm/tofu')
        with self.assertRaises(ValueError):
            FeatureHubConfig(features_url='https://my.app/features').feature_updater()


if __name__ == '__main__':
    unittest.main()
