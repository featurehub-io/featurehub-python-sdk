import logging
import threading
from typing import Callable, Dict, List, Optional
from urllib.parse import quote, unquote_plus, urlsplit, urlunsplit

import urllib3

from featurehub_sdk.edge_service import _env_seconds, _no_retries, _request_headers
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
        self._url = features_url
        # the ETag held, and the URL it was fetched for: it is only sent with exactly that URL
        self._etag: Optional[str] = None
        self._etag_url: Optional[str] = None
        self._timeout = _env_seconds('FEATUREHUB_POLLING_REQ_TIMEOUT', self.TIMEOUT)
        self._http = urllib3.PoolManager(retries=_no_retries())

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
            if self._context == header:
                return False
            self._context = header
            self._etag = None
            self._etag_url = None
            self._url = snapshot_url(self._features_url, attributes if self._send_context else None)
            return True

    def fetch(self, wanted: Callable[[], bool]) -> FetchResult:
        with self._lock:
            url = self._url
            etag = self._etag if self._etag_url == url else None

        sdk_headers = {'Accept': 'application/json'}
        if etag:
            sdk_headers['If-None-Match'] = etag
        # your own server: the application's If-None-Match is only replaced when the client sends its own
        headers = _request_headers(self._headers, sdk_headers, protected=())
        log.debug("fetching features from %s", url)

        try:
            resp = self._http.request(method='GET', url=url, headers=headers, timeout=self._timeout)
            if not wanted() or url != self.url():  # closed, or the context changed while waiting
                return FetchResult(FetchOutcome.DISCARDED, status=resp.status)
            if resp.status == 200:
                snapshot = FeatureSnapshot.decode(resp.data)
                with self._lock:
                    if self._url != url:
                        return FetchResult(FetchOutcome.DISCARDED, status=resp.status)
                    # the server's ETag, else its sha; with neither, no ETag (a client computes no SHA)
                    self._etag = resp.headers.get('etag') or (etag_for(snapshot.sha) if snapshot.sha else None)
                    self._etag_url = url
                load = getattr(self._repository, 'load_feature_snapshot', None)
                if load is not None:
                    load(snapshot)
                else:  # a repository of your own
                    self._repository.notify('features', snapshot.features)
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
