# featurehub-protocol.yaml 1.27.0: each test names the conformance check or rule it is for
import asyncio
import contextlib
import io
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from featurehub_sdk.client_context import Readiness
from featurehub_sdk.featurehub_config import FeatureHubNotReadyError
from featurehub_sdk.polling_request import PollingRequest
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test import test_protocol_1_23 as errors
from featurehub_sdk.test import test_protocol_1_25 as yamls
from featurehub_sdk.test.test_protocol_1_13 import _header
from featurehub_sdk.test.test_protocol_1_25 import _orm


class EarlyAnswerTest(TestCase):  # early-context-features
    # a request is made as soon as the context has changed, and is answered if it can be before the change goes on
    def test_answered_before_the_repository_is_stale(self):
        for passive in (True, False):
            with self.subTest(passive=passive):
                hub = before._Hub(self)
                config = before._polling(self, hub, interval=30, passive=passive)
                context = _orm(config).build_sync()
                edge, original = config.get_or_create_edge_service(), PollingRequest.change_context

                def change(request, *args):
                    changed = original(request, *args)
                    early = threading.Thread(target=request.fetch, args=(lambda: True,), daemon=True)
                    early.start()
                    early.join(0.5)
                    self.early = early
                    return changed
                with patch.object(PollingRequest, 'change_context', change):
                    context.attribute_values('plan', 'paid').build_sync()
                self.early.join(5)
                self.assertEqual(config.repository().readiness, Readiness.Ready)
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                self.assertIs(config.get_or_create_edge_service(), edge)

    # the scheduled poll's request comes between them: it is the change's request too, and there is no other
    def test_the_scheduled_poll_is_the_changes_request(self):
        hub = before._Hub(self)
        config = before._polling(self, hub, interval=30)
        context = _orm(config).build_sync()
        edge, original, fetching = config.get_or_create_edge_service(), PollingRequest.fetch, threading.Event()
        changed, change_context = threading.Event(), PollingRequest.change_context

        def fetch(request, wanted):  # the worker has decided to fetch, and is about to read the context
            fetching.set()
            changed.wait(5)
            return original(request, wanted)

        def change(request, *args):
            result = change_context(request, *args)
            changed.set()
            time.sleep(0.3)
            return result
        with patch.object(PollingRequest, 'fetch', fetch), patch.object(PollingRequest, 'change_context', change):
            with edge._cond:
                edge._request_fetch()
            self.assertTrue(fetching.wait(5))
            context.attribute_values('plan', 'paid').build_sync()
        self.assertEqual(hub.contexts, [_header('free'), _header('paid')])
        self.assertEqual(config.repository().readiness, Readiness.Ready)
        self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))


class ReplacedTest(TestCase):  # transport.replaced_connection
    def _config(self):
        self.down = False
        answer = before._Hub(self).answer
        self.hub = before._Hub(self, lambda handler: (503, b'') if self.down else answer(handler))
        return before._polling(self, self.hub)

    WAYS = {'mode': lambda config: config.use_polling_edge_service(0),
            'provider': lambda config: config.edge_service_provider(config.edge_service_provider())}

    # the features held are the free plan's until the new connection has brought the paid plan's
    def test_the_plan_changes_with_no_connection_and_the_request_fails(self):
        for how, replace in self.WAYS.items():
            with self.subTest(how):
                config = self._config()
                context = _orm(config).build_sync()
                replace(config)
                self.down = True
                context.attribute_values('plan', 'paid').build_sync()
                self.assertEqual(config.repository().readiness, Readiness.Stale)
                self.down = False
                context.build_sync()
                self.assertEqual(config.repository().readiness, Readiness.Ready)
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))
                self.assertEqual(self.hub.contexts, [_header('free')] + [_header('paid')] * 2)

    # replaced after a change of context asked for the connection, and before it used it
    def test_the_old_one_is_not_started_again_by_a_change(self):
        for how in (*self.WAYS, 'closed'):
            with self.subTest(how):
                config = self._config()
                context = _orm(config).build_sync()
                old = config.get_or_create_edge_service()
                original = old.context_change

                async def change(*args):
                    if how == 'closed':
                        config.close()
                    else:
                        self.WAYS[how](config)
                        await config.init()
                    await original(*args)
                old.context_change = change
                context.attribute_values('plan', 'paid').build_sync()
                paid = [] if how == 'closed' else [_header('paid')]
                self.assertEqual(self.hub.contexts, [_header('free')] + paid)
                self.assertEqual(config.repository().readiness, Readiness.Ready if paid else Readiness.Stale)

    # only the connection is closed, with the config still open: polling_transport.context_changed
    def test_closed_on_its_own_makes_one_request(self):
        config = self._config()
        context = _orm(config).build_sync()
        config.get_or_create_edge_service().close()
        context.attribute_values('plan', 'paid').build_sync()
        self.assertEqual(self.hub.contexts, [_header('free'), _header('paid')])
        self.assertTrue(config.get_or_create_edge_service().cancelled)

    # what_reconnects, as the README says
    def test_what_reconnects(self):
        for passive in (True, False):
            for what in ('read', 'build', 'init'):
                with self.subTest(what, passive=passive):
                    config = self._config()
                    context = _orm(config).build_sync()
                    config.use_polling_edge_service(30, passive=passive)
                    if what == 'read':
                        context.feature('ling-orm')
                    elif what == 'build':
                        context.build_sync()
                    else:
                        asyncio.run(config.init())
                    time.sleep(0.15)
                    self.assertEqual(len(self.hub.contexts), 1 if what == 'read' and not passive else 2)


class InitialisedAgainTest(TestCase):  # after a first try that failed, with no close between
    def test_with_the_plan_changed_meanwhile(self):
        for interval, passive in ((0, False), (0, True), (0.05, False), (0.05, True)):
            with self.subTest(interval=interval, passive=passive):
                down = [True]
                answer = before._Hub(self).answer
                hub = before._Hub(self, lambda handler: (503, b'') if down else answer(handler))
                config = before._polling(self, hub, interval=interval, passive=passive)
                context = _orm(config)
                context.build_sync()
                with self.assertRaises(FeatureHubNotReadyError):
                    asyncio.run(config.init(wait_for_ready=0.2))
                context.attribute_values('plan', 'paid').build_sync()
                edge = config.get_or_create_edge_service()
                time.sleep(0.1)
                down.clear()
                asyncio.run(config.init(wait_for_ready=3))
                self.assertIs(config.get_or_create_edge_service(), edge)
                self.assertEqual(context.feature('ling-orm').get_string, _header('paid'))


# errors-in-logs and urls-in-logs, with what is written to standard output and error too
class _WithOutput:
    def setUp(self):
        super().setUp()
        self.output = io.StringIO()
        for redirect in (contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output)):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def _check(self, what, *found):
        output = self.output.getvalue()
        self.output.truncate(0)
        self.output.seek(0)
        super()._check(what, *found, output)


class LogsOutputTest(_WithOutput, before.LogsTest):
    pass


class ErrorsOutputTest(_WithOutput, errors.ErrorsInLogsTest):
    pass


class YamlOutputTest(_WithOutput, yamls.YamlErrorsTest):
    pass
