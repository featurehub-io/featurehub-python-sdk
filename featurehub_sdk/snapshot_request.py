import logging
import threading
from typing import Callable, Dict, List, Optional
from urllib.parse import quote, unquote_plus, urlsplit, urlunsplit

import urllib3

from featurehub_sdk.edge_service import _env_seconds, _no_retries, _pool_manager, _request_headers, _request_within
from featurehub_sdk.feature_snapshot import FeatureSnapshot, FeatureSnapshotFormatError, etag_for
from featurehub_sdk.polling_request import FetchOutcome, FetchResult

log = logging.getLogger('featurehub_sdk')


def _encode(value: str) -> str:
    return quote(value, safe="-_.!~*'()")


# the URL of a request for a context: the url's own query parameters (less any that a context attribute replaces), then
# each attribute's values as repeated parameters. with no attributes, the url unchanged
def snapshot_url(url: str, attributes: Optional[Dict[str, List[str]]]) -> str:
    if not attributes:
        return url
    parts = urlsplit(url)
    kept = [p for p in parts.query.split('&') if p and unquote_plus(p.split('=', 1)[0]) not in attributes]
    added = [f"{_encode(name)}={_encode(value)}" for name, values in attributes.items() for value in values]
    return urlunsplit(parts._replace(query='&'.join(kept + added)))


# one GET of a feature snapshot from your own server (feature-snapshot-protocol.yaml client): the snapshot client's
# request, with the same interface as PollingRequest, so PollingEdgeService schedules it (active or passive polling).
# unlike FeatureHub's polling API, a 429 is retried, there is no 236 and no Cache-Control max-age, and the context is
# sent as query parameters, when send_context is on
class SnapshotRequest:
    # how long (in seconds) a request may take before it is abandoned, overridden by FEATUREHUB_POLLING_REQ_TIMEOUT
    TIMEOUT = 12.0

    def __init__(self, features_url: str, repository, headers: Optional[Dict[str, str]] = None,
                 send_context: bool = False):
        self._features_url = features_url
        self._repository = repository
        self._headers = dict(headers) if headers else {}
        self._send_context = send_context
        self._lock = threading.Lock()
        self._context: Optional[str] = None
        self._attributes: Optional[Dict[str, List[str]]] = None
        # how many times the context has changed
        self._context_number = 0
        self._url = features_url
        # the ETag held, and the URL it was fetched for: it is only sent with exactly that URL
        self._etag: Optional[str] = None
        self._etag_url: Optional[str] = None
        self._timeout = _env_seconds('FEATUREHUB_POLLING_REQ_TIMEOUT', self.TIMEOUT)
        self._http = _pool_manager(retries=_no_retries())

    def url(self, sha_context: str = "0") -> str:
        with self._lock:
            return self._url

    @property
    def context(self) -> Optional[str]:
        with self._lock:
            return self._context

    # the context is sent as query parameters, so a new one is a new URL. the ETag is forgotten even though it is only
    # sent for its own URL: going back to a context must get its features, as a 304 would leave the repository Stale
    def change_context(self, header: Optional[str], attributes: Optional[Dict[str, List[str]]] = None) -> bool:
        with self._lock:
            if self._context == header and self._same_attributes(attributes):
                return False
            self._context = header
            self._attributes = attributes
            self._context_number += 1
            self._etag = None
            self._etag_url = None
            self._url = snapshot_url(self._features_url, attributes if self._send_context else None)
            return True

    @property
    def context_number(self) -> int:
        with self._lock:
            return self._context_number

    # the header joins an attribute's values with commas, so it is the same for ['a', 'b'] and ['a,b'], but the query
    # parameters sent are not
    def _same_attributes(self, attributes: Optional[Dict[str, List[str]]]) -> bool:
        return not self._send_context or (attributes or {}) == (self._attributes or {})

    def same_attributes(self, attributes: Optional[Dict[str, List[str]]]) -> bool:
        with self._lock:
            return self._same_attributes(attributes)

    def fetch(self, wanted: Callable[[], bool]) -> FetchResult:
        with self._lock:
            url, number = self._url, self._context_number
            etag = self._etag if self._etag_url == url else None
        result = self._fetch(wanted, url, number, etag)
        result.context_number = number
        return result

    def _fetch(self, wanted: Callable[[], bool], url: str, number: int, etag: Optional[str]) -> FetchResult:
        sdk_headers = {'Accept': 'application/json'}
        if etag:
            sdk_headers['If-None-Match'] = etag
        # your own server: the application's If-None-Match is only replaced when the client sends its own
        headers = _request_headers(self._headers, sdk_headers, protected=())
        log.debug("fetching features from %s", url)

        try:
            resp = _request_within(self._http, self._timeout, method='GET', url=url, headers=headers)
            if not wanted() or self.context_number != number:  # closed, or the context changed while waiting
                return FetchResult(FetchOutcome.DISCARDED, status=resp.status)
            if resp.status == 200:
                snapshot = FeatureSnapshot.decode(resp.data)
                load = getattr(self._repository, 'load_feature_snapshot', None)
                if load is not None:
                    load(snapshot)
                else:  # a repository of your own
                    self._repository.notify('features', snapshot.features)
                # only kept once they are loaded, or a 304 would follow a failure and they would never be
                with self._lock:
                    superseded = self._context_number != number
                    if not superseded:
                        # the server's ETag, else its sha; with neither, no ETag (a client computes no SHA)
                        self._etag = resp.headers.get('etag') or (etag_for(snapshot.sha) if snapshot.sha else None)
                        self._etag_url = url
                if superseded:  # while they were being applied, so they are not the features of the context wanted now
                    self._repository.not_ready()
                return FetchResult(FetchOutcome.FEATURES, status=resp.status)
        except FeatureSnapshotFormatError as err:
            log.error("the features from %s are not a feature snapshot: %s", url, err)
            return FetchResult(FetchOutcome.FAILED)
        except (ValueError, urllib3.exceptions.HTTPError) as err:
            log.error("failed to fetch features from %s: %s", url, err)
            return FetchResult(FetchOutcome.FAILED)
        except Exception:
            log.exception("failed to process the features from %s", url)
            return FetchResult(FetchOutcome.FAILED)

        if resp.status == 304:
            return FetchResult(FetchOutcome.UNCHANGED, status=resp.status)
        if 400 <= resp.status < 500 and resp.status != 429:  # rejected for good (a 429 is only rate limiting)
            return FetchResult(FetchOutcome.REJECTED, status=resp.status)
        log.error("fetching features from %s returned status %s", url, resp.status)
        return FetchResult(FetchOutcome.FAILED, status=resp.status)
