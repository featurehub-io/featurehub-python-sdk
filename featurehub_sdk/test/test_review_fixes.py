# regressions for the problems found by the code review of 2.0.0
import asyncio
import datetime
import http.server
import os
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import MagicMock, patch

from featurehub_sdk.client_context import ClientContext, Readiness
from featurehub_sdk.date_times import parse_instant
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.fh_state_base_holder import FeatureStateHolder
from featurehub_sdk.interceptors import InterceptorValue, ValueInterceptor
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.polling_request import FetchOutcome, PollingRequest
from featurehub_sdk.snapshot_request import SnapshotRequest
from featurehub_sdk.strategy_matchers import _number
from featurehub_sdk.streaming_edge_service import _StreamingThread
from featurehub_sdk.yaml_store import LocalYamlValueInterceptor, read_flag_values


def _feature(value='kwong pastry', **extra):
    return {'id': 'f1', 'key': 'orm', 'l': False, 'version': 1, 'type': 'STRING', 'value': value, **extra}


def _strategy(field_type, conditional, values, field='uni'):
    return {'id': 's1', 'percentage': 0, 'value': 'tofu', 'attributes': [
        {'id': 'a1', 'type': field_type, 'conditional': conditional, 'fieldName': field, 'values': values}]}


def _read(strategies, **attributes):
    repo = FeatureHubRepository()
    repo.notify('features', [_feature(strategies=strategies)])
    context = ClientContext(repo)
    for name, value in attributes.items():
        context.attribute_values(name, value)
    return repo.feature('orm').with_context(context).get_string


class BackoffTest(TestCase):
    def test_a_long_outage_waits_the_maximum_delay(self):
        with patch.dict(os.environ, {}, clear=True):
            thread = _StreamingThread("http://localhost/", ["key"], MagicMock())
        for failures in (100, 1024, 1025, 1026, 1_000_000):
            self.assertEqual(thread._retry_delay(failures, 1.0), _StreamingThread.MAX_RETRY_DELAY, failures)


class EvaluationNeverRaisesTest(TestCase):
    def test_an_unknown_attribute_type_does_not_match(self):
        for conditional in ('EQUALS', 'NOT_EQUALS'):
            strategies = [_strategy('CHAGO', conditional, ['ling'])]
            self.assertEqual(_read(strategies), 'kwong pastry')
            self.assertEqual(_read(strategies, uni='ling'), 'kwong pastry')
            self.assertEqual(_read([_strategy('CHAGO', conditional, ['ling'], field='now')], now=[]), 'kwong pastry')

    def test_a_date_that_is_out_of_range_in_utc_does_not_match(self):
        east = datetime.timezone(datetime.timedelta(hours=5))
        west = datetime.timezone(datetime.timedelta(hours=-5))
        for value in ('0001-01-01T00:00:00+05:00', '9999-12-31T23:59:59-05:00',
                      datetime.datetime(1, 1, 1, tzinfo=east), datetime.datetime(9999, 12, 31, 23, tzinfo=west)):
            self.assertIsNone(parse_instant(value), value)
            for field_type in ('DATE', 'DATETIME'):
                self.assertEqual(_read([_strategy(field_type, 'NOT_EQUALS', ['2024-01-01'])], uni=value),
                                 'kwong pastry')

    def test_a_number_too_big_for_a_float_does_not_match(self):
        for value in (10 ** 400, -10 ** 400, '9' * 400):
            self.assertIsNone(_number(value))
            self.assertEqual(_read([_strategy('NUMBER', 'NOT_EQUALS', [5])], uni=value), 'kwong pastry')
        # nor does it stop the strategy's other values from matching
        self.assertEqual(_read([_strategy('NUMBER', 'EQUALS', [10 ** 400, 5])], uni=5), 'tofu')

    def test_a_matcher_whose_accepts_raises_does_not_match(self):
        # more digits than Python converts to text
        self.assertEqual(_read([_strategy('SEMANTIC_VERSION', 'NOT_EQUALS', ['1.2.3'])], uni=10 ** 5000),
                         'kwong pastry')


class ReadWhileArrivingTest(TestCase):
    # `deliver` runs just after the read has looked at the feature's state, as another thread could
    def _read_while(self, repo, deliver):
        holder = repo.feature('orm')
        original = FeatureStateHolder._current
        calls = []

        def current(this):
            state = original(this)
            calls.append(1)
            if len(calls) == 1:
                deliver()
            return state

        with patch.object(FeatureStateHolder, '_current', current):
            return holder.get_string

    def test_the_first_value_arriving_during_a_read(self):
        repo = FeatureHubRepository()
        repo.feature('orm')  # asked for before it exists
        self.assertIsNone(self._read_while(repo, lambda: repo.notify('features', [_feature()])))
        self.assertEqual(repo.feature('orm').get_string, 'kwong pastry')

    def test_the_feature_removed_during_a_read(self):
        repo = FeatureHubRepository()
        repo.notify('features', [_feature()])
        self.assertEqual(self._read_while(repo, lambda: repo.notify('features', [])), 'kwong pastry')
        self.assertIsNone(repo.feature('orm').get_string)


class OldRepository(FeatureHubRepository):
    """a 1.x repository subclass: find_interceptor has no locked parameter"""

    def find_interceptor(self, feature_value):
        return InterceptorValue('char-siu') if feature_value == 'orm' else None


class NewRepository(FeatureHubRepository):
    def find_interceptor(self, *args, **kwargs):
        self.seen = args
        return super().find_interceptor(*args, **kwargs)


