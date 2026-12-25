# the requests a real HTTP server receives, and what the SDK makes of its answers: a mocked client can hide what is sent
import asyncio
import http.server
import json
import os
import threading
from unittest import TestCase

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_updater import FeatureUpdateOutcome, FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.snapshot_request import snapshot_url

KEYS = ['default/ling/a1*b2', 'default/orm/c3*d4', 'default/fiona/e5*f6']


# an API key in apiKey=, as encodeURIComponent writes it (featurehub_edge.query_parameters.api_key_encoding). in a path it
# is sent as it is
def _encoded(key):
    return key.replace('/', '%2F')


def _f(key, value='kwong', **more):
    return {'id': key, 'key': key, 'type': 'STRING', 'value': value, 'version': 1, 'l': False, **more}


# answers a GET with features for each apiKey (polling) or as a stream, and a PUT with 200. received is each request's
# (method, target exactly as sent, headers, body)
class _Edge:
    def __init__(self, test, features=None):
        self.received, self.closing = [], threading.Event()
        edge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _receive(self):
                body = self.rfile.read(int(self.headers.get('content-length') or 0))
                edge.received.append((self.command, self.path, self.headers, body))

            def _answer(self, content_type, body, stream=False):
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                if stream:  # chunked, as Edge sends it
                    self.send_header('Transfer-Encoding', 'chunked')
                    body = b'%x\r\n%s\r\n' % (len(body), body)
                else:
                    self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

            def do_GET(self):
                self._receive()
                if self.headers.get('accept') == 'text/event-stream':
                    data = json.dumps(features or [_f('ling-orm')])
                    self._answer('text/event-stream', f'event: features\ndata: {data}\n\n'.encode(), stream=True)
                    edge.closing.wait(10)
                    self.close_connection = True
                    return
                if not self.path.count('apiKey='):
                    self._answer('application/json', json.dumps({'features': [_f('ling')]}).encode())
                    return
                keys = [p.split('=', 1)[1].replace('%2F', '/') for p in self.path.split('?', 1)[1].split('&') if p.startswith('apiKey=')]
                self._answer('application/json', json.dumps(
                    [{'id': k, 'features': features or [_f(k.split('/')[1])]} for k in keys]).encode())

            def do_PUT(self):
                self._receive()
                self._answer('application/json', b'')

        self.http = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.http.daemon_threads = True
        self.url = f'http://127.0.0.1:{self.http.server_port}'
        threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()
        test.addCleanup(self.http.server_close)
        test.addCleanup(self.http.shutdown)
        test.addCleanup(self.closing.set)

    @property
    def targets(self):
        return [target for _, target, _, _ in self.received]


