# Changing a feature's value or lock in an environment through FeatureHub Edge (featurehub-protocol.yaml
# featurehub_edge.feature_updates): for tests, test tools and end to end suites, not for resolving flags. FeatureHub
# makes the change and publishes it: it reaches every client, this one included, later, through their usual polling or
# streaming. Nothing changes locally.
import asyncio
import email.utils
import json
import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Optional

from featurehub_sdk.edge_service import _check_host_name, _edge_url, _encode_component, _error_kind, _loggable_key, \
    _pool_manager, _request_headers, _request_within, _without_secrets

log = logging.getLogger('featurehub_sdk')

_UNSET = object()


class FeatureUpdateOutcome(Enum):
    APPLIED = 'applied'  # 200 or 201: accepted and published; it reaches the clients later
    UNCHANGED = 'unchanged'  # 202: neither the value nor the lock would change
    INVALID = 'invalid'  # 400: nothing to do, or a value that isn't valid for the feature's type
    FORBIDDEN = 'forbidden'  # 403: the key's service account lacks the permission the change needs
    NOT_FOUND = 'not_found'  # 404: the API key, the environment or the feature does not exist
    NOT_POSSIBLE = 'not_possible'  # 412: changing a locked feature's value without unlocking it, or clearing a flag
    UNAVAILABLE = 'unavailable'  # 503: updates are blocked for now; retry_after says when to try again
    FAILED = 'failed'  # any other status, a network error or a timeout


_OUTCOMES = {200: FeatureUpdateOutcome.APPLIED, 201: FeatureUpdateOutcome.APPLIED,
             202: FeatureUpdateOutcome.UNCHANGED, 400: FeatureUpdateOutcome.INVALID,
             403: FeatureUpdateOutcome.FORBIDDEN, 404: FeatureUpdateOutcome.NOT_FOUND,
             412: FeatureUpdateOutcome.NOT_POSSIBLE, 503: FeatureUpdateOutcome.UNAVAILABLE}


@dataclass(frozen=True)
class FeatureUpdateResult:
    outcome: FeatureUpdateOutcome
    status: Optional[int] = None  # None for a network error or a timeout
    retry_after: Optional[float] = None  # seconds, from a 503's Retry-After

    @property
    def success(self) -> bool:
        return self.outcome in (FeatureUpdateOutcome.APPLIED, FeatureUpdateOutcome.UNCHANGED)


# a Retry-After header in seconds: a number of seconds or an HTTP date
def _retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        return max(email.utils.parsedate_to_datetime(value).timestamp() - time.time(), 0.0)
    except (TypeError, ValueError):
        return None


class FeatureUpdater:
    """changes features in an environment through FeatureHub Edge with that environment's API key (client or server
    evaluated). Its service account needs CHANGE_VALUE to change a value, LOCK to lock and UNLOCK to unlock.

    update() never raises for an HTTP status or a network error, and never retries: an update is a write, so whether
    to try again (after a 503's retry_after, or a racing update) is the caller's choice. FeatureHub applies updates
    with optimistic locking, so one that races another to the same feature can be accepted and then lost: to be sure
    a change was made, watch for it through a client, and repeat it if it doesn't arrive."""

    # how long (in seconds) an update may take before it is abandoned
    TIMEOUT = 3.0

    @_without_secrets
    def __init__(self, edge_url: str, api_key: str, headers: Optional[Dict[str, str]] = None,
                 timeout: Optional[float] = None):
        if not edge_url or not api_key:
            raise ValueError("a feature updater needs the FeatureHub Edge URL and an API key")
        _check_host_name(edge_url)
        self._edge_url = edge_url
        self._api_key = api_key
        self._headers = dict(headers) if headers else {}
        self._timeout = self.TIMEOUT if timeout is None else timeout
        self._http = _pool_manager()

    # <host>/features/<apiKey>/<featureKey>: the API key as it is (its / are path separators, as when streaming), the
    # feature key encoded as a path segment, and a query string in the host kept after the path (see _edge_url)
    def url(self, feature_key: str) -> str:
        return _edge_url(self._edge_url, f"/{self._api_key}/{_encode_component(feature_key)}", [])

    # the FeatureStateUpdate body. a JSON feature's value given as a dict or list is sent as its JSON text, as
    # FeatureHub reads the value as text
    @staticmethod
    def body(value: Any = _UNSET, update_value: Optional[bool] = None, lock: Optional[bool] = None) -> dict:
        body: Dict[str, Any] = {}
        if value is not _UNSET and value is not None:
            body['value'] = json.dumps(value) if isinstance(value, (dict, list)) else value
        if update_value is not None:
            body['updateValue'] = update_value
        if lock is not None:
            body['lock'] = lock
        if not body:
            raise ValueError("an update needs a value, update_value or lock: there is nothing to change")
        return body

    def update(self, feature_key: str, value: Any = _UNSET, update_value: Optional[bool] = None,
               lock: Optional[bool] = None) -> FeatureUpdateResult:
        """sets a feature's value (value=...), clears it (update_value=True with no value, not possible for a flag),
        and/or locks or unlocks it (lock=True or False). unlocking and changing the value in one update is how a locked
        feature's value is changed. raises ValueError only when there is nothing to change"""
        body = self.body(value, update_value, lock)
        headers = _request_headers(self._headers, {'Content-Type': 'application/json'})
        try:
            resp = _request_within(self._http, self._timeout, 'PUT', self.url(feature_key),
                                   body=json.dumps(body).encode('utf-8'), headers=headers, retries=False)
        except Exception as err:  # a network error or a timeout
            log.warning("failed to update featurehub feature %s: %s", _loggable_key(feature_key), _error_kind(err))
            return FeatureUpdateResult(FeatureUpdateOutcome.FAILED)
        outcome = _OUTCOMES.get(resp.status, FeatureUpdateOutcome.FAILED)
        log.debug("featurehub answered the update of feature %s with status %s", _loggable_key(feature_key),
                  resp.status)
        retry_after = _retry_after(resp.headers.get('retry-after')) \
            if outcome == FeatureUpdateOutcome.UNAVAILABLE else None
        return FeatureUpdateResult(outcome, resp.status, retry_after)

    async def update_async(self, feature_key: str, value: Any = _UNSET, update_value: Optional[bool] = None,
                           lock: Optional[bool] = None) -> FeatureUpdateResult:
        """update(), without blocking the event loop"""
        return await asyncio.to_thread(self.update, feature_key, value, update_value, lock)
