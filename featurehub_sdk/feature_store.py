# Feature stores (featurehub-sdk-docs specs/feature-store.yaml): a store keeps a copy of a repository's features
# outside it (Redis) or supplies features of its own (a local YAML file), so features exist before, or without,
# FeatureHub. This module has the store contract and the raw feature updates stores follow; the stores themselves are
# in featurehub_sdk.redis_store and featurehub_sdk.yaml_store, which need the `redis` and `yaml` extras.
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Union

# where a raw feature update came from. FeatureHub's is also the default for any notify without a source
SOURCE_FEATUREHUB = 'featurehub-edge'
SOURCE_REDIS_STORE = 'redis-store'
SOURCE_LOCAL_YAML_STORE = 'local-yaml-store'


# whether a source is a store, whose features may be out of date: its name ends in -store, an application's own included.
# any other is FeatureHub, or stands for it (feature-store.yaml raw_feature_updates.which_are_stores)
def is_store(source: str) -> bool:
    return str(source).endswith('-store')


# the environment id used when it can't be taken from an API key, as the TypeScript SDK does
PLACEHOLDER_ENVIRONMENT_ID = '3ea0f571-c153-48bf-9543-df76c6f9ca50'


@dataclass(frozen=True)
class FeaturesReceived:
    """a complete set of features, replacing all previous ones"""
    features: list
    source: str


@dataclass(frozen=True)
class FeatureReceived:
    """one feature added or changed"""
    feature: dict
    source: str


@dataclass(frozen=True)
class FeatureDeleted:
    """one feature deleted"""
    feature: dict
    source: str


RawFeatureUpdate = Union[FeaturesReceived, FeatureReceived, FeatureDeleted]


# the environment id in an API key, or None if it hasn't the parts to have one
def environment_id_of(api_key: Optional[str]) -> Optional[str]:
    parts = (api_key or '').split('/')
    if len(parts) == 3:
        return parts[1]
    if len(parts) == 2:
        return parts[0]
    return None


@dataclass(frozen=True)
class FeatureStoreTarget:
    """what a store is attached to: the repository, and how it gets its features"""
    repository: object  # a FeatureHubRepository
    # these are not in its repr(), which error reporters send
    host: Optional[str] = field(default=None, repr=False)
    api_key: Optional[str] = field(default=None, repr=False)
    features_url: Optional[str] = field(default=None, repr=False)
    # the features are those of several API keys together, so they are not one environment's to share
    several_api_keys: bool = False
    # features come from a shared store alone, which must only read (feature-store.yaml read_only). host is None
    read_only: bool = False

    @property
    def connects_to_featurehub(self) -> bool:
        return bool(self.host) and bool(self.api_key)

    @property
    def client_evaluated(self) -> bool:
        return bool(self.api_key) and '*' in self.api_key

    # the middle part of "portfolio/environment/key", or the first of "environment/key"; otherwise a placeholder
    @property
    def environment_id(self) -> str:
        environment_id = environment_id_of(self.api_key)
        return PLACEHOLDER_ENVIRONMENT_ID if environment_id is None else environment_id

    # unique to the environment and key, so suitable as a storage key
    @property
    def feature_url(self) -> Optional[str]:
        if self.connects_to_featurehub:
            return f"{self.host.rstrip('/')}/features/{self.api_key}"
        return self.features_url


class FeatureStoreRefusedError(Exception):
    """a store can't be used with the config it was given to. raised by attach(), with a message that is logged. the config
    carries on without the store, and doesn't close it, as another config may be using it"""


class FeatureStore:
    """the store contract. attach() loads the store's features into target.repository with
    notify('features', features, source=<its own source>) and, if it keeps a copy, follows the repository's raw feature
    updates (register_raw_update_listener), ignoring those from its own source"""

    # it is cancelled if init() is, or runs out of time (init(wait_for_ready=...)), and called again by the next init()
    async def attach(self, target: FeatureStoreTarget) -> None:
        pass

    # raises an error if the store can't be the only source of features (FeatureHubConfig.read_only). one that processes
    # share can, and overrides this: given a target with read_only it reads the features when attached and at an
    # interval, and never writes
    def check_read_only(self) -> None:
        raise TypeError(f"{type(self).__name__} is not a store that processes share, such as RedisFeatureStore, so it "
                        "can't be the source of a read-only config's features")

    @property
    def connected(self) -> bool:
        return False

    # stops following updates and releases what it holds (connections, threads). a closed store is not attached again
    def close(self) -> None:
        pass
