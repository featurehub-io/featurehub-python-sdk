# featurehub-sdk-docs: featurehub-protocol.yaml 1.3.0 - 1.4.0, rollout-strategies.yaml 1.3.0 - 2.0.0 and
# feature-snapshot-protocol.yaml 2.1.0
import os
import unittest
from unittest import TestCase
from unittest.mock import MagicMock, patch

from featurehub_sdk.client_context import ClientContext, RolloutStrategy, RolloutStrategyAttribute, \
    map_evaluation_context, wire_attributes, x_featurehub_header
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.semver import SemVer, SemVerRange
from featurehub_sdk.snapshot_server import FeatureSnapshotServer
from featurehub_sdk.strategy_matchers import ApplyFeature, MatcherRegistry
from featurehub_sdk.streaming_edge_service import _StreamingThread
from featurehub_sdk.test.test_streaming_edge_service import _run_until_waits, _sse_response, _long_connections, \
    _non_bye_calls


def _match(field_type, conditional, values, supplied) -> bool:
    attr = RolloutStrategyAttribute({'type': field_type, 'conditional': conditional, 'values': values,
                                     'fieldName': 'ormkorn_app'})
    return MatcherRegistry().find_matcher(attr).match(supplied, attr)


# rollout-strategies.yaml 2.0.0 matchers.SEMANTIC_VERSION
class SemVerTest(TestCase):
    def test_a_missing_minor_or_patch_is_0_with_an_optional_v(self):
        self.assertEqual(SemVer.parse('2'), SemVer.parse('2.0.0'))
        self.assertEqual(SemVer.parse('v2.0'), SemVer.parse('2.0.0'))

    def test_anything_else_is_not_a_version(self):
        for text in ('1.2.3.4', '01.2.3', '1.2.03', ' 1.2.3', '1.2.3 ', '1.2.3\n', '1.2.x', 'x.y', '', '1.2-beta',
                     'kwong', '１.2.3'):
            self.assertIsNone(SemVer.parse(text), text)

    def test_precedence(self):
        def cmp(a, b):
            return SemVer.parse(a).compare(SemVer.parse(b))
        self.assertEqual(cmp('1.2.3-beta', '1.2.3'), -1)
        self.assertEqual(cmp('1.2.3-beta.2', '1.2.3-beta.10'), -1)
        self.assertEqual(cmp('1.2.3-1', '1.2.3-alpha'), -1)
        self.assertEqual(cmp('1.2.3-alpha', '1.2.3-alpha.1'), -1)
        self.assertEqual(cmp('1.2.3+lingling', '1.2.3'), 0)
        self.assertEqual(cmp('1.10.0', '1.9.0'), 1)

    def test_ranges(self):
        def sat(version, text):
            return SemVerRange.parse(text).test(SemVer.parse(version))
        for version, text, result in (
                ('1.9.9', '^1.2', True), ('2.0.0', '^1.2', False),
                ('0.2.5', '^0.2.3', True), ('0.3.0', '^0.2.3', False),
                ('0.0.3', '^0.0.3', True), ('0.0.4', '^0.0.3', False),
                ('1.2.9', '~1.2', True), ('1.3.0', '~1.2', False), ('1.2.4', '~ 1.2.3', True),
                ('1.5.0', '>=1.0.0 <2.0.0', True), ('2.0.0', '>=1.0.0 <2.0.0', False),
                ('2.3.4', '1.2.3 - 2.3.4', True), ('2.3.5', '1.2.3 - 2.3.4', False), ('2.3.9', '1.2 - 2.3', True),
                ('3.1.0', '1.x || >=3.0.0', True), ('2.0.0', '1.x || >=3.0.0', False),
                ('1.2.7', '1.2.*', True), ('7.0.0', '*', True), ('7.0.0', '', True),
                ('1.3.0', '> 1.2', True), ('1.2.9', '> 1.2', False), ('1.2.9', '<=1.2', True),
                ('1.2.3', '=1.2.3', True), ('1.2.3', 'v1.2.3', True), ('1.2.3', '1.2.3+build', True),
                # a pre-release only where a comparator in the same set names its release
                ('1.2.3-beta.1', '^1.2.0', False), ('1.2.3-beta.10', '>=1.2.3-beta.2', True),
                ('2.0.0-rc.1', '>=1.2.3-beta.2', False), ('1.2.3-beta.3', '~1.2.3-beta.2', True)):
            self.assertEqual(sat(version, text), result, (version, text))

    def test_node_semver_rejects_these(self):
        for text in ('not a range', '1.2.3.4', '>=kwong', '^01.2'):
            self.assertIsNone(SemVerRange.parse(text), text)

    # rollout-strategies.yaml matchers.matcher_vectors (SEMANTIC_VERSION)
    def test_the_specification_vectors(self):
        for conditional, values, supplied, result in (
                ('EQUALS', ['1.2'], '1.2', True),
                ('EQUALS', ['2.0'], '2.0.0', True),
                ('EQUALS', ['1.2.3'], '1.2.3-beta', False),
                ('GREATER', ['1.2'], '1.2.3-beta', True),
                ('NOT_EQUALS', ['1.10.0', '1.2.0'], '1.10.0', False),
                ('NOT_EQUALS', ['1.2.3'], 'x.y', False),
                ('INCLUDES', ['^1.2.0'], '1.3.0', True),
                ('INCLUDES', ['^1.2.0'], '1.2.3-beta.1', False),
                ('INCLUDES', ['>=1.2.3-beta.2'], '1.2.3-beta.10', True),
                ('INCLUDES', ['1.2'], '1.2.3', True),
                ('EQUALS', ['1.2'], '1.2.3', False),
                ('EXCLUDES', ['1.x || >=3.0.0'], '2.0.0', True)):
            self.assertEqual(_match('SEMANTIC_VERSION', conditional, values, supplied), result,
                             (conditional, values, supplied))

    def test_values_that_are_not_versions_or_ranges_are_ignored(self):
        self.assertTrue(_match('SEMANTIC_VERSION', 'NOT_EQUALS', ['chago'], '1.2.3'))
        self.assertTrue(_match('SEMANTIC_VERSION', 'EXCLUDES', ['not a range'], '1.2.3'))
        self.assertTrue(_match('SEMANTIC_VERSION', 'INCLUDES', ['not a range', '1.x'], '1.2.3'))
        self.assertFalse(_match('SEMANTIC_VERSION', 'EXCLUDES', ['^1.0.0'], 'tofu'))  # not a version never matches
        for conditional in ('STARTS_WITH', 'ENDS_WITH', 'REGEX'):
            self.assertFalse(_match('SEMANTIC_VERSION', conditional, ['1'], '1.2.3'), conditional)