class RealServerTest(TestCase):
    def _start(self, url, keys, polling=True, headers=None):
        config = FeatureHubConfig(url, keys, headers=headers)
        self.addCleanup(config.close)
        if polling:
            config.use_polling_edge_service(0)
        asyncio.run(config.init(wait_for_ready=5))
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        return config

    def test_every_api_key_is_polled_in_order_and_every_environments_features_are_held(self):
        for keys in (KEYS, [k.replace('*', '') for k in KEYS]):
            edge = _Edge(self)
            config = self._start(edge.url, keys)
            query = '&'.join(f'apiKey={_encoded(k)}' for k in keys)
            self.assertEqual(edge.targets, [f'/features?{query}&contextSha=0&sdk_version=2'])
            self.assertEqual(sorted(f['key'] for f in config.repository().extract_feature_state()),
                             ['fiona', 'ling', 'orm'])

    # conformance request-urls and request-urls.escapes: the host's query comes first, byte for byte, less any parameter
    # named as one of the SDK's
    def test_an_edge_url_with_a_query(self):
        hosts = {'tenant=a%20b&z=1&a=2&sdk_version=1': 'tenant=a%20b&z=1&a=2',
                 't=%7e%7E%41%2d%e0+x%20&flag&t=2': 't=%7e%7E%41%2d%e0+x%20&flag&t=2',
                 'apiKey=chago&x=1&&contextSha=9&xfeaturehub=userkey%3Duni&y=': 'x=1&y='}
        for path in ('/edge/', '/edge'):
            for query, kept in hosts.items():
                with self.subTest(path=path, query=query):
                    edge = _Edge(self)
                    url = f'{edge.url}{path}?{query}'
                    sdk = 'contextSha=0&sdk_version=2'
                    self._start(url, KEYS[:2])
                    self._start(url, KEYS[:1], polling=False)
                    self.assertEqual(FeatureUpdater(url, KEYS[0]).update('ling/orm', lock=True).outcome,
                                     FeatureUpdateOutcome.APPLIED)
                    self.assertEqual(edge.targets, [
                        f'/edge/features?{kept}&apiKey={_encoded(KEYS[0])}&apiKey={_encoded(KEYS[1])}&{sdk}',
                        f'/edge/features/{KEYS[0]}?{kept}&{sdk}',
                        f'/edge/features/{KEYS[0]}/ling%2Form?{kept}'])

    # characters a URL can't have are still encoded, and a query that is only the SDK's parameters leaves nothing behind
    def test_an_edge_url_with_an_unusual_query(self):
        for query, kept in {'tenant=a b&x=ห&t=%e0&50%&q[]={"a"}': 'tenant=a%20b&x=%E0%B8%AB&t=%e0&50%25&q%5B%5D=%7B%22a%22%7D&',
                            'sdk_version=1': '', '': ''}.items():
            edge = _Edge(self)
            self._start(f'{edge.url}/edge?{query}', KEYS[:1])
            FeatureUpdater(f'{edge.url}/edge?{query}', KEYS[0]).update('ling', lock=True)
            self.assertEqual(edge.targets, [
                f'/edge/features?{kept}apiKey={_encoded(KEYS[0])}&contextSha=0&sdk_version=2',
                f'/edge/features/{KEYS[0]}/ling' + (f'?{kept[:-1]}' if kept else '')])

    def test_updating_through_an_edge_url_with_a_query(self):
        key, encoded = 'ling/orm ?#%หลิง', 'ling%2Form%20%3F%23%25%E0%B8%AB%E0%B8%A5%E0%B8%B4%E0%B8%87'
        for path in ('/edge/', '/edge'):
            edge = _Edge(self)
            url = f'{edge.url}{path}?tenant=omu%26co&x=a+b'
            headers = {'X-Kwong': 'pastry', 'x-featurehub': 'userkey=chago'}
            config = FeatureHubConfig(url, KEYS[:1], headers=headers)
            self.addCleanup(config.close)
            for updater in (config.feature_updater(), FeatureUpdater(url, KEYS[0], headers=headers)):
                self.assertEqual(updater.update(key, value='tofu').outcome, FeatureUpdateOutcome.APPLIED)
            self.assertEqual(len(edge.received), 2)
            for method, target, sent, body in edge.received:
                self.assertEqual((method, target),
                                 ('PUT', f'/edge/features/{KEYS[0]}/{encoded}?tenant=omu%26co&x=a+b'))
                self.assertEqual((sent['x-kwong'], sent['content-type'], sent['x-featurehub']),
                                 ('pastry', 'application/json', None))
                self.assertEqual(json.loads(body), {'value': 'tofu'})

    # only an absent attribute is taken to be today or now
    def test_an_empty_list_never_matches_a_date(self):
        values = {'DATE': '2020-01-01', 'DATETIME': '2020-01-01T00:00:00Z'}
        conditionals = ('GREATER', 'NOT_EQUALS', 'EXCLUDES')
        features = [_f(f'{kind}-{conditional}', value='uni', strategies=[
            {'id': 's', 'value': 'juad', 'attributes': [
                {'conditional': conditional, 'fieldName': 'anniversary', 'type': kind, 'values': [value]}]}])
            for kind, value in values.items() for conditional in conditionals]
        config = self._start(_Edge(self, features).url, KEYS[:1])
        for feature in features:
            with self.subTest(feature['key']):
                absent, context = config.new_context().build_sync(), config.new_context()
                self.assertEqual(absent.feature(feature['key']).get_string, 'juad')
                for empty in ([], (), set(), [None]):
                    context.attribute_values('anniversary', empty).build_sync()
                    self.assertEqual(context.feature(feature['key']).get_string, 'uni')
                context.attribute_values('anniversary', None).build_sync()  # removed, so absent again
                self.assertEqual(context.feature(feature['key']).get_string, 'juad')