class OldFindInterceptorTest(TestCase):
    def test_a_1x_find_interceptor_still_works(self):
        for locked in (False, True):
            repo = OldRepository()
            repo.notify('features', [_feature(l=locked)])
            self.assertEqual(repo.feature('orm').get_string, 'char-siu')

    def test_other_overrides_are_told_whether_it_is_locked(self):
        class Ling(ValueInterceptor):
            def intercepted_value(self, feature_key):
                return InterceptorValue('juad')

        repo = NewRepository()
        repo.register_interceptor(Ling(), allow_lock_override=False)
        repo.notify('features', [_feature(l=True)])
        self.assertEqual(repo.feature('orm').get_string, 'kwong pastry')
        self.assertEqual(repo.seen, ('orm', True))

    def test_an_error_inside_find_interceptor_is_not_hidden(self):
        class Broken(FeatureHubRepository):
            def find_interceptor(self, feature_value, locked=False):
                raise TypeError('fiona')

        repo = Broken()
        repo.notify('features', [_feature()])
        with self.assertRaisesRegex(TypeError, 'fiona'):
            repo.feature('orm').get_string


class BadYamlTest(TestCase):
    BAD = (b'flagValues:\n  orm: 2026-02-30\n', 'flagValues:\n  orm: caf\u00e9\n'.encode('latin-1'))

    def test_a_bad_file_is_logged_not_raised(self):
        with tempfile.TemporaryDirectory() as folder:
            file = os.path.join(folder, 'features.yaml')
            for content in self.BAD:
                with open(file, 'wb') as f:
                    f.write(content)
                with self.assertLogs('featurehub_sdk', level='ERROR'):
                    self.assertIsNone(read_flag_values(file))
                with self.assertLogs('featurehub_sdk', level='ERROR'):
                    self.assertIsNone(LocalYamlValueInterceptor(file).intercepted_value('orm'))


class _Server:
    """a local server that counts the requests it gets, and answers each with `respond`"""

    def __init__(self, respond):
        self.paths = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.paths.append(self.path)
                respond(self)

            def log_message(self, *args):
                pass

        self.http = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.http.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.http.server_port}"

    def __enter__(self):
        threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
        return self

    def __exit__(self, *args):
        self.http.shutdown()
        self.http.server_close()


def _reply(handler, status, body=b'', **headers):
    handler.send_response(status)
    for name, value in headers.items():
        handler.send_header(name.replace('_', '-'), value)
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class OneRequestPerFetchTest(TestCase):
    def _requests(self, url):
        with patch.dict(os.environ, {'FEATUREHUB_POLLING_REQ_TIMEOUT': '200ms'}):
            return (PollingRequest(url, ['default/ling/a*b'], FeatureHubRepository()),
                    SnapshotRequest(url + '/features', FeatureHubRepository()))

    def test_a_hung_server_is_asked_once(self):
        release = threading.Event()
        with _Server(lambda handler: release.wait(5)) as server:
            for request in self._requests(server.url):
                server.paths.clear()
                self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.FAILED)
                self.assertEqual(len(server.paths), 1, type(request).__name__)
            release.set()

    def test_retry_after_does_not_block_the_fetch(self):
        with _Server(lambda handler: _reply(handler, 503, Retry_After='1')) as server:
            for request in self._requests(server.url):
                server.paths.clear()
                self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.FAILED)
                self.assertEqual(len(server.paths), 1, type(request).__name__)

    def test_redirects_are_still_followed(self):
        def respond(handler):
            if handler.path.startswith('/moved'):
                _reply(handler, 200, b'[{"id":"ling","features":[]}]' if 'apiKey' in handler.path else b'[]')
            else:
                _reply(handler, 302, Location='/moved' + handler.path)

        with _Server(respond) as server:
            for request in self._requests(server.url):
                self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.FEATURES, type(request).__name__)

    def test_streaming_leaves_retries_to_its_own_backoff(self):
        with _Server(lambda handler: handler.connection.close()) as server:
            thread = _StreamingThread(server.url, ['default/ling/a*b'], MagicMock())
            waits = []

            def wait(delay=None):
                waits.append(delay)
                thread._cancel = True

            thread._wakeup = MagicMock()
            thread._wakeup.wait.side_effect = wait
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(waits), 1)
            self.assertEqual(len(server.paths), 1)


class PassiveFirstFetchTest(TestCase):
    BODY = b'[{"id":"ling","features":[{"id":"f1","key":"orm","version":1,"type":"STRING","value":"kwong"}]}]'

    def test_a_second_poll_waits_for_the_first_fetch(self):
        release = threading.Event()

        def respond(handler):
            release.wait(5)
            _reply(handler, 200, self.BODY)

        async def both(poller, repo):
            first = asyncio.create_task(poller.poll())
            while not server.paths:
                await asyncio.sleep(0.01)
            second = asyncio.create_task(poller.poll())
            await asyncio.sleep(0.05)
            self.assertFalse(second.done())
            release.set()
            await second
            self.assertEqual(repo.readiness, Readiness.Ready)
            await first

        with _Server(respond) as server:
            repo = FeatureHubRepository()
            poller = PollingEdgeService(server.url, ['default/ling/a*b'], repo, 30, passive=True)
            asyncio.run(both(poller, repo))
            self.assertEqual(len(server.paths), 1)
            poller.close()

    def test_a_background_refresh_is_not_waited_for_once_there_are_features(self):
        release = threading.Event()
        release.set()

        def respond(handler):
            release.wait(5)
            _reply(handler, 200, self.BODY)

        with _Server(respond) as server:
            poller = PollingEdgeService(server.url, ['default/ling/a*b'], FeatureHubRepository(), 30, passive=True)
            asyncio.run(poller.poll())
            release.clear()
            poller._last_fetch -= 31
            poller.refresh_if_stale()
            started = time.monotonic()
            asyncio.run(poller.poll())
            self.assertLess(time.monotonic() - started, 2)
            release.set()
            poller.close()
