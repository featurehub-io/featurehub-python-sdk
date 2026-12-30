# Local feature values from a YAML file, for development and testing (featurehub-sdk-docs specs/feature-store.yaml yaml):
# LocalYamlFeatureStore creates a flag for every entry in the file, and LocalYamlValueInterceptor supplies their values
# and picks up edits. Used together, every flag in the file exists and resolves to the file's value; once FeatureHub's
# features arrive they replace the store's (flags only in the file are removed), and the interceptor keeps overriding
# the flags in both.
#
# Needs PyYAML: install featurehub-sdk[yaml].
#
#   flagValues:
#     my-feature: true
#     greeting: hello
#     limit: 42
#     settings: {colour: blue}
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

try:
    import yaml
except ImportError as e:  # pragma: no cover - only without the extra
    raise ImportError("featurehub_sdk.yaml_store needs PyYAML: install featurehub-sdk[yaml]") from e

from featurehub_sdk.feature_store import FeatureStoreRefusedError, FeatureStore, FeatureStoreTarget, SOURCE_LOCAL_YAML_STORE
from featurehub_sdk.interceptors import InterceptorValue, ValueInterceptor

log = logging.getLogger('featurehub_sdk')

LOCAL_YAML_ENV = 'FEATUREHUB_LOCAL_YAML'
DEFAULT_FILENAME = 'featurehub-features.yaml'


# the file to read: the one given; else FEATUREHUB_LOCAL_YAML (trimmed, if not empty); else featurehub-features.yaml in
# the current directory
def resolve_filename(filename: Optional[str] = None) -> str:
    if filename:
        return filename
    return (os.environ.get(LOCAL_YAML_ENV) or '').strip() or DEFAULT_FILENAME


def _normalise(value: Any) -> Any:
    # a whole-number float is read as an integer, as JavaScript does (so it is "1" as a string)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: _normalise(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalise(v) for v in value]
    return value


# the file's flagValues, or None if it is missing, unreadable, malformed or has no flagValues map (logged)
def read_flag_values(filename: str) -> Optional[Dict[str, Any]]:
    try:
        with open(filename, encoding='utf-8') as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        log.warning("featurehub local yaml file %s does not exist", filename)
        return None
    # ValueError: an impossible date, or not UTF-8. RecursionError: nested too deeply
    except (OSError, yaml.YAMLError, ValueError, RecursionError) as err:
        # its text can quote a value
        mark = getattr(err, 'problem_mark', None)
        log.error("failed to read featurehub local yaml file %s: %s%s", filename, type(err).__name__,
                  f" at line {mark.line + 1}" if mark is not None else '')
        return None
    values = data.get('flagValues') if isinstance(data, dict) else None
    if not isinstance(values, dict):
        log.error("featurehub local yaml file %s has no flagValues map", filename)
        return None
    try:
        return {str(k): _normalise(v) for k, v in values.items()}
    except RecursionError:  # an alias inside what it is an alias for
        log.error("featurehub local yaml file %s has a value that contains itself", filename)
        return None


def detect_type(value: Any) -> str:
    if isinstance(value, bool):
        return 'BOOLEAN'
    if value is None:
        return 'STRING'
    if isinstance(value, str):
        return 'BOOLEAN' if value.lower() in ('true', 'false') else 'STRING'
    if isinstance(value, (int, float)):
        return 'NUMBER'
    if isinstance(value, (dict, list)):
        return 'JSON'
    return 'STRING'  # anything else YAML gives (a date, for example) is its text


def prepare_value(feature_type: str, value: Any) -> Any:
    if feature_type == 'BOOLEAN':
        return value if isinstance(value, bool) else str(value).lower() == 'true'
    if feature_type == 'NUMBER':
        return value
    if feature_type == 'JSON':
        try:
            return json.dumps(value)
        except (TypeError, ValueError):
            return None
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


# the feature id for a key: the first 8 hex digits of the SHA-256 of its UTF-8 bytes
def feature_id(key: str) -> str:
    return hashlib.sha256(key.encode('utf-8')).hexdigest()[:8]


