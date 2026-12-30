# Feature snapshots (featurehub-sdk-docs specs/feature-snapshot-protocol.yaml encoding) and the SHA every FeatureHub SDK
# computes for a set of features (specs/featurehub-protocol.yaml encoding.sha).
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, List, Optional

from featurehub_sdk.edge_service import _loggable_key

FEATURE_TYPES = ('BOOLEAN', 'STRING', 'NUMBER', 'JSON')


# one entity tag in an If-None-Match list: quoted, when it may have commas in it, or anything else up to the next comma
_ENTITY_TAG = re.compile(r'\s*((?:W/)?"[^"]*"|[^,]*)[^,]*(?:,|$)')


class FeatureSnapshotFormatError(ValueError):
    """the data is not a feature snapshot (or an array of features): nothing is loaded"""


def _sha_input(features: Iterable[dict]) -> str:
    ordered = sorted(features, key=lambda f: str(f.get('id')).encode('utf-16-be', 'surrogatepass'))
    return "|".join(f"{f.get('id')}:{int(f.get('version'))}" for f in ordered)


def features_sha(features: Iterable[dict]) -> str:
    """the SHA of a set of features (featurehub-protocol.yaml encoding.sha): their ids and versions only, sorted by id
    (UTF-16 code unit order), as "<id>:<version>" joined with "|", then SHA-256 as 64 lowercase hex characters. the
    Redis store's sha; a snapshot's is snapshot_sha"""
    return hashlib.sha256(_sha_input(features).encode('utf-8')).hexdigest()


def snapshot_sha(features: Iterable[dict], evaluated: bool, header: Optional[str] = None) -> str:
    """the sha a snapshot carries (feature-snapshot-protocol.yaml encoding.snapshot_sha): the features' SHA input, then
    "|sendContext=true" (evaluated) or "|sendContext=false" (as delivered, strategies included), then, for a context,
    "|" and its x-featurehub header. so no two contexts, and neither form, share a sha"""
    text = _sha_input(features) + ("|sendContext=true" if evaluated else "|sendContext=false")
    if evaluated and header:
        text += "|" + header
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def etag_for(sha: str) -> str:
    """the ETag of a snapshot: its sha in double quotes (a strong entity tag), whatever its form
    (feature-snapshot-protocol.yaml encoding.etag)"""
    return f'"{sha}"'


def if_none_match_matches(header: Optional[str], etag: str) -> bool:
    """whether an If-None-Match header matches an ETag: any of its comma separated tags (a leading W/ is ignored) is
    * or equals the ETag exactly, quotes included"""
    if not header:
        return False
    for tag in _ENTITY_TAG.findall(header):
        tag = tag.strip()
        if tag.startswith('W/'):
            tag = tag[2:]
        if tag == '*' or tag == etag:
            return True
    return False


def is_version(version: Any) -> bool:
    """whether it can be a feature's version: a finite number"""
    return isinstance(version, (int, float)) and not isinstance(version, bool) and \
        (isinstance(version, int) or math.isfinite(version))


def are_strategies(strategies: Any) -> bool:
    """whether it can be a feature's strategies: a list of objects, whose attributes are lists of objects, or null"""
    if not strategies:
        return strategies is None or isinstance(strategies, list)
    return isinstance(strategies, list) and all(isinstance(s, dict) for s in strategies) and all(
        not s.get('attributes') or (isinstance(s['attributes'], list) and
                                    all(isinstance(a, dict) for a in s['attributes'])) for s in strategies)


def _decode_feature(feature: Any) -> dict:
    if not isinstance(feature, dict):
        raise FeatureSnapshotFormatError(f"a feature must be an object, not {type(feature).__name__}")
    for name in ('id', 'key'):
        if not isinstance(feature.get(name), str) or not feature.get(name):
            raise FeatureSnapshotFormatError(f"a feature needs a string {name}")
    version = feature.get('version')
    # required in a snapshot, and never defaulted to 0: the SHA, the update rule and change events all depend on it
    if not is_version(version):
        raise FeatureSnapshotFormatError(f"feature {_loggable_key(feature['key'])} needs a numeric version")
    if feature.get('type') not in FEATURE_TYPES:
        raise FeatureSnapshotFormatError(f"feature {_loggable_key(feature['key'])} has an invalid type")
    if not are_strategies(feature.get('strategies')):
        raise FeatureSnapshotFormatError(f"feature {_loggable_key(feature['key'])} has strategies that are not a "
                                         "list of strategies")
    decoded = dict(feature)
    decoded['version'] = int(version)
    return decoded


@dataclass
class FeatureSnapshot:
    """the features a snapshot server serves for one request, with their sha (snapshot_sha) and, when the snapshot
    server built it, its ETag. a snapshot read without a sha has none: a client never computes one"""
    features: List[dict] = field(default_factory=list)
    sha: Optional[str] = None
    etag: Optional[str] = None

    def to_dict(self) -> dict:
        data = {'features': copy.deepcopy(self.features)}
        if self.sha:
            data['sha'] = self.sha
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(',', ':'))

    @staticmethod
    def decode(data: Any) -> FeatureSnapshot:
        """reads a snapshot from a FeatureSnapshot, its JSON text, its decoded JSON (an object with `features` and an
        optional `sha`) or a bare array of features (which has no sha). anything else raises
        FeatureSnapshotFormatError"""
        if isinstance(data, FeatureSnapshot):
            return FeatureSnapshot([_decode_feature(f) for f in data.features], data.sha, data.etag)
        if isinstance(data, (bytes, bytearray)):
            data = data.decode('utf-8', errors='replace')
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                raise FeatureSnapshotFormatError("a snapshot must be JSON") from None
        sha = None
        if isinstance(data, dict):
            if not isinstance(data.get('features'), list):
                raise FeatureSnapshotFormatError("a snapshot needs a features array")
            sha = data.get('sha') if isinstance(data.get('sha'), str) else None
            data = data['features']
        if not isinstance(data, list):
            raise FeatureSnapshotFormatError(f"not a feature snapshot: {type(data).__name__}")
        return FeatureSnapshot([_decode_feature(f) for f in data], sha)
