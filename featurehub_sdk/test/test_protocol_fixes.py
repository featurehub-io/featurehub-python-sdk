# regressions for the review of the SDK against featurehub-sdk-docs specs
import asyncio
import json
import os
import threading
import unittest
from unittest import TestCase
from unittest.mock import MagicMock, patch

import urllib3

from featurehub_sdk.client_context import Readiness, ServerEvalFeatureContext
from featurehub_sdk.featurehub_config import FeatureHubConfig, FeatureHubNotReadyError
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.polling_request import FetchOutcome, PollingRequest
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient, _StreamingThread
from featurehub_sdk.strategy_matchers import StringMatcher
from featurehub_sdk.client_context import RolloutStrategyAttribute


def _features(value):
    return [{'id': 'f1', 'key': 'kwong-pastry', 'l': False, 'version': 1, 'type': 'STRING', 'value': value}]


def _response(status, body):
    resp = MagicMock(name=f"status-{status}")
    resp.status = status
    resp.headers = urllib3.HTTPHeaderDict({})
    resp.data = json.dumps(body).encode('utf-8')
    return resp


class PollingBodyTest(TestCase):
    # featurehub-protocol.yaml featurehub_edge.polling.body: features absent or null means none
    def test_null_or_absent_features_are_none(self):
        repo = FeatureHubRepository()
        request = PollingRequest('http://edge/', ['a/b', 'a/c'], repo)
        request._http = MagicMock()
        request._http.request.return_value = _response(200, [{'id': 'e1', 'features': None}, {'id': 'e2'},
                                                             {'id': 'e3', 'features': _features('mango')}])
        self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.FEATURES)
        self.assertEqual(repo.readiness, Readiness.Ready)
        self.assertEqual(repo.feature('kwong-pastry').get_string, 'mango')


class ServerEvaluatedContextTest(TestCase):
    def _poller(self, repo, respond):
        poller = PollingEdgeService('http://edge/', ['a/b'], repo, 0)
        poller._request._http = MagicMock()
        poller._request._http.request.side_effect = respond
        return poller

    # a context built with the attributes already active doesn't leave readiness Stale
    def test_a_second_context_with_the_same_attributes(self):
        repo = FeatureHubRepository()
        poller = self._poller(repo, lambda **kw: _response(200, [{'id': 'e', 'features': _features('mango')}]))
        asyncio.run(ServerEvalFeatureContext(repo, poller).user_key('ling').build())
        asyncio.run(ServerEvalFeatureContext(repo, poller).user_key('ling').build())
        self.assertEqual(repo.readiness, Readiness.Ready)
        self.assertEqual(poller._request._http.request.call_count, 1)

    # contexts share the config's one context: one changed by another is fetched again when it is built
    def test_contexts_changed_by_each_other(self):
        repo = FeatureHubRepository()

        def respond(**kw):
            plan = kw['headers']['x-featurehub'].split(',')[0].split('=')[1]
            return _response(200, [{'id': 'e', 'features': _features(plan)}])

        poller = self._poller(repo, respond)
        free = ServerEvalFeatureContext(repo, poller).user_key('orm').attribute_values('plan', 'free')
        gold = ServerEvalFeatureContext(repo, poller).user_key('orm').attribute_values('plan', 'gold')
        self.assertEqual(asyncio.run(free.build()).get_string('kwong-pastry'), 'free')
        self.assertEqual(asyncio.run(gold.build()).get_string('kwong-pastry'), 'gold')
        self.assertEqual(asyncio.run(free.build()).get_string('kwong-pastry'), 'free')

    # a poll in flight for the old context is not applied as the new context's features
    def test_a_response_for_the_previous_context_is_discarded(self):
        repo = FeatureHubRepository()
        request = PollingRequest('http://edge/', ['a/b'], repo)
        request.change_context('plan=free,userkey=orm')

        def respond(**kw):
            request.change_context('plan=gold,userkey=orm')  # the context changes while the request is in flight
            return _response(200, [{'id': 'e', 'features': _features('ling')}])

        request._http = MagicMock()
        request._http.request.side_effect = respond
        self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.DISCARDED)
        self.assertEqual(repo.readiness, Readiness.NotReady)


