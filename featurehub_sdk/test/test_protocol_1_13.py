# featurehub-protocol.yaml 1.13.0 and 1.13.1, and rollout-strategies.yaml 2.1.2: each test names the conformance check or
# rule it is for
import asyncio
import copy
import http.server
import json
import threading
import time
from hashlib import sha256
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit

from featurehub_sdk.client_context import Readiness, RolloutStrategyAttribute
from featurehub_sdk.edge_service import EdgeService
from featurehub_sdk.feature_store import SOURCE_REDIS_STORE
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_request import FetchOutcome
from featurehub_sdk.strategy_matchers import MatcherRegistry
from featurehub_sdk.test.test_review_fixes_2 import run_threads

CLIENT_KEY = 'default/a1b2c3/ling*orm'
SERVER_KEY = 'default/a1b2c3/lingorm'


def _f(value='kwong', fid='1', version=1, key='ling-orm', **more):
    return {'id': fid, 'key': key, 'type': 'STRING', 'value': value, 'version': version, 'l': False, **more}


def _strategy(value='pastry', **more):
    return {'id': 's1', 'value': value, 'attributes': [
        {'conditional': 'STARTS_WITH', 'fieldName': 'userkey', 'type': 'STRING', 'values': ['orm']}], **more}


# a server evaluated key is for one user, whose own attributes may change: here orm's plan does
def _plan(config, plan):
    config.new_context().user_key('orm').attribute_values('plan', plan).build_sync()


def _header(plan):
    return f'plan={plan},userkey=orm'


# answers each GET with answer(plan) -> (status, value), plan being the one in the request's context. received is each
# request's (contextSha, x-featurehub header)
class _Edge:
    def __init__(self, test, answer):
        self.received = []
        edge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_GET(self):
                header = self.headers.get('x-featurehub')
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                edge.received.append((query.get('contextSha', [None])[0], header))
                plan = header.split(',')[0].split('=')[1] if header else query['plan'][0]
                status, value = answer(plan)
                features = [_f(value)]
                body = json.dumps(features if url.path == '/snapshot' else
                                  [{'id': 'e', 'features': features}]).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.http = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.http.daemon_threads = True
        self.url = f'http://127.0.0.1:{self.http.server_port}'
        threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()
        test.addCleanup(self.http.server_close)
        test.addCleanup(self.http.shutdown)


def _until(condition, timeout=5):
    until = time.monotonic() + timeout
    while not condition() and time.monotonic() < until:
        time.sleep(0.002)
    return condition()