# rollout-strategies.yaml 2.0.0 matchers.NUMBER and matcher_vectors (NUMBER)
class NumberTest(TestCase):
    def test_the_specification_vectors(self):
        for conditional, values, supplied, result in (
                ('EQUALS', [1, 2], '1.0', True),
                ('GREATER', [10], '12abc', False),
                ('EQUALS', [1000], '1e3', False),
                ('EQUALS', ['1e3'], 1000, False),
                ('STARTS_WITH', [1, 2], '100.0', False),
                ('EXCLUDES', [1, 2], 0, False),
                ('EQUALS', ['2.50'], 2.5, True),
                ('EQUALS', [0.1], '0.10000000000000001', True),
                ('NOT_EQUALS', [0.1], '0.1', False),
                ('EQUALS', [0.3], 0.30000000000000004, False),
                ('NOT_EQUALS', [1, 2], 'abc', False)):
            self.assertEqual(_match('NUMBER', conditional, values, supplied), result, (conditional, values, supplied))

    def test_string_conditionals_never_match(self):
        for conditional in ('INCLUDES', 'EXCLUDES', 'STARTS_WITH', 'ENDS_WITH', 'REGEX'):
            self.assertFalse(_match('NUMBER', conditional, [1], 10), conditional)
            self.assertFalse(_match('NUMBER', conditional, [], 10), conditional)

    # rollout-strategies.yaml 2.0.0: EQUALS / NOT_EQUALS are "one of" / "none of" the values for every type
    def test_not_equals_is_none_of_the_values(self):
        self.assertFalse(_match('STRING', 'NOT_EQUALS', ['ling', 'orm'], 'ling'))
        self.assertFalse(_match('STRING', 'NOT_EQUALS', ['ling', 'orm'], 'orm'))
        self.assertTrue(_match('STRING', 'NOT_EQUALS', ['ling', 'orm'], 'fiona'))
        self.assertTrue(_match('STRING', 'REGEX', ['1'], '10'))  # a search
        self.assertFalse(_match('STRING', 'REGEX', ['^1$'], '10'))


def _attribute_matches(field_type, conditional, values, supplied) -> bool:
    strategy = RolloutStrategy({'id': 's', 'value': True, 'attributes': [
        {'fieldName': 'roles', 'type': field_type, 'conditional': conditional, 'values': values}]})
    ctx = ClientContext(MagicMock()).attribute_values('roles', supplied)
    return ApplyFeature().apply([strategy], 'k', 'fv', ctx).matched


