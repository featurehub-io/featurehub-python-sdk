from typing import Optional, Union
import json
import math
import os
import re

# value interceptors are for permanent or contextual feature value overrides, but mostly they are intended for
# permanent ones


_STRICT_NUMBER = re.compile(r'[+-]?[0-9]+(\.[0-9]+)?')


def _text(value) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class InterceptorValue:
    _val: Optional[object]

    def __init__(self, val: object):
        self._val = val

    # the value converted to a feature's type (feature-store.yaml yaml.interceptor.converts_to_the_feature_type):
    # BOOLEAN is true only for true (or the string "true", in any case), and false for anything else, None included;
    # NUMBER takes numbers and numeric strings; STRING takes strings, numbers and booleans as text; JSON takes strings
    # as they are and anything else as JSON text. anything that can't be converted is no value (None)
    def cast(self, expected_type: Optional[str]) -> Union[None, bool, str, float]:
        val = self._val
        if expected_type == 'BOOLEAN':
            return val is True or (isinstance(val, str) and val.strip().lower() == 'true')
        if expected_type is None or val is None:
            return val
        if expected_type == 'NUMBER':
            if isinstance(val, bool):
                return None
            if isinstance(val, float):
                return val
            if isinstance(val, int) or (isinstance(val, str) and _STRICT_NUMBER.fullmatch(val.strip())):
                try:
                    number = float(val)
                except OverflowError:
                    return None
                return number if math.isfinite(number) else None  # it is too big
            return None
        if expected_type == 'JSON':
            if isinstance(val, str):
                return val
            try:
                return json.dumps(val)
            except (TypeError, ValueError):
                return None
        if isinstance(val, (dict, list, tuple, set)):
            return None
        return _text(val)


class ValueInterceptor:
    def intercepted_value(self, feature_key: str) -> Optional[InterceptorValue]:
        pass


class EnvironmentInterceptor(ValueInterceptor):
    _enabled: bool
    # this is an example of an interceptor that when it starts checks the environment for a feature value override
    def __init__(self):
        self._enabled = os.environ.get("FEATUREHUB_OVERRIDE_FEATURES", "false") == "true"

    def sanitize_feature_name(self, feature_key: str) -> str:
        return feature_key.replace(" ", "_")

    def intercepted_value(self, feature_key: str) -> Optional[InterceptorValue]:
        if self._enabled:
            found = os.environ.get(f"FEATUREHUB_{self.sanitize_feature_name(feature_key)}")
            if found is not None:
                return InterceptorValue(found)

        return None