class RequestsBelongToOneContextTest(TestCase):
    def _config(self, url):
        config = FeatureHubConfig(url, [SERVER_KEY])
        config.use_polling_edge_service(0)
        self.addCleanup(config.close)
        return config

    def test_context_and_sha_match(self):
        def answer(plan):
            time.sleep(0.004)
            return 200, plan
        edge = _Edge(self, answer)
        for gap in (0, 0, 0.001, 0.002, 0.004, 0.008, 0.015, 0.03):
            config = self._config(edge.url)

            def later():
                time.sleep(gap)
                _plan(config, 'fiona')
            for _ in range(5):
                run_threads(lambda: _plan(config, 'chago'), later)
        self.assertGreater(len(edge.received), 40)
        self.assertEqual({header for _, header in edge.received}, {_header('chago'), _header('fiona')})
        for sha, header in edge.received:
            self.assertEqual(sha, sha256(header.encode()).hexdigest())

    # the plan changes while the request for the old one is in flight, which is then answered
    def _superseded(self, old_status, new_status=200, snapshots=False):
        release = threading.Event()

        def answer(plan):
            if plan == 'chago':
                release.wait(5)
                return old_status, 'tofu'
            return new_status, 'pastry'
        edge = _Edge(self, answer)
        if snapshots:
            config = FeatureHubConfig(features_url=f'{edge.url}/snapshot', send_context=True)
            config.use_polling_edge_service(0)
            self.addCleanup(config.close)
        else:
            config = self._config(edge.url)
        request = config.get_or_create_edge_service()._request

        def change():
            self.assertTrue(_until(lambda: edge.received))
            _plan(config, 'fiona')

        def answer_old():
            self.assertTrue(_until(lambda: request.context == _header('fiona')))
            release.set()
        run_threads(lambda: _plan(config, 'chago'), change, answer_old)
        self.assertEqual(len(edge.received), 2)
        return config

    def test_superseded_rejection(self):
        for snapshots in (False, True):
            for status in (403, 404, 429) if snapshots else (403, 429, 236):
                with self.subTest(status=status, snapshots=snapshots):
                    config = self._superseded(status, snapshots=snapshots)
                    self.assertFalse(config.connection_failed)
                    self.assertFalse(config.environment_stale)
                    self.assertEqual(config.repository().readiness, Readiness.Ready)
                    self.assertEqual(config.repository().feature('ling-orm').get_string, 'pastry')
        config = self._superseded(403, new_status=403)
        self.assertTrue(config.connection_failed)

    # the same, with the context changing once the answer has been read but before it is acted on
    def test_superseded_as_it_is_acted_on(self):
        for status in (403, 236):
            with self.subTest(status):
                edge = _Edge(self, lambda plan: (status, 'tofu') if plan == 'chago' else (200, 'pastry'))
                config = self._config(edge.url)
                request, changes = config.get_or_create_edge_service()._request, []
                fetch = request.fetch

                def then_changed(wanted):
                    result = fetch(wanted)
                    if not changes:
                        self.assertIn(result.outcome, (FetchOutcome.REJECTED, FetchOutcome.STALE))
                        changes.append(threading.Thread(
                            target=lambda: _plan(config, 'fiona'), daemon=True))
                        changes[0].start()
                        self.assertTrue(_until(lambda: request.context == _header('fiona')))
                    return result
                request.fetch = then_changed
                _plan(config, 'chago')
                changes[0].join(5)
                self.assertFalse(config.connection_failed)
                self.assertFalse(config.environment_stale)
                self.assertEqual(config.repository().readiness, Readiness.Ready)
                self.assertEqual(config.repository().feature('ling-orm').get_string, 'pastry')

    # the context changes after the answer was found to be the current one's, just as it is given to the repository
    def test_features_superseded_as_they_are_applied(self):
        for snapshots in (False, True):
            with self.subTest(snapshots=snapshots):
                edge = _Edge(self, lambda plan: (200, 'pastry'))
                config = self._config(edge.url) if not snapshots else \
                    FeatureHubConfig(features_url=f'{edge.url}/snapshot', send_context=True)
                self.addCleanup(config.close)
                config.use_polling_edge_service(0)
                request, repo = config.get_or_create_edge_service()._request, config.repository()
                request.change_context(_header('chago'), {'userkey': ['orm'], 'plan': ['chago']})
                told = []
                repo.register_readiness_listener(told.append)
                real, asked = type(request).context_number, []

                class Changing(type(request)):
                    @property
                    def context_number(self):
                        asked.append(1)
                        if len(asked) == 2:
                            self.change_context(_header('fiona'), {'userkey': ['orm'], 'plan': ['fiona']})
                        return real.fget(self)
                request.__class__ = Changing
                self.assertEqual(request.fetch(lambda: True).outcome, FetchOutcome.DISCARDED)
                self.assertEqual(told, [Readiness.NotReady])
                self.assertFalse(repo.feature('ling-orm').exists)


# an application's own edge service, that is sent the context. each request keeps the receiver of its own context
class _Transport(EdgeService):
    def __init__(self, repository):
        self._repository = repository
        self.receivers = {'': repository.receiver_for_context('')}

    async def context_change(self, header, attributes=None):
        self.receivers[header] = self._repository.receiver_for_context(header)


