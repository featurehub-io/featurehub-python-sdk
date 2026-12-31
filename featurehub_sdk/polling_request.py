import json
import logging
import threading
from dataclasses import dataclass
from enum import Enum
from hashlib import sha256
from typing import Callable, Dict, List, Optional, Tuple

import urllib3

from featurehub_sdk.edge_service import PROTOCOL_SDK_VERSION, _check_host_name, _edge_url, _env_seconds, _error_kind, \
    _error_trace, _loggable_url, _no_retries, _pool_manager, _request_headers, _request_within, _without_secrets, \
    minimum_server_poll_interval
from featurehub_sdk.featurehub_repository import FeatureHubRepository, _notify_current
from featurehub_sdk.version import sdk_version

log = logging.getLogger('featurehub_sdk')



class FetchOutcome(Enum):
    FEATURES = 'features'  # features were received and given to the repository
    STALE = 'stale'  # features were received, and the environment is stale (236): nothing more should be requested
    REJECTED = 'rejected'  # the key or environment was rejected (any 4xx): nothing more should be requested
    UNCHANGED = 'unchanged'  # 304, the features held are current
    FAILED = 'failed'  # a temporary failure (network, 5xx, a bad body): the next poll tries again
    DISCARDED = 'discarded'  # the response arrived after it was no longer wanted, so nothing was applied


@dataclass
class FetchResult:
    outcome: FetchOutcome
    # the polling interval FeatureHub asked for (the smallest pollInterval of the environments in a 200 or 236 body),
    # in seconds, or None if it asked for none. only meaningful with features
    poll_interval: Optional[int] = None
    status: Optional[int] = None
    # which of the request's contexts it was sent for (its context_number then)
    context_number: int = 0