# rollout-strategies.yaml 2.0.0 algorithm.attributes_match: elements that don't convert are dropped, NOT_EQUALS and
# EXCLUDES need every element
class ListsTest(TestCase):
    def test_the_specification_vectors(self):
        for field_type, conditional, values, supplied, result in (
                ('STRING', 'EXCLUDES', ['admin'], ['admin', 'viewer'], False),
                ('STRING', 'EXCLUDES', ['admin'], ['viewer', 'editor'], True),
                ('STRING', 'NOT_EQUALS', ['nz'], ['au', 'nz'], False),
                ('STRING', 'EQUALS', ['nz'], ['au', 'nz'], True),
                ('STRING', 'EXCLUDES', ['admin'], [], False),
                ('NUMBER', 'EQUALS', [5], ['abc', 5], True),
                ('NUMBER', 'NOT_EQUALS', [5], ['abc', 5], False),
                ('NUMBER', 'NOT_EQUALS', [5], ['abc', 6], True),
                ('NUMBER', 'NOT_EQUALS', [5], ['abc'], False),
                ('NUMBER', 'EXCLUDES', [5], [6, 7], False),
                ('SEMANTIC_VERSION', 'EXCLUDES', ['^1.0.0'], ['2.0.0', '1.5.0'], False),
                ('SEMANTIC_VERSION', 'EXCLUDES', ['^1.0.0'], ['2.0.0', 'x.y'], True),
                ('BOOLEAN', 'NOT_EQUALS', [True], [False, True], False),
                ('BOOLEAN', 'NOT_EQUALS', [], [False], False),
                ('DATE', 'EQUALS', ['2020-06-15'], ['bogus'], False),
                ('DATE', 'NOT_EQUALS', ['2020-06-15'], ['bogus', '2020-06-16'], True),
                ('IP_ADDRESS', 'NOT_EQUALS', ['10.0.0.0/8'], ['192.168.1.1', '10.1.2.3'], False),
                ('IP_ADDRESS', 'EXCLUDES', ['10.0.0.0/8'], ['::1', '192.168.1.1'], True)):
            self.assertEqual(_attribute_matches(field_type, conditional, values, supplied), result,
                             (field_type, conditional, values, supplied))

    def test_a_date_that_does_not_convert_is_not_replaced_by_now(self):
        # an absent date is today (so GREATER 2000-01-01 matches), but one that doesn't convert is dropped
        self.assertTrue(ApplyFeature().apply([RolloutStrategy({'id': 's', 'value': True, 'attributes': [
            {'fieldName': 'launch', 'type': 'DATE', 'conditional': 'GREATER', 'values': ['2000-01-01']}]})],
            'k', 'fv', ClientContext(MagicMock()).user_key('kornaphat')).matched)
        self.assertFalse(_attribute_matches('DATE', 'GREATER', ['2000-01-01'], ['keep silent']))


# rollout-strategies.yaml 2.0.0 matchers.BOOLEAN: only a boolean, or "true" / "false" in any case
class BooleanTest(TestCase):
    def test_the_specification_vectors(self):
        self.assertFalse(_match('BOOLEAN', 'EQUALS', [False], 'x'))
        self.assertTrue(_match('BOOLEAN', 'EQUALS', [True], 'TRUE'))
        self.assertTrue(_match('BOOLEAN', 'EQUALS', [False], 'False'))
        self.assertFalse(_match('BOOLEAN', 'GREATER', ['true'], 'true'))
        for not_a_boolean in ('yes', '1', ' true', 1, ''):
            self.assertFalse(_match('BOOLEAN', 'NOT_EQUALS', [True], not_a_boolean), not_a_boolean)
        self.assertTrue(_match('BOOLEAN', 'EQUALS', ['tofu', 'TRUE'], True))  # values that aren't booleans are ignored