class TransportLateFeaturesTest(TestCase):
    def _start(self):
        config = FeatureHubConfig('http://edge', [SERVER_KEY],
                                  edge_provider=lambda repository, keys, url: _Transport(repository))
        self.addCleanup(config.close)
        return config, config.repository(), config.get_or_create_edge_service().receivers

    def test_transport_late_features(self):
        config, repo, receivers = self._start()
        self.assertTrue(receivers[''].notify('features', [_f('uni')]))
        _plan(config, 'chago')
        old = receivers[_header('chago')]
        self.assertEqual(repo.readiness, Readiness.Stale)
        self.assertTrue(old.notify('features', [_f('tofu')]))
        self.assertEqual(repo.readiness, Readiness.Ready)
        _plan(config, 'fiona')
        for late in (receivers[''], old):
            for update in (('features', [_f('chago')]), ('feature', _f('chago', version=9)),
                           ('delete_feature', _f()), ('failed', None), ('bye', None)):
                self.assertFalse(late.notify(*update))
            self.assertFalse(late.mark_environment_stale())
        self.assertEqual(repo.feature('ling-orm').get_string, 'tofu')
        self.assertEqual((repo.readiness, repo.connection_failed, repo.environment_stale),
                         (Readiness.Stale, False, False))
        new = receivers[_header('fiona')]
        self.assertTrue(new.notify('features', [_f('pastry')]))
        self.assertEqual((repo.readiness, repo.feature('ling-orm').get_string), (Readiness.Ready, 'pastry'))
        self.assertTrue(new.mark_environment_stale())
        self.assertTrue(new.notify('failed'))
        self.assertTrue(repo.environment_stale and repo.connection_failed)

    def test_the_same_context_keeps_its_receivers(self):
        repo = FeatureHubRepository()
        self.assertTrue(repo.receiver_for_context(None).notify('features', [_f()]))
        first = repo.receiver_for_context(_header('fiona'))
        self.assertTrue(first.notify('features', [_f('pastry')]))
        repo.receiver_for_context(_header('fiona'))
        self.assertEqual(repo.readiness, Readiness.Ready)
        self.assertTrue(first.notify('features', [_f('tofu')]))

    def test_late_features_from_other_threads(self):
        config, repo, receivers = self._start()
        done, current, wrong = threading.Event(), [receivers['']], []

        def late():
            held = []
            while not done.is_set():
                held = (held + current)[-3:]
                for receiver in held:
                    receiver.notify('features', [_f(f'{receiver._number}')])
                time.sleep(0.0002)  # or these threads leave little time for the changes

        def change():
            try:
                for n in range(1000):
                    _plan(config, f'uni{n % 7}')
                    receiver = receivers[_header(f'uni{n % 7}')]
                    receiver.notify('features', [_f(f'{receiver._number}')])
                    current[0] = receiver
                    if repo.feature('ling-orm').get_string != f'{receiver._number}':
                        wrong.append(n)
            finally:
                done.set()
        run_threads(change, late, late, late, timeout=30)
        self.assertEqual(wrong, [])


class _Listening:
    # listens to each key, and to the repository
    def __init__(self, *keys):
        self.repo, self.told, self.changed = FeatureHubRepository(), [], []
        self.handles = {key: self.repo.feature(key) for key in keys}
        for key in keys:
            self.repo.register_feature_listener(key, lambda f, k=key: self.told.append((k, f.get_string)))
        self.repo.register_features_changed_listener(lambda changed: self.changed.append(sorted(changed)))

    def notify(self, *args):
        self.told.clear()
        self.changed.clear()
        self.repo.notify(*args)

    @property
    def values(self):
        return {key: handle.get_string for key, handle in self.handles.items()}