# runs it without blocking the event loop. not asyncio.to_thread(), as asyncio.run() waits for that even once it has been
# cancelled, and a file (on a network drive, say) can take any time to read
async def _on_a_thread(call: Callable[[], Any]) -> Any:
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def finish(result, error):
        if future.done():  # cancelled
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def run():
        result = error = None
        try:
            result = call()
        except Exception as err:
            error = err
        try:
            loop.call_soon_threadsafe(finish, result, error)
        except RuntimeError:  # the loop has been closed
            pass
    threading.Thread(target=run, name='featurehub-yaml-store', daemon=True).start()
    return await future


class LocalYamlFeatureStore(FeatureStore):
    """creates a feature for every entry in the YAML file's flagValues, read once when attached (or when load() is
    called), so they exist before (or without) FeatureHub. it keeps no copy of the repository's features"""

    def __init__(self, filename: Optional[str] = None):
        self._filename = resolve_filename(filename)
        self._target: Optional[FeatureStoreTarget] = None

    @property
    def filename(self) -> str:
        return self._filename

    async def attach(self, target: FeatureStoreTarget) -> None:
        if self._target is not None and self._target.repository is not target.repository:
            raise FeatureStoreRefusedError("the local yaml feature store is another config's: create one for each config. "
                                           "not attached")
        self._target = target
        try:
            values = await _on_a_thread(lambda: read_flag_values(self._filename))
        except asyncio.CancelledError:  # too slow, or given up on: what it reads is dropped
            if self._target is target:
                self._target = None
            raise
        self._loaded(target, values)

    # (re)reads the file and gives its features to the repository as a full set
    def load(self) -> None:
        target = self._target
        if target is not None:
            self._loaded(target, read_flag_values(self._filename))

    def _loaded(self, target: FeatureStoreTarget, values: Optional[Dict[str, Any]]) -> None:
        if values is None or self._target is not target:  # unusable, or closed meanwhile
            return
        environment_id = target.environment_id
        features = []
        for key, value in values.items():
            feature_type = detect_type(value)
            feature = {'id': feature_id(key), 'key': key, 'l': False, 'version': 0, 'type': feature_type,
                       'environmentId': environment_id}
            prepared = prepare_value(feature_type, value)
            if prepared is not None:
                feature['value'] = prepared
            features.append(feature)
        target.repository.notify('features', features, SOURCE_LOCAL_YAML_STORE)

    @property
    def connected(self) -> bool:
        return self._target is not None

    def close(self) -> None:
        self._target = None


class LocalYamlValueInterceptor(ValueInterceptor):
    """overrides the values of features whose keys are in the YAML file's flagValues (locked ones too, unless
    registered with allow_lock_override=False), converted to each feature's type. it never creates a feature: pair it
    with LocalYamlFeatureStore for flags that exist only in the file. with watch_for_changes it rereads the file when
    its modification time, size or type changes, checking at most every check_interval seconds"""

    def __init__(self, filename: Optional[str] = None, watch_for_changes: bool = False, check_interval: float = 0.5):
        self._filename = resolve_filename(filename)
        self._watch = watch_for_changes
        self._check_interval = check_interval
        self._lock = threading.Lock()
        self._last_check = time.monotonic()
        self._signature = self._file_signature()
        self._values = read_flag_values(self._filename) or {}

    def _file_signature(self):
        try:
            st = os.stat(self._filename)
            return st.st_mode >> 12, st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def _reread_if_changed(self):
        now = time.monotonic()
        with self._lock:
            if now - self._last_check < self._check_interval:
                return
            self._last_check = now
            signature = self._file_signature()
            if signature == self._signature:
                return
            self._signature = signature
            self._values = read_flag_values(self._filename) or {}

    def intercepted_value(self, feature_key: str) -> Optional[InterceptorValue]:
        if self._watch:
            self._reread_if_changed()
        values = self._values
        if feature_key in values:
            return InterceptorValue(values[feature_key])
        return None