class WaitForReadyTest(TestCase):
    def test_the_repository_waits_for_features(self):
        repo = FeatureHubRepository()
        self.assertEqual(repo.wait_for_ready(0.01), Readiness.NotReady)
        threading.Timer(0.05, lambda: repo.notify('features', _features('mango'))).start()
        self.assertEqual(repo.wait_for_ready(5), Readiness.Ready)
        failed = FeatureHubRepository()
        failed.notify('failed', None)
        self.assertEqual(failed.wait_for_ready(5), Readiness.Failed)

    def _config(self, on_poll):
        edge = MagicMock()

        async def poll():
            on_poll()
        edge.poll.side_effect = poll
        repo = FeatureHubRepository()
        config = FeatureHubConfig('http://edge/', ['a/b*c'], repo, edge_provider=lambda r, k, u: edge)
        return config, repo, edge

    def test_init_waits_for_ready(self):
        config, repo, edge = self._config(
            lambda: threading.Timer(0.05, lambda: repo.notify('features', _features('mango'))).start())
        asyncio.run(config.init(wait_for_ready=5))
        self.assertEqual(repo.readiness, Readiness.Ready)

    def test_init_fails_when_not_ready_in_time_or_rejected(self):
        config, repo, edge = self._config(lambda: None)
        with self.assertRaises(FeatureHubNotReadyError) as raised:
            asyncio.run(config.init(wait_for_ready=0.05))
        self.assertEqual(raised.exception.readiness, Readiness.NotReady)
        edge.close.assert_not_called()  # it goes on trying (test_protocol_1_7.py)

        config, repo, edge = self._config(lambda: repo.notify('failed', None))
        with self.assertRaises(FeatureHubNotReadyError) as raised:
            asyncio.run(config.init(wait_for_ready=5))
        self.assertEqual(raised.exception.readiness, Readiness.Failed)


class StreamingFixesTest(TestCase):
    def test_several_keys_cannot_stream(self):
        with self.assertRaises(ValueError):
            StreamingEdgeClient('http://edge/', ['a/b*c', 'a/d*e'], MagicMock())

    # featurehub-protocol.yaml short_connections.measured_from: the request, not when its response arrives
    def test_short_connections_are_timed_from_the_request(self):
        from featurehub_sdk.test.test_streaming_edge_service import _sse_response
        with patch.dict(os.environ, {}, clear=True):
            thread = _StreamingThread('http://edge/', ['a/b*c'], MagicMock())
        clock = {'now': 0.0}

        def read_clock():
            now = clock['now']
            clock['now'] += 2  # each stream is open for 2 seconds
            return now

        thread._clock = read_clock
        bye = b"event: bye\ndata: {}\n\n"
        responses = iter([_sse_response(bye), _sse_response(bye), _sse_response(b"")])

        def slow_response(*args, **kwargs):
            clock['now'] += 9  # the response headers take 9 seconds to arrive
            return next(responses)

        delays = []
        thread._http = MagicMock()
        thread._http.request.side_effect = slow_response
        thread._wakeup = MagicMock()
        thread._wakeup.wait.side_effect = lambda d: (delays.append(d), thread.cancel() if len(delays) >= 3 else None)
        thread.run()
        # 11 seconds from each request: long connections, so each bye resets the backoff
        self.assertEqual(delays, [1.0, 1.0, 2.0])

    def test_a_config_that_is_not_json_is_ignored(self):
        with patch.dict(os.environ, {}, clear=True):
            thread = _StreamingThread('http://edge/', ['a/b*c'], MagicMock())
        thread._process_config('tofu')
        self.assertFalse(thread.stopped)


class RegexTest(TestCase):
    def _match(self, pattern, supplied):
        attr = RolloutStrategyAttribute({'conditional': 'REGEX', 'fieldName': 'f', 'type': 'STRING',
                                         'values': [pattern]})
        return StringMatcher().match(supplied, attr)

    # rollout-strategies.yaml js_conversions.regex: ECMAScript semantics
    def test_ecmascript_patterns(self):
        self.assertFalse(self._match(r'^\d+$', '١٢٣'))  # \d is ASCII digits only
        self.assertTrue(self._match(r'^\d+$', '123'))
        self.assertTrue(self._match(r'^(?<year>\d{4})-\k<year>$', '2026-2026'))
        self.assertFalse(self._match(r'ling$', 'ling\n'))  # $ is the end of the string
        self.assertTrue(self._match(r'kwong\spastry', 'kwong pastry'))  # \s includes no-break space
        self.assertTrue(self._match(r'(?<=lingling )kwong', 'lingling kwong'))
        self.assertFalse(self._match(r'(unclosed', 'unclosed'))  # an invalid pattern never matches


if __name__ == '__main__':
    unittest.main()