class RenamedFeatureTest(TestCase):
    def test_renamed_feature(self):
        for version in (2, 1):  # FeatureHub doesn't give a renamed feature a new version
            for full_set in (True, False):
                for deleted_key in ('ling', 'orm'):
                    with self.subTest(version=version, full_set=full_set, deleted_key=deleted_key):
                        on = _Listening('ling', 'orm')
                        on.notify('features', [_f(key='ling')])
                        self.assertEqual(on.told, [('ling', 'kwong')])
                        new = _f(key='orm', version=version)
                        on.notify(*(('features', [new]) if full_set else ('feature', new)))
                        self.assertEqual(on.values, {'ling': None, 'orm': 'kwong'})
                        self.assertEqual(sorted(on.told, key=str), [('ling', None), ('orm', 'kwong')])
                        self.assertEqual(on.changed, [['ling', 'orm']])
                        self.assertEqual(len(on.repo.extract_feature_state()), 1)
                        on.notify('delete_feature', {'id': '1', 'key': deleted_key})
                        self.assertEqual(on.values, {'ling': None, 'orm': None})

    def test_renamed_feature_late_update(self):
        on = _Listening('ling', 'orm')
        on.notify('features', [_f(key='orm', version=2)])
        on.notify('feature', _f('tofu', key='ling', version=1))
        self.assertEqual((on.values, on.told, on.changed), ({'ling': None, 'orm': 'kwong'}, [], []))
        # nor does a store's set, which can be from before the rename. one from the source can't
        on.notify('features', [_f('tofu', key='ling', version=1)], SOURCE_REDIS_STORE)
        self.assertEqual((on.values, on.told, on.changed), ({'ling': None, 'orm': 'kwong'}, [], []))
        on.notify('features', [_f('tofu', key='ling', version=1)])
        self.assertEqual(on.values, {'ling': 'tofu', 'orm': None})

    def test_new_key_in_use(self):
        for version, values in ((3, {'ling': None, 'orm': 'kwong'}), (2, {'ling': 'kwong', 'orm': 'chago'})):
            on = _Listening('ling', 'orm')
            on.notify('features', [_f(key='ling'), _f('chago', fid='2', key='orm', version=3)])
            on.notify('feature', _f(key='orm', version=version))
            self.assertEqual(on.values, values)
            self.assertEqual(len(on.told), 2 if version == 3 else 0)

    def test_renamed_within_a_full_set(self):
        for source in ((), (SOURCE_REDIS_STORE,)):
            with self.subTest(source):
                on = _Listening('ling', 'orm', 'uni')
                on.notify('features', [_f('a', key='ling'), _f('b', fid='2', key='orm', version=5)], *source)
                on.notify('features', [_f('a', key='orm'), _f('b', fid='2', key='ling', version=5)], *source)
                self.assertEqual(on.values, {'ling': 'b', 'orm': 'a', 'uni': None})  # swapped
                self.assertEqual(len(on.told), 2)
                on.notify('features', [_f('a', key='uni'), _f('c', fid='3', key='orm')], *source)
                self.assertEqual(on.values, {'ling': None, 'orm': 'c', 'uni': 'a'})  # the old key has another feature

    def test_late_delete(self):
        for remove in (lambda on: on.notify('delete_feature', _f()), lambda on: on.notify('features', []),
                       lambda on: on.notify('features', [_f(fid='2')]), lambda on: on.notify('feature', _f(fid='2'))):
            on = _Listening('ling-orm')
            on.notify('features', [_f()])
            remove(on)
            on.notify('feature', _f(fid='2'))
            for key in ('ling-orm', 'orm'):
                on.notify('delete_feature', {'id': '1', 'key': key})
                self.assertEqual(on.values, {'ling-orm': 'kwong'})
            on.notify('delete_feature', {'id': '2', 'key': 'orm'})
            self.assertEqual(on.values, {'ling-orm': None})


