import json
import unittest
from unittest import TestCase
from unittest.mock import MagicMock

from featurehub_sdk.client_context import InvalidContextError, map_evaluation_context
from featurehub_sdk.feature_snapshot import FeatureSnapshot, FeatureSnapshotFormatError, features_sha, \
    if_none_match_matches
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.snapshot_server import FeatureSnapshotServer, query_context


def _colour(strategies=True):
    feature = {'id': 'fv-colour', 'key': 'kwong-pastry', 'l': False, 'version': 3, 'type': 'STRING', 'value': 'blue',
               'fp': {'shop': 'omu&co'}}
    if strategies:
        feature['strategies'] = [{'id': 'nz', 'value': 'green',
                                  'attributes': [{'conditional': 'EQUALS', 'fieldName': 'country', 'type': 'STRING',
                                                  'values': ['nz']}]}]
    return feature


class ShaTest(TestCase):
    # featurehub-protocol.yaml encoding.sha.test_vectors
    def test_vectors(self):
        self.assertEqual(features_sha([]), 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855')
        self.assertEqual(features_sha([{'id': 'only', 'version': 0}]),
                         '03a55f20ac287349c236160cf813e321e0084e7c2cdef7cabf43374a85a971a8')
        self.assertEqual(features_sha([{'id': 'f3c1a2b4-1d2e-4c5b-9a8b-7c6d5e4f3a2b', 'version': 3},
                                       {'id': '0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d', 'version': 12},
                                       {'id': 'a0000000-0000-4000-8000-000000000000', 'version': 1}]),
                         'ffef4b48076b58be67b0abe8baa76b13915242208613701a2d3a8328e3eb4ef1')
        self.assertEqual(features_sha([{'id': 'f1', 'version': 2}, {'id': 'f2', 'version': 1}]),
                         '90efe21f27585227b23a9782d8aabd8b5139cda839df1a0b8b60fe4c6673c9fd')

    def test_the_repository_sha_follows_every_change(self):
        repo = FeatureHubRepository()
        self.assertEqual(repo.features_sha, features_sha([]))
        repo.notify('features', [{'id': 'f1', 'key': 'ling', 'version': 2, 'type': 'BOOLEAN', 'value': True},
                                 {'id': 'f2', 'key': 'orm', 'version': 1, 'type': 'BOOLEAN', 'value': True}])
        self.assertEqual(repo.features_sha, '90efe21f27585227b23a9782d8aabd8b5139cda839df1a0b8b60fe4c6673c9fd')
        repo.notify('delete_feature', {'id': 'f2', 'key': 'orm'})
        self.assertEqual(repo.features_sha, features_sha([{'id': 'f1', 'version': 2}]))


class DecodeTest(TestCase):
    def test_accepted_inputs(self):
        features = [{'id': 'f1', 'key': 'ling', 'l': False, 'version': 2, 'type': 'BOOLEAN', 'value': True}]
        # a snapshot without a sha has none: the reader never computes one
        for data in (FeatureSnapshot(features), json.dumps({'features': features}), {'features': features},
                     {'features': features, 'sha': 7}, features, json.dumps(features).encode('utf-8')):
            snapshot = FeatureSnapshot.decode(data)
            self.assertIsNone(snapshot.sha)
            self.assertEqual(snapshot.features[0]['key'], 'ling')
        self.assertEqual(FeatureSnapshot.decode({'features': features, 'sha': 'given'}).sha, 'given')

    def test_format_errors(self):
        for data in ('not json', '<html>chago</html>', 42, None, {'sha': 'x'}, {'features': {'key': 'ling'}},
                     [{'id': 'f1', 'key': 'ling', 'type': 'BOOLEAN'}],  # no version: never defaulted to 0
                     [{'id': 'f1', 'key': 'ling', 'version': None, 'type': 'BOOLEAN'}],
                     [{'id': 'f1', 'key': 'ling', 'version': 1, 'type': 'TOFU'}],
                     [{'key': 'ling', 'version': 1, 'type': 'BOOLEAN'}], ['ling']):
            with self.assertRaises(FeatureSnapshotFormatError, msg=repr(data)):
                FeatureSnapshot.decode(data)

    def test_a_format_error_leaves_the_repository_unchanged(self):
        repo = FeatureHubRepository()
        repo.notify('features', [_colour(False)])
        with self.assertRaises(ValueError):
            repo.load_feature_snapshot('{"features": "juad"}')
        self.assertEqual(repo.feature('kwong-pastry').get_string, 'blue')

    def test_roundtrip(self):
        server = FeatureHubRepository()
        server.notify('features', [_colour()])
        client = FeatureHubRepository()
        served = server.feature_snapshot(include_strategies=True)
        loaded = client.load_feature_snapshot(served.to_json())
        self.assertEqual(client.features_sha, server.features_sha)
        self.assertEqual(loaded.sha, served.sha)  # the sha the server sent, as it is
        self.assertTrue(client.is_ready())


class FeatureSnapshotFunctionTest(TestCase):
    def setUp(self):
        self.repo = FeatureHubRepository()
        self.repo.notify('features', [_colour(), {'id': 'fv-flag', 'key': 'always-wonder', 'version': 1,
                                                  'type': 'BOOLEAN', 'value': True, 'v': 'kept'}])

    def _feature(self, snapshot, key):
        return next(f for f in snapshot.features if f['key'] == key)

    # feature-snapshot-protocol.yaml evaluate-for-context
    def test_evaluates_for_the_context(self):
        nz = self._feature(self.repo.feature_snapshot({'country': 'nz'}), 'kwong-pastry')
        self.assertEqual(nz['value'], 'green')
        self.assertEqual(nz['v'], 'nz')
        self.assertNotIn('strategies', nz)
        self.assertEqual(nz['fp'], {'shop': 'omu&co'})
        au = self._feature(self.repo.feature_snapshot({'country': 'au'}), 'kwong-pastry')
        self.assertEqual(au['value'], 'blue')
        self.assertNotIn('v', au)
        # a feature without strategies is copied as it is, keeping its v
        self.assertEqual(self._feature(self.repo.feature_snapshot({'country': 'au'}), 'always-wonder')['v'], 'kept')

    # feature-snapshot-protocol.yaml snapshot-api-choice
    def test_the_choice_of_strategies(self):
        default = self._feature(self.repo.feature_snapshot(), 'kwong-pastry')
        self.assertNotIn('strategies', default)
        self.assertEqual(default['value'], 'blue')
        self.assertIn('strategies', self._feature(self.repo.feature_snapshot(include_strategies=True), 'kwong-pastry'))
        self.assertIn('strategies', self._feature(self.repo.feature_snapshot({}, include_strategies=True),
                                                  'kwong-pastry'))
        # with a context it is evaluated either way
        evaluated = self._feature(self.repo.feature_snapshot({'country': 'nz'}, include_strategies=True),
                                  'kwong-pastry')
        self.assertNotIn('strategies', evaluated)
        self.assertEqual(evaluated['value'], 'green')

    def test_a_snapshot_is_a_copy_with_the_repository_sha(self):
        snapshot = self.repo.feature_snapshot(include_strategies=True)
        snapshot.features[0]['value'] = 'char-siu'
        self.assertEqual(self.repo.feature('kwong-pastry').get_string, 'blue')
        # a snapshot's sha is never the features' own SHA, and differs by form and by context
        nz = self.repo.feature_snapshot({'country': 'nz'}).sha
        self.assertNotEqual(nz, self.repo.features_sha)
        self.assertNotEqual(nz, self.repo.feature_snapshot({'country': 'au'}).sha)
        self.assertNotEqual(self.repo.feature_snapshot().sha, self.repo.feature_snapshot(include_strategies=True).sha)
        self.assertEqual(self.repo.feature_snapshot({'country': 'nz', 'userkey': 'ling'}).sha,
                         self.repo.feature_snapshot({'userkey': 'ling', 'country': 'nz'}).sha)

    def test_interceptors_are_not_applied(self):
        interceptor = MagicMock()
        interceptor.intercepted_value.return_value = MagicMock()
        self.repo.register_interceptor(interceptor)
        self.assertEqual(self._feature(self.repo.feature_snapshot(), 'kwong-pastry')['value'], 'blue')

    def test_an_invalid_context_is_an_error(self):
        with self.assertRaises(InvalidContextError):
            self.repo.feature_snapshot({'country': {'name': 'nz'}})
        with self.assertRaises(InvalidContextError):
            self.repo.feature_snapshot({'tags': ['uni', {'x': 1}]})


class EvaluationContextTest(TestCase):
    def test_mapping(self):
        self.assertEqual(map_evaluation_context({'Country': 'th', 'targetingKey': 7, 'Fiona': 'tofu', 'none': None,
                                                 'SESSION': ['a', None, 'b']}),
                         {'userkey': ['7'], 'country': ['th'], 'Fiona': ['tofu'], 'session': ['a', 'b']})
        self.assertEqual(list(map_evaluation_context({'a': 1, 'UserKey': 'ling'})), ['userkey', 'a'])


class SnapshotServerTest(TestCase):
    def setUp(self):
        self.repo = FeatureHubRepository()
        self.server = FeatureSnapshotServer(self.repo)

    def test_no_features_yet_is_a_503(self):
        self.assertEqual(self.server.handle().status, 503)

    def test_200_and_304(self):
        self.repo.notify('features', [_colour()])
        response = self.server.handle('country=nz')
        self.assertEqual(response.status, 200)
        etag = self.repo.feature_snapshot({'country': 'nz'}).etag
        self.assertEqual(response.headers['ETag'], etag)
        self.assertEqual(self.server.handle('country=au', etag).status, 200)  # another context's ETag
        self.assertEqual(response.headers['Cache-Control'], 'no-cache')
        self.assertEqual(json.loads(response.body)['features'][0]['value'], 'green')
        # feature-snapshot-protocol.yaml conditional-304
        for header in (etag, 'W/' + etag, f'"other", {etag}', '*'):
            self.assertEqual(self.server.handle('country=nz', header).status, 304, header)
        self.assertEqual(self.server.handle('country=nz', '"other"').status, 200)

    # feature-snapshot-protocol.yaml server-empty-query
    def test_an_empty_query(self):
        self.repo.notify('features', [_colour()])
        self.assertNotIn('strategies', json.loads(self.server.handle().body)['features'][0])
        serving = FeatureSnapshotServer(self.repo, include_strategies_without_context=True)
        self.assertIn('strategies', json.loads(serving.handle('').body)['features'][0])
        self.assertNotIn('strategies', json.loads(serving.handle({'country': 'nz'}).body)['features'][0])

    def test_invalid_context_is_400(self):
        self.repo.notify('features', [_colour()])
        repo = MagicMock(wraps=self.repo)
        repo.readiness = self.repo.readiness
        repo.features_sha = self.repo.features_sha
        repo.feature_snapshot.side_effect = InvalidContextError("no")
        self.assertEqual(FeatureSnapshotServer(repo).handle('a=b').status, 400)

    def test_query_context(self):
        self.assertEqual(query_context('userkey=fred&country=nz&tags=a&tags=b&name=kwong+pastry&x=chago%20uni'),
                         {'userkey': 'fred', 'country': 'nz', 'tags': ['a', 'b'], 'name': 'kwong pastry',
                          'x': 'chago uni'})
        self.assertEqual(query_context({'tags': ['a', 'b'], 'userkey': 'fred'}), {'tags': ['a', 'b'], 'userkey': 'fred'})
        self.assertEqual(query_context(None), {})

    def test_a_server_evaluated_key_is_refused(self):
        config = MagicMock()
        config.get_api_keys.return_value = ['default/env/kornaphat']
        config.client_evaluated.return_value = False
        with self.assertRaises(ValueError):
            FeatureSnapshotServer(config)
        config.get_api_keys.return_value = ['default/env/ling*orm']
        config.client_evaluated.return_value = True
        FeatureSnapshotServer(config)

    def test_cors(self):
        self.repo.notify('features', [_colour()])
        server = FeatureSnapshotServer(self.repo, cors=True)
        self.assertEqual(server.handle().headers['Access-Control-Expose-Headers'], 'ETag')
        self.assertEqual(server.options().status, 204)

    def test_if_none_match(self):
        self.assertFalse(if_none_match_matches(None, '"a"'))
        self.assertTrue(if_none_match_matches(' W/"a" ', '"a"'))
        self.assertFalse(if_none_match_matches('a', '"a"'))


if __name__ == '__main__':
    unittest.main()