# featurehub-protocol.yaml 1.3.0 / rollout-strategies.yaml 1.3.0: fhubWhenActive is withdrawn, an ordinary name
class FhubWhenActiveWithdrawnTest(TestCase):
    def test_a_context_key_of_that_name_passes_through_unchanged(self):
        ctx = ClientContext(MagicMock()).attribute_values('fhubWhenActive', 'juad')
        self.assertEqual(ctx.get_attr_values('fhubWhenActive'), ['juad'])
        self.assertEqual(x_featurehub_header({'fhubWhenActive': ['juad'], 'country': ['th']}),
                         'country=th,fhubWhenActive=juad')
        self.assertEqual(wire_attributes({'fhubWhenActive': ['juad']}), {'fhubWhenActive': ['juad']})
        self.assertEqual(map_evaluation_context({'FhubWhenActive': 'juad'}), {'FhubWhenActive': ['juad']})

    def test_a_strategy_attribute_of_that_name_is_matched_against_the_context(self):
        strategy = RolloutStrategy({'id': 's', 'value': True, 'attributes': [
            {'fieldName': 'fhubWhenActive', 'type': 'STRING', 'conditional': 'EQUALS', 'values': ['char-siu']}]})
        apply = ApplyFeature()
        matched = lambda ctx: apply.apply([strategy], 'k', 'fv', ctx).matched
        self.assertFalse(matched(ClientContext(MagicMock()).user_key('lingling')))
        self.assertTrue(matched(ClientContext(MagicMock()).attribute_values('fhubWhenActive', 'char-siu')))


# feature-snapshot-protocol.yaml 2.1.0 encoding.etag: "<sha>" for every snapshot, never a clock part
class SnapshotEtagTest(TestCase):
    NZ = '5da6ce2616ad4cb03d94d3308a7557f2805d2de9624a63985ab267e449641876'

    def _repo(self):
        repo = FeatureHubRepository()
        repo.notify('features', [
            {'id': 'f1', 'key': 'ling', 'version': 2, 'type': 'BOOLEAN', 'value': False,
             'strategies': [{'id': 's1', 'value': True, 'attributes': [
                 {'fieldName': 'launch', 'type': 'DATETIME', 'conditional': 'GREATER_EQUALS',
                  'values': ['2026-12-01T09:00:00Z']},
                 {'fieldName': 'fhubWhenActive', 'type': 'DATETIME', 'conditional': 'GREATER_EQUALS',
                  'values': ['2026-12-01T09:00:00Z']}]}]},
            {'id': 'f2', 'key': 'orm', 'version': 1, 'type': 'BOOLEAN', 'value': True}])
        return repo

    def test_the_etag_is_the_sha_whatever_the_strategies(self):
        repo = self._repo()
        self.assertEqual(repo.feature_snapshot({'country': 'nz'}).etag, f'"{self.NZ}"')
        self.assertEqual(repo.feature_snapshot_etag({'country': 'nz'}), f'"{self.NZ}"')
        self.assertEqual(repo.feature_snapshot().etag,
                         '"2eb34db18f7d62cee6c8dd3aa234034598a667982b8d9831bee7bba2c4c33852"')
        self.assertEqual(repo.feature_snapshot(include_strategies=True).etag,
                         '"e17b012d96433267fa3dc02316845226adbdb7d82bcb69f987617f178be3f482"')

    def test_304_on_the_sha(self):
        server = FeatureSnapshotServer(self._repo())
        first = server.handle('country=nz')
        self.assertEqual(first.headers['ETag'], f'"{self.NZ}"')
        self.assertEqual(server.handle('country=nz', f'"{self.NZ}"').status, 304)


# featurehub-protocol.yaml 1.3.1 featurehub_edge.streaming.heartbeat
class HeartbeatTest(TestCase):
    HEARTBEAT = 'event: ack\ndata: "❤️"\n\n'.encode('utf-8')

    def test_a_heartbeat_is_ignored_and_keeps_the_last_event_id(self):
        repo = MagicMock()
        with patch.dict(os.environ, {}, clear=True):
            thread = _long_connections(_StreamingThread("http://localhost/", ["key"], repo))
        body = b'id: 7\nevent: features\ndata: []\n\n' + self.HEARTBEAT * 3
        _run_until_waits(thread, [_sse_response(body), _sse_response(self.HEARTBEAT), _sse_response(b"")], 3)
        # each stream's end tells the repository the connection went (bye); the heartbeats tell it nothing
        self.assertEqual([c.args[0] for c in _non_bye_calls(repo)], ['features'])
        requests = thread._http.request.call_args_list
        self.assertEqual(requests[1].kwargs['headers']['Last-Event-ID'], '7')
        self.assertEqual(requests[2].kwargs['headers']['Last-Event-ID'], '7')
        self.assertFalse(thread.stopped or thread.failed)

    def test_a_heartbeat_shows_the_connection_works(self):
        with patch.dict(os.environ, {}, clear=True):
            thread = _long_connections(_StreamingThread("http://localhost/", ["key"], MagicMock()))
        delays = _run_until_waits(thread, [_sse_response(b""), _sse_response(self.HEARTBEAT), _sse_response(b"")], 3)
        self.assertEqual(delays, [1.0, 1.0, 2.0])


if __name__ == '__main__':
    unittest.main()