# conformance request-urls.fixture: every SDK sends exactly the same URLs, so that they share a CDN's cache. the fixture is
# an identical copy of featurehub-sdk-docs specs/fixtures/request_urls.json
class RequestUrlsFixtureTest(TestCase):
    def setUp(self):
        with open(os.path.join(os.path.dirname(__file__), 'fixtures', 'request_urls.json'), encoding='utf-8') as f:
            self.fixture = json.load(f)
        self.edge = _Edge(self)

    def _here(self, url, host):
        self.assertTrue(url.startswith(host))
        return self.edge.url + url[len(host):]

    # the targets the server receives while `call` runs
    def _sent(self, call):
        before = len(self.edge.received)
        call()
        return self.edge.targets[before:]

    def _build(self, config, context):
        ctx = config.new_context()
        for name, values in context.items():
            ctx.attribute_values(name, values)
        ctx.build_sync()

    def _check_built(self, entry):
        config = FeatureHubConfig(entry['host'], entry['api_keys'])
        self.assertEqual(config.get_or_create_edge_service()._streaming_thread._url, entry['stream'])
        config.use_polling_edge_service(0)
        self.assertEqual(config.edge_service_provider()(config.repository(), entry['api_keys'],
                                                        config.get_host())._request.url(), entry['poll'])
        self.assertEqual(config.feature_updater().url(entry['feature_key']), entry['update'])
        self.assertEqual(FeatureUpdater(entry['host'], entry['api_keys'][0]).url(entry['feature_key']), entry['update'])

    def test_edge(self):
        host = 'https://edge.example.com'
        self.assertGreater(len(self.fixture['edge']), 20)
        for entry in self.fixture['edge']:
            keys, client = entry['api_keys'], '*' in entry['api_keys'][0]
            if not entry['host'].startswith(host):  # it is the server's name that matters, so only what is built is checked
                with self.subTest(entry['name'], how='built'):
                    self._check_built(entry)
                continue

            def poll():
                config = FeatureHubConfig(self._here(entry['host'], host), keys)
                config.use_polling_edge_service(0)
                self.addCleanup(config.close)
                self._build(config, entry['context'])
                if client:  # building a context makes no request
                    asyncio.run(config.init(wait_for_ready=5))

            def stream():
                config = FeatureHubConfig(self._here(entry['host'], host), keys)
                self.addCleanup(config.close)
                self._build(config, entry['context'])
                asyncio.run(config.init(wait_for_ready=5))
                config.close()

            def update():
                config = FeatureHubConfig(self._here(entry['host'], host), keys)
                config.feature_updater().update(entry['feature_key'], lock=True)
                FeatureUpdater(self._here(entry['host'], host), keys[0]).update(entry['feature_key'], lock=True)
            with self.subTest(entry['name'], how='poll'):
                self.assertEqual(self._sent(poll), [entry['poll'][len(host):]])
                self.assertEqual(self.edge.received[-1][2]['x-featurehub'], entry['x_featurehub'])
            if 'stream' in entry and client:  # this SDK doesn't stream server evaluated keys
                with self.subTest(entry['name'], how='stream'):
                    self.assertEqual(self._sent(stream), [entry['stream'][len(host):]])
            if 'update' in entry:
                with self.subTest(entry['name'], how='update'):
                    self.assertEqual(self._sent(update), [entry['update'][len(host):]] * 2)

    def test_snapshots(self):
        host = 'https://my.app'
        self.assertGreater(len(self.fixture['snapshot']), 5)
        for entry in self.fixture['snapshot']:
            with self.subTest(entry['name']):
                self.assertEqual(snapshot_url(entry['url'], entry['context']), entry['request'])
                self.assertEqual(snapshot_url(entry['request'], {}), entry['request'])

                def poll():
                    config = FeatureHubConfig(features_url=self._here(entry['url'], host), send_context=True)
                    config.use_polling_edge_service(0)
                    self.addCleanup(config.close)
                    self._build(config, entry['context'])
                self.assertEqual(self._sent(poll), [entry['request'][len(host):]])

    # not in the fixture: the URL is as it is given, with no context to send or before there is one
    def test_a_snapshot_url_without_a_context(self):
        for query, sent in {'?': '?', '?&a=1&&b={|}%#top': '?&a=1&&b=%7B%7C%7D%25', '#top': ''}.items():
            for send_context in (True, False):
                config = FeatureHubConfig(features_url=f'{self.edge.url}/my/features/{query}', send_context=send_context)
                config.use_polling_edge_service(0)
                self.addCleanup(config.close)
                self.assertEqual(self._sent(lambda: asyncio.run(config.init(wait_for_ready=5))),
                                 [f'/my/features/{sent}'])
