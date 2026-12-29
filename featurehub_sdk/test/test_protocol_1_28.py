# featurehub-protocol.yaml 1.28.0 and 1.28.1: each test names the conformance check or rule it is for
import asyncio
import contextlib
import io
from unittest import TestCase
from unittest.mock import patch

import redis

from featurehub_sdk.feature_store import FeatureStoreRefusedError, FeatureStoreTarget
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig, FeatureHubNotReadyError
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.polling_edge_service import PollingEdgeService
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again

SECRETS = ('pastrykey', 'tofu-pw', 'tofu-query', 'juad-header')
SERVER = 'default/ling/pastrykey'
CLIENT = 'default/ling/pastry*key-pastrykey'
URL = 'http://ling:tofu-pw@127.0.0.1:1/x?q=tofu-query'
BAD_URL = 'http://[ling:tofu-pw?q=tofu-query'
REDIS = 'redis://ling:tofu-pw@127.0.0.1:1/0'
HEADERS = {'X-Gateway': 'juad-header'}


# every error in the chain, those hidden by "from None" too
def _chain(err):
    found = []
    waiting = [err]
    while waiting:
        err = waiting.pop()
        if err is not None and not any(e is err for e in found):
            found.append(err)
            waiting += [err.__cause__, err.__context__, *getattr(err, 'exceptions', ())]
    return found


# what an error reporter that records local variables would send, less this file's own frames
def _recorded(err):
    text = []
    for error in _chain(err):
        text += [f'{type(error).__name__}: {error!r} {error}']
        tb = error.__traceback__
        while tb is not None:
            code = tb.tb_frame.f_code
            if code.co_filename != __file__:
                text += [f'{code.co_qualname} {name}={value!r}' for name, value in tb.tb_frame.f_locals.items()]
            tb = tb.tb_next
    return text


# assertRaises() removes the frames' local variables
def _raised(call):
    try:
        call()
    except Exception as err:
        return err
    return None


class StackTracesTest(TestCase):  # stack-traces
    def _check(self, error, call):
        with patch.dict('os.environ', clear=False) as env:
            for name in [n for n in env if n.startswith('FEATUREHUB_')]:
                del env[name]
            raised = _raised(call)
        self.assertIsInstance(raised, error)
        recorded = _recorded(raised)
        self.assertEqual([line for line in recorded if any(secret in line for secret in SECRETS)], [])
        return raised

    def test_creating_a_config(self):
        for name, error, call in (
                ('no key', TypeError, lambda: FeatureHubConfig(URL, [], headers=HEADERS)),
                ('no url', TypeError, lambda: FeatureHubConfig('', [SERVER])),
                ('mixed keys', TypeError, lambda: FeatureHubConfig(URL, [SERVER, CLIENT])),
                ('not text', TypeError, lambda: FeatureHubConfig(URL, [SERVER, 1])),
                ('bad url', ValueError, lambda: FeatureHubConfig(BAD_URL, [SERVER])),
                ('both', TypeError, lambda: FeatureHubConfig(URL, [SERVER], features_url=URL)),
                ('read only', ValueError, lambda: FeatureHubConfig.read_only(RedisFeatureStore(url=REDIS), SERVER)),
                ('read only, no environment', ValueError,
                 lambda: FeatureHubConfig.read_only(RedisFeatureStore(url=REDIS), 'pastrykey*'))):
            with self.subTest(name):
                self.assertTrue(str(self._check(error, call)))  # it still says what is wrong

    def test_choosing_a_connection(self):
        repository = FeatureHubRepository()
        for name, call in (
                ('no default', lambda: FeatureHubConfig(URL, [SERVER], headers=HEADERS).new_context()),
                ('init', lambda: asyncio.run(FeatureHubConfig(URL, [SERVER]).init())),
                ('snapshots', lambda: FeatureHubConfig(features_url=URL).new_context()),
                ('several keys', lambda: FeatureHubConfig(URL, [CLIENT, CLIENT + '2']).new_context()),
                ('streaming', lambda: StreamingEdgeClient(URL, [SERVER], repository, HEADERS)),
                ('polling', lambda: PollingEdgeService(URL, [SERVER], repository, 1, HEADERS))):
            with self.subTest(name):
                self._check(ValueError, call)

    def test_not_ready(self):
        for key in (SERVER, CLIENT):
            with self.subTest(key):
                config = FeatureHubConfig(URL, [key], headers=HEADERS)
                self.addCleanup(config.close)
                config.use_polling_edge_service(0)
                self._check(FeatureHubNotReadyError, lambda: asyncio.run(config.init(wait_for_ready=0.1)))
        hub = before._Hub(self, lambda handler: (403, b''))
        config = FeatureHubConfig(hub.url.replace('//', '//ling:tofu-pw@'), [SERVER])
        config.use_polling_edge_service(0)
        self._check(FeatureHubNotReadyError, lambda: asyncio.run(config.init(wait_for_ready=1)))

    def test_updating(self):
        self._check(ValueError, lambda: FeatureUpdater('', CLIENT))
        self._check(ValueError, lambda: FeatureUpdater(URL, ''))
        self._check(ValueError, lambda: FeatureUpdater(URL, CLIENT, HEADERS).update('ling'))

    def test_a_redis_store(self):
        self._check(ValueError, lambda: RedisFeatureStore(url='nothing://ling:tofu-pw@h'))
        self._check(ValueError, lambda: RedisFeatureStore(url=REDIS, refresh_interval=0))
        self._check(ValueError, lambda: RedisFeatureStore(redis.Redis.from_url(REDIS), refresh_interval=0))
        target = FeatureStoreTarget(FeatureHubRepository(), host=URL, api_key=SERVER)
        self._check(FeatureStoreRefusedError, lambda: asyncio.run(RedisFeatureStore(url=REDIS).attach(target)))
        self.assertNotIn('tofu', repr(FeatureStoreTarget(None, features_url=URL)))

    def test_the_applications_own_errors_are_as_they_were(self):
        def provider(*_):
            raise KeyError('chago')
        config = FeatureHubConfig(URL, [SERVER], edge_provider=provider)
        raised = _raised(config.new_context)
        self.assertIsInstance(raised, KeyError)
        frames, tb = [], raised.__traceback__
        while tb is not None:
            frames.append(tb.tb_frame.f_code.co_name)
            tb = tb.tb_next
        self.assertEqual(frames[-1], 'provider')