class SameVersionTest(TestCase):
    def test_strategies_only_change(self):
        for full_set in (True, False):
            with self.subTest(full_set=full_set):
                def send(*strategies):
                    feature = copy.deepcopy(_f(strategies=list(strategies)))
                    on.notify(*(('features', [feature]) if full_set else ('feature', feature)))
                config = FeatureHubConfig('http://edge', [CLIENT_KEY])
                on = _Listening('ling-orm')
                config.repository(on.repo)
                context = config.new_context().user_key('orm')
                on.repo.notify('features', [_f(strategies=[_strategy('tofu')])])
                self.assertEqual(context.feature('ling-orm').get_string, 'tofu')
                send(_strategy('pastry'))
                self.assertEqual(context.feature('ling-orm').get_string, 'pastry')
                self.assertEqual((on.changed, len(on.told)), ([['ling-orm']], 1))
                send(_strategy('pastry'))
                self.assertEqual((on.changed, on.told), ([], []))
                send()
                self.assertEqual(on.changed, [['ling-orm']])
                for none in ({}, {'strategies': None}, {'strategies': []}):
                    on.notify('features', [_f(**none)])
                    self.assertEqual((on.changed, on.told), ([], []))

    def test_id_only_change(self):
        half = [_strategy(percentage=500000)]
        on = _Listening('ling-orm')
        config = FeatureHubConfig('http://edge', [CLIENT_KEY])
        config.repository(on.repo)

        def values(fid):
            on.notify('features', [_f(fid=fid, strategies=half)])
            return [config.new_context().user_key(f'orm{n}').feature('ling-orm').get_string for n in range(20)]
        first, second = values('1'), values('2')
        self.assertNotEqual(first, second)
        self.assertEqual((len(on.told), on.changed), (1, [['ling-orm']]))
        on.notify('features', [_f(fid='2')])
        on.notify('features', [_f(fid='3')])  # with no strategies its value is the same
        self.assertEqual((on.told, on.changed), ([], [['ling-orm']]))

    # feature-store.yaml 1.5.2 read_only.repository.full_sets
    def test_a_read_only_stores_strategies(self):
        repo = FeatureHubRepository()
        repo.replace_features([_f(strategies=[_strategy('tofu')])], SOURCE_REDIS_STORE)
        repo.replace_features([_f(strategies=[_strategy('pastry')])], SOURCE_REDIS_STORE)
        self.assertEqual(repo.extract_feature_state()[0]['strategies'][0]['value'], 'pastry')


# rollout-strategies.yaml 2.1.2 matchers.regex_vectors and unicode_vectors
class MatcherVectorsTest(TestCase):
    def _check(self, vectors):
        for conditional, value, supplied, result in vectors:
            attr = RolloutStrategyAttribute({'type': 'STRING', 'conditional': conditional, 'values': [value],
                                             'fieldName': 'fwend'})
            self.assertEqual(MatcherRegistry().find_matcher(attr).match(supplied, attr), result,
                             (conditional, value, supplied))

    def test_regex_vectors(self):
        self._check(('REGEX', *vector) for vector in (
            (r'^\p{L}$', 'p{L}', True), (r'^\p{L}$', 'o', False), (r'^\pL$', 'pL', True), (r'^\p{2}$', 'pp', True),
            (r'^[\p{L}]$', 'L', True), (r'^[\p{L}]$', 'o', False), (r'^\P{L}$', 'P{L}', True), (r'^\P{L}$', '1', False),
            (r'^\k$', 'k', True), (r'^\k<a>$', 'k<a>', True),
            # checked with Node, as those are
            (r'^[\k]$', 'k', True), (r'^(?<a>o)\k<a>$', 'oo', True), (r'^\k<a>(?<a>o)$', 'k<a>o', False),
            (r'^(?<a>o)\k$', 'ok', False), (r'^[(?<a>]\k<a>$', '(k<a>', True), (r'^\(?<a>\k$', '(<a>k', True)))

    def test_unicode_vectors(self):
        self._check((('EQUALS', '\u00e9', 'e\u0301', False), ('NOT_EQUALS', '\u00e9', 'e\u0301', True),
                     ('ENDS_WITH', '\u00e9', 'cafe\u0301', False), ('STARTS_WITH', 'e', 'e\u0301', True),
                     ('INCLUDES', '\u0301', 'e\u0301', True)))
