# the requests a real HTTP server receives, and what the SDK makes of its answers: a mocked client can hide what is sent
import asyncio
import http.server
import json
import threading
from unittest import TestCase

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.feature_updater import FeatureUpdateOutcome, FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig

KEYS = ['default/ling/a1*b2', 'default/orm/c3*d4', 'default/fiona/e5*f6']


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
                if self.headers.get('accept') == 'text/event-stream' or '/features/' in self.path:
                    data = json.dumps(features or [_f('ling-orm')])
                    self._answer('text/event-stream', f'event: features\ndata: {data}\n\n'.encode(), stream=True)
                    edge.closing.wait(10)
                    self.close_connection = True
                    return
                keys = [p.split('=', 1)[1] for p in self.path.split('?', 1)[1].split('&') if p.startswith('apiKey=')]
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

    # and the keys are sent as they were given: "/" and "*" aren't encoded
    def test_every_api_key_is_polled_in_order_and_every_environments_features_are_held(self):
        for keys in (KEYS, [k.replace('*', '') for k in KEYS]):
            edge = _Edge(self)
            config = self._start(edge.url, keys)
            query = '&'.join(f'apiKey={k}' for k in keys)
            self.assertEqual(edge.targets, [f'/features?{query}&contextSha=0&sdk_version=2'])
            self.assertEqual(sorted(f['key'] for f in config.repository().extract_feature_state()),
                             ['fiona', 'ling', 'orm'])

    # the host's query comes first and unchanged, less any parameter the SDK sends itself
    def test_an_edge_url_with_a_query(self):
        for path in ('/edge/', '/edge'):
            for query in ('tenant=omu%26co&x=a+b', 'tenant=omu%26co&sdk_version=1&contextSha=9&x=a+b'):
                with self.subTest(path=path, query=query):
                    edge = _Edge(self)
                    url = f'{edge.url}{path}?{query}'
                    sdk = 'contextSha=0&sdk_version=2'
                    self._start(url, KEYS[:2])
                    self._start(url, KEYS[:1], polling=False)
                    self.assertEqual(edge.targets, [
                        f'/edge/features?tenant=omu%26co&x=a+b&apiKey={KEYS[0]}&apiKey={KEYS[1]}&{sdk}',
                        f'/edge/features/{KEYS[0]}?tenant=omu%26co&x=a+b&{sdk}'])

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