class NotAUrlTest(TestCase):  # stack-traces and urls-in-logs, with a host that is not a valid URL
    SECRETS = (*SECRETS, 'char-siu')
    HOSTS = ('ling:tofu-pw?q=tofu-query', '//ling:tofu-pw@/?q=tofu-query', 'http://ling:tofu-pw@h:char-siu/?q=tofu-query',
             'http://[ling:tofu-pw?q=tofu-query', 'http://ling:tofu-pw@[::char-siu]/?q=tofu-query',
             'http://ling:tofu-pw@h:99999/?q=tofu-query', 'http://ling:tofu-pw@/?q=tofu-query', 'kwong://ling:tofu-pw@h/',
             'http://ling:tofu-pw@char-siu char-siu/',
             'http://ling:tofu-pw@' + 'kwong' * 60 + '/', 'kwong', ' ',
             SERVER,
             'http://ling:tofu-pw@h\r\nX: char-siu/', 'http://ling:tofu-pw@หลิงหลิง..char-siu/')

    def setUp(self):
        before.LogsTest.setUp(self)
        self.output = io.StringIO()
        for redirect in (contextlib.redirect_stdout(self.output),
                         contextlib.redirect_stderr(self.output)):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def _use(self, host, how):
        if how == 'update':
            return FeatureUpdater(host, CLIENT, HEADERS, timeout=0.3).update('ling', value='kwong')
        if how == 'update url':
            return FeatureUpdater(host, CLIENT).url('ling')
        if how == 'snapshot':
            config = FeatureHubConfig(features_url=host, send_context=True, headers=HEADERS)
        else:
            config = FeatureHubConfig(host, [CLIENT if how == 'stream' else SERVER], headers=HEADERS)
        self.addCleanup(config.close)
        if how != 'stream':
            config.use_polling_edge_service(0)
        try:
            asyncio.run(config.init(wait_for_ready=0.1))
        finally:
            config.close()

    def test_nothing_secret_is_written(self):
        with patch('featurehub_sdk.polling_request.PollingRequest.TIMEOUT', 0.3), \
                patch('featurehub_sdk.snapshot_request.SnapshotRequest.TIMEOUT', 0.3):
            for how in ('poll', 'snapshot', 'stream', 'update', 'update url'):
                for host in self.HOSTS:
                    with self.subTest(how, host=host):
                        err = _raised(lambda: self._use(host, how))
                        logged, written = self.logs.getvalue(), self.output.getvalue()
                        for text in (self.logs, self.output):
                            text.truncate(0)
                            text.seek(0)
                        lines = [*logged.splitlines(), *written.splitlines(), *(_recorded(err) if err else [])]
                        self.assertEqual([line[:200] for line in lines if any(s in line for s in self.SECRETS)], [])