# one GET of the features from FeatureHub Edge (featurehub-protocol.yaml featurehub_edge.polling): the URL, the
# headers, the ETag and the context it belongs to, and what the response means. it gives features to the repository,
# but has no threads or schedule of its own: PollingEdgeService decides when to fetch and what an outcome does to
# polling. its context and ETag may be changed from another thread while a fetch is in flight
class PollingRequest:
    # how long (in seconds) a request to the server may take before it is abandoned, overridden by
    # FEATUREHUB_POLLING_REQ_TIMEOUT
    TIMEOUT = 12.0

    @_without_secrets
    def __init__(self, edge_url: str, api_keys: List[str], repository: FeatureHubRepository,
                 headers: Optional[Dict[str, str]] = None):
        _check_host_name(edge_url)
        self._edge_url = edge_url
        self._api_keys = list(api_keys)
        self._repository = repository
        self._headers = dict(headers) if headers else {}
        self._lock = threading.Lock()
        self._context: Optional[str] = None
        self._sha_context: Optional[str] = None
        self._etag: Optional[str] = None
        # how many times the context has changed
        self._context_number = 0
        self._timeout = _env_seconds('FEATUREHUB_POLLING_REQ_TIMEOUT', self.TIMEOUT)
        self._http = _pool_manager(retries=_no_retries())

    # apiKey (each, in order), contextSha, sdk_version: featurehub-protocol.yaml featurehub_edge.query_parameters
    def url(self, sha_context: str = "0") -> str:
        return _edge_url(self._edge_url, '',
                         [('apiKey', key) for key in self._api_keys] +
                         [('contextSha', sha_context), ('sdk_version', PROTOCOL_SDK_VERSION)])

    @property
    def loggable_url(self) -> str:
        return _loggable_url(self._edge_url)

    # sets the x-featurehub header sent from now on, returning whether it changed. the ETag belongs to the old context
    # (a 304 for it would leave the old context's features), so a change clears it
    def change_context(self, header: Optional[str], attributes: Optional[Dict[str, List[str]]] = None) -> bool:
        with self._lock:
            if self._context == header:
                return False
            self._context = header
            self._sha_context = sha256(header.encode('utf-8')).hexdigest() if header else None
            self._etag = None
            self._context_number += 1
            return True

    # for a new connection: a 304 is for the features the last one had
    def forget_etag(self) -> None:
        with self._lock:
            self._etag = None

    @property
    def context_number(self) -> int:
        with self._lock:
            return self._context_number

    # the x-featurehub header sent, or None if no context has been set
    @property
    def context(self) -> Optional[str]:
        with self._lock:
            return self._context


    # fetches the features once. wanted() is asked once the response arrives: if it says no (polling was closed while
    # the request was in flight), nothing is applied. it is asked again as they are, so it must not wait for a lock
    def fetch(self, wanted: Callable[[], bool]) -> FetchResult:
        with self._lock:
            context, number = self._context, self._context_number
            sha_context = "0" if self._sha_context is None else self._sha_context
            etag = self._etag
        result = self._fetch(wanted, context, number, sha_context, etag)
        result.context_number = number
        return result

    def _fetch(self, wanted: Callable[[], bool], context: Optional[str], number: int, sha_context: str,
               etag: Optional[str]) -> FetchResult:
        url = self.url(sha_context)

        log.debug("polling %s", self.loggable_url)
        sdk_headers = {
            'X-SDK': 'Python',
            'X-SDK-Version': sdk_version
        }
        if etag:
            sdk_headers['if-none-match'] = etag
        if context:
            sdk_headers['x-featurehub'] = context
        headers = _request_headers(self._headers, sdk_headers)

        try:
            resp = _request_within(self._http, self._timeout, method='GET', url=url, headers=headers)
            log.debug("polling status %s", resp.status)

            # closed while the request was in flight, or the context changed: these features are for a context that
            # is no longer wanted, and applying them would serve them as the new context's
            if not wanted() or self.context_number != number:
                return FetchResult(FetchOutcome.DISCARDED, status=resp.status)

            if resp.status == 200 or resp.status == 236:
                features, poll_interval = self._read_features(json.loads(resp.data.decode('utf-8')))
                if not _notify_current(self._repository, lambda: not wanted() or self.context_number != number,
                                       'features', features):
                    if wanted():  # they are not the features of the context wanted now
                        self._repository.not_ready()
                    return FetchResult(FetchOutcome.DISCARDED, status=resp.status)

                # only keep the etag once the body has been processed, otherwise a bad body would be followed by
                # 304s for that etag and the features would never be fetched again. it belongs to the context it was
                # fetched for, so it isn't kept if the context changed while the request was in flight, and to its
                # connection, which may have been replaced while a listener was told
                with self._lock:
                    if 'etag' in resp.headers and wanted() and self._context_number == number:
                        self._etag = resp.headers['etag']

                # Cache-Control is for HTTP caches in front of Edge, never a polling interval: it is not read
                return FetchResult(FetchOutcome.STALE if resp.status == 236 else FetchOutcome.FEATURES,
                                   poll_interval=poll_interval, status=resp.status)
        except (ValueError, urllib3.exceptions.HTTPError) as err:
            # HTTPError is the base of all urllib3 errors, including failing to connect at all. ValueError covers
            # a body that isn't valid JSON/UTF-8. Either way it is transient, so the next poll tries again
            log.error("failed to poll featurehub: %s", _error_kind(err))
            return FetchResult(FetchOutcome.FAILED)
        except Exception as err:
            # anything else (unexpected response shape, a failing repository listener) must not stop polling either
            log.error("failed to process featurehub poll: %s", _error_trace(err))
            return FetchResult(FetchOutcome.FAILED)

        if 400 <= resp.status < 500:  # the key or environment is rejected (any 4xx, 429 included)
            return FetchResult(FetchOutcome.REJECTED, status=resp.status)
        if resp.status == 304:
            log.debug("featurehub features unchanged")
            return FetchResult(FetchOutcome.UNCHANGED, status=resp.status)
        if resp.status != 503:  # a 503 is dacha being busy, so just wait. anything else is likely transient too
            log.error("featurehub returned unexpected status %s", resp.status)
        return FetchResult(FetchOutcome.FAILED, status=resp.status)

    # we get returned an environment for each API key. together their features are one full set, so they are given to
    # the repository at once - one environment at a time would remove the features of the others. returns them, and the
    # smallest pollInterval the environments ask for (whole seconds, at least the minimum), or None
    @staticmethod
    def _read_features(data) -> Tuple[list, Optional[int]]:
        if not isinstance(data, list):
            raise ValueError(f"expected a list of environments, got {type(data).__name__}")
        features = []
        intervals = []
        for environment in data:
            if environment is None:
                continue
            # features absent or null means none. nothing else but a list does: taking it for one would remove them all
            found = environment.get('features') if isinstance(environment, dict) else False
            if found is not None and not isinstance(found, list):
                raise ValueError("expected each environment to have a list of features")
            features.extend(found or [])
            interval = environment.get('pollInterval')
            if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not float(interval).is_integer():
                continue
            if interval >= minimum_server_poll_interval():  # Edge never sends less, but something else might
                intervals.append(int(interval))
        log.debug("featurehub polling returned %s features", len(features))
        return features, min(intervals) if intervals else None
