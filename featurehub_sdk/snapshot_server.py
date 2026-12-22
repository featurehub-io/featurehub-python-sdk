# Serving feature snapshots from your own server to its own clients (feature-snapshot-protocol.yaml server), whatever
# web framework it uses: FeatureSnapshotServer.handle() turns a request's query parameters and If-None-Match header
# into the status, headers and body to answer with.
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Union
from urllib.parse import parse_qsl

from featurehub_sdk.client_context import InvalidContextError, Readiness
from featurehub_sdk.feature_snapshot import if_none_match_matches

CORS_HEADERS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Headers': '*',
    'Access-Control-Allow-Methods': 'GET, OPTIONS',
    'Access-Control-Expose-Headers': 'ETag',
}

Query = Union[None, str, bytes, Mapping[str, Union[str, Sequence[str]]], Sequence[tuple]]


@dataclass
class SnapshotResponse:
    status: int
    headers: Dict[str, str] = field(default_factory=dict)
    body: str = ''


# the evaluation context in a request's query parameters: a name given once is a string, a name repeated is a list
def query_context(query: Query) -> Dict[str, Union[str, List[str]]]:
    if not query:
        return {}
    if isinstance(query, bytes):
        query = query.decode('utf-8', errors='replace')
    if isinstance(query, str):
        # "+" and "%20" both decode as a space
        pairs = parse_qsl(query.lstrip('?'), keep_blank_values=True)
    elif isinstance(query, Mapping):
        pairs = []
        for name, values in query.items():
            if isinstance(values, (list, tuple)):
                pairs.extend((name, v) for v in values)
            else:
                pairs.append((name, values))
    else:
        pairs = list(query)
    context: Dict[str, List[str]] = {}
    for name, value in pairs:
        context.setdefault(name, []).append(value)
    return {name: values[0] if len(values) == 1 else values for name, values in context.items()}


class FeatureSnapshotServer:
    """answers your own server's feature requests (GET /features, or any path) from a FeatureHubConfig's features.

    The config MUST use a client evaluated API key (containing '*'), so it holds every feature's strategies and can
    evaluate them for each request's context: with a server evaluated key every client would get the server's own
    context's values. A config with a server evaluated key, or with a features_url and send_context (whose features are
    evaluated for its own context too), is refused (ValueError).

    A request with query parameters is evaluated for that context. For one with none, include_strategies_without_context
    chooses: False (the default) evaluates as for an empty context, so the clients get no strategies; True serves the
    features as they were delivered, strategies included, for clients that evaluate locally (a snapshot client with
    send_context=False sends no context, so from a server that leaves the default it gets every feature's default
    value). Serving strategies exposes every one of them and their values: only do it for clients you trust.

    cors adds the headers a browser on another origin needs (answer its OPTIONS preflight with options())."""

    def __init__(self, source, include_strategies_without_context: bool = False, cors: bool = False):
        repository = source.repository() if callable(getattr(source, 'repository', None)) else source
        if callable(getattr(source, 'client_evaluated', None)) and not source.client_evaluated():
            raise ValueError("a snapshot server needs a client evaluated API key (containing '*'), or a features_url "
                             "without send_context: otherwise every client would get the server's own context's values")
        self._repository = repository
        self._include_strategies = include_strategies_without_context
        self._cors = cors

    def _headers(self, headers: Dict[str, str]) -> Dict[str, str]:
        return {**CORS_HEADERS, **headers} if self._cors else headers

    def options(self) -> SnapshotResponse:
        """the answer to a browser's CORS preflight"""
        return SnapshotResponse(204, dict(CORS_HEADERS))

    def handle(self, query: Query = None, if_none_match: Optional[str] = None) -> SnapshotResponse:
        """query is the request's query string, or its parameters as a mapping (name -> value or list of values) or as
        (name, value) pairs; if_none_match is its If-None-Match header"""
        readiness = getattr(self._repository, 'readiness', None)
        if readiness in (Readiness.NotReady, Readiness.Failed) or not self._repository.is_ready():
            return SnapshotResponse(503, self._headers({'Content-Type': 'text/plain', 'Retry-After': '5'}),
                                    'features are not available yet')

        context = query_context(query)
        try:
            etag = self._repository.feature_snapshot_etag(context, self._include_strategies)
            if if_none_match_matches(if_none_match, etag):
                return SnapshotResponse(304, self._headers({'ETag': etag, 'Cache-Control': 'no-cache'}))
            snapshot = self._repository.feature_snapshot(context, self._include_strategies)
        except InvalidContextError as err:
            return SnapshotResponse(400, self._headers({'Content-Type': 'text/plain'}), str(err))

        return SnapshotResponse(200, self._headers({'Content-Type': 'application/json', 'ETag': snapshot.etag,
                                                    'Cache-Control': 'no-cache'}), snapshot.to_json())
