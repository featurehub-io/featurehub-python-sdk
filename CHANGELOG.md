# Changelog

* 2.0.0
    - contains breaking changes: see "Upgrading from 1.x to 2.0" in README.md for the steps to check before upgrading
    - requires Python 3.11 or later (tested on 3.11 - 3.15)
    - build moved from setup.py to pyproject.toml and uv
    - fixes for SSE for last-event-id and making streaming more resilient: it reconnects with an increasing delay
      instead of stopping when the server is unavailable, and a bad event or failing listener no longer drops the stream
    - added new environment variables for retry delays: FEATUREHUB_SSE_INITIAL_RETRY_DELAY and
      FEATUREHUB_SSE_MAX_RETRY_DELAY
    - made polling more resilient to failures, particularly on 1st one: errors are logged and polling continues
    - polling now uses a single worker thread so only one request is ever in flight; poll() and context_change()
      wait for it without blocking the event loop. poll_with_interval() and poll_again() have been removed
    - polling or streaming stopped by a rejected API key or a stale environment is no longer restarted by poll(),
      update_interval() or close()
    - nothing is applied to the repository from a request or stream that was in flight when close() was called
    - polling requests time out after 12 seconds, configurable with the FEATUREHUB_POLLING_REQ_TIMEOUT environment variable
    - update_interval() takes effect immediately on a running poller, and starts polling if the interval was 0
    - the streaming client can be polled again after close(), and releases its connection when a stream ends
    - streaming reconnects after a connect timeout (12s) or a stream with no data for 6 minutes, configurable with
      FEATUREHUB_SSE_CONNECT_TIMEOUT and FEATUREHUB_SSE_READ_TIMEOUT (a warning is logged if it is 5 minutes or less,
      as FeatureHub may hold a quiet connection open that long)
    - streaming notifies the repository of failure on a rejected API key, as polling does
    - updated dependencies based on trivy scan
    - the README now says that a server evaluated key is for one user, one config and one context, never more: a server
      handling many users needs a client evaluated key
    - aligned with the FeatureHub SDK protocol specification:
        - the repository has a `readiness` of NotReady, Ready, Stale or Failed, and `connection_failed` and
          `environment_stale` flags. A rejected key or a stale environment after features makes it Stale for good (it
          keeps serving the last features, and `is_ready()` stays true); a rejected key before features makes it
          Failed. A server evaluated context change makes it Stale (not not-ready) until the new context's features
          arrive. Listeners can be registered for readiness changes (`register_readiness_listener`), and for the
          connection failing (`register_connection_failed_listener`) or the environment going stale
          (`register_environment_stale_listener`). A full set of features now removes features that are not in it, and a
          feature with the same version replaces the one held if its value, strategy, id or type differs
        - the x-featurehub header (server evaluated keys) is now sorted and comma separated, encodes keys as well as
          values, sends every value of an attribute, and writes booleans, numbers, enums and datetimes as the other
          SDKs do
        - polling with several API keys gives the repository all their features as one set; a response body that
          isn't a list of environments is logged and ignored, as is a features notification that isn't a list
        - a context change clears the polling etag, and on a closed poller fetches once and stays closed;
          update_interval() no longer starts polling that was never started
        - environment variables use the names the protocol specification gives every server-side SDK
          (providers.environment_variables): FEATUREHUB_EDGE_URL, FEATUREHUB_CLIENT_API_KEY and
          FEATUREHUB_SERVER_API_KEY are used when `FeatureHubConfig` is not given the URL or keys,
          FEATUREHUB_CONNECT_TYPE (active, passive or streaming) and FEATUREHUB_CONNECT_INTERVAL choose how features are
          fetched, the request timeout is FEATUREHUB_POLLING_REQ_TIMEOUT and the streaming settings are FEATUREHUB_SSE_*.
          Intervals, delays and timeouts are a single number and a unit (30s, 500ms, 1.5m, 1h), or 0; compound values
          such as 1m30s are not accepted
        - the 1.x FEATUREHUB_POLL_INTERVAL (seconds, no unit) is still read by use_polling_edge_service(), with a
          deprecation warning, but only when neither FEATUREHUB_CONNECT_TYPE nor FEATUREHUB_CONNECT_INTERVAL is set
        - passive polling: FEATUREHUB_CONNECT_TYPE=passive, or use_polling_edge_service(interval, passive=True), fetches
          only when features are read and are older than the interval
        - the default edge service is chosen from the environment: FEATUREHUB_CONNECT_TYPE=active or passive polls at
          FEATUREHUB_CONNECT_INTERVAL (which must be set), streaming streams, FEATUREHUB_CONNECT_INTERVAL alone polls,
          and with neither a client evaluated key streams (unless the code chooses the edge service itself)
        - polling has no default interval: use_polling_edge_service() without one takes FEATUREHUB_CONNECT_INTERVAL,
          and raises a `ValueError` if it is not set (it was 30 seconds)
        - server evaluated keys have no default: polling must be chosen with use_polling_edge_service() or the
          environment, and `StreamingEdgeClient` rejects them (the context isn't sent over streaming, so FeatureHub
          would evaluate them without it)
        - every request to FeatureHub sends sdk_version=2 (the protocol generation), with the query parameters in a
          fixed order (apiKey, contextSha, sdk_version) so a CDN sees equal requests as equal; streaming now sends
          contextSha too. An edge URL with a query string keeps it
        - any 4xx from FeatureHub stops polling or streaming for good, as does a failure event on the stream
        - extra headers can be passed to `FeatureHubConfig(headers=...)` and are sent with every request
        - polling intervals must be 0 or at least 5 seconds (a `ValueError` otherwise); a max-age is raised to 5 seconds
          and doesn't start polling with an interval of 0; a 304 is no longer logged as an error; once the environment
          is stale a context change no longer fetches
        - rollout strategies are evaluated as specs/rollout-strategies.yaml describes, checked against its golden
          fixture: stacked percentage strategies now work (a second percentage strategy was never matched), context
          values that are lists match if any value does, booleans and numbers in the context no longer raise, dates
          and date-times are compared in UTC, semantic versions are SemVer 2.0.0 (see below), IPv4
          blocks and short/octal/hex forms are understood, and an invalid pattern, address or version never matches
          (rather than raising). An absent DATE or DATETIME attribute is today / now. Numbers are strict (rollout-strategies.yaml
          strict_number): a string must be exactly a decimal number, never JavaScript's prefix rules. node-semver is no longer a dependency
        - context attributes are always stored as a list of values of any type: `attribute_values()` (and the
          well-known setters) take one value or a list, tuple or set, and None removes the attribute. Values are kept as
          given and converted to the type each strategy attribute needs when it is evaluated (enums by their value)
        - streaming treats a 200 response that isn't text/event-stream as a failed connection, any `edge.stale` value
          as stale, resets the reconnect delay on any FeatureHub event (bye included, so quiet connections that
          FeatureHub ends with a bye never back off), tells the repository of a lost connection (bye), never waits less
          than 100ms, and the backoff multiplier is configurable with FEATUREHUB_SSE_BACKOFF_MULTIPLIER
        - a stream that ends less than 10 seconds after its request was sent is a failure, whatever it delivered, and
          keeps backing off (typically a cache in front of FeatureHub replaying a closed stream); after 3 in a row a
          warning is logged
        - streaming waits longer after a server error (a 5xx, 1xx or 3xx) than after a network error: 10 seconds to
          start with, configurable with FEATUREHUB_SSE_STATUS_RETRY_DELAY. A `config` event that isn't JSON is ignored
        - streaming takes a single API key: several raise a `ValueError` (only the first was ever streamed)
        - an environment in a poll response whose features are null is an environment with no features (the whole
          poll failed before)
        - every context of a config compares itself with the context its edge service has (`EdgeService.context_header`),
          so a context built with the attributes already active no longer leaves readiness Stale, and one whose
          attributes another context replaced fetches its own again. `context_change()` also takes the attributes
        - a poll response for a context that changed while it was in flight is discarded, rather than applied as the new
          context's features
        - a feature without `l` (it is optional, and false when absent) is a feature: it used to be treated as missing
        - value interceptors only change features that exist, of the type asked for, converting their value to the
          feature's type (a value that can't be converted is None, not an exception); they override locked features
          unless registered with `allow_lock_override=False`
        - REGEX strategies are ECMAScript patterns, as in the other SDKs: \d, \w and \b are ASCII, \s is JavaScript's
          whitespace, `(?<name>...)` and `\k<name>` are named groups, and `$` is only the end of the string
        - `init(wait_for_ready=seconds)` waits for features, raising `FeatureHubNotReadyError` if they don't arrive in
          time or the key is rejected first; `repository.wait_for_ready(timeout)` is the blocking equivalent
        - a feature updater (`FeatureUpdater`, or `config.feature_updater()`) changes a feature's value or lock through
          FeatureHub Edge, for tests (featurehub-protocol.yaml feature_updates), returning the outcome rather than
          raising
        - feature snapshots (feature-snapshot-protocol.yaml): `repository.feature_snapshot(context, include_strategies)`
          and `FeatureSnapshotServer` re-serve features to your own clients, with ETags; `FeatureHubConfig(features_url=...)`
          polls such a server instead of FeatureHub, with `send_context` to have it evaluate the context; the repository
          has `features_sha` and `load_feature_snapshot()`
        - feature stores (feature-store.yaml): `config.add_store()`, `RedisFeatureStore` (the `redis` extra), and
          `LocalYamlFeatureStore` and `LocalYamlValueInterceptor` (the `yaml` extra, reading FEATUREHUB_LOCAL_YAML). The
          repository's `notify()` takes the source of the features, and `register_raw_update_listener()` follows every
          change
        - the Redis store follows feature-store.yaml 1.3.0:
            - it follows FeatureHub's updates before it reads from Redis, so none are missed, and what Redis held never
              replaces newer features FeatureHub has sent
            - a single update is never written as if it were the whole set. If Redis has lost the features, FeatureHub's
              next update writes all of them; a refresh only reads
            - only FeatureHub's features are written, not those of another store (a local YAML file)
            - features another process wrote that were merged into this process's write reach its repository at the next
              refresh
            - a write interrupted by a lost connection is tried again, and a refresh keeps what could not be written.
              A removal that could not be written does not come back at a refresh, and the next write removes it (unless
              another process has stored a newer version)
            - `connected` is false while Redis can't be reached, a client the store creates from a `url` has 5 second
              timeouts and is closed with the store, and a closed store can't be attached again
        - the Redis store removes deleted features from Redis. A full set removes
          the features this process last saw that it leaves out (keeping one another process added since), and a
          deletion removes the feature by id even if another process wrote first (the TypeScript store kept both)
        - read-only mode (feature-store.yaml 1.4.0 and featurehub-protocol.yaml 1.5.0): `FeatureHubConfig.read_only(store)`
          gets features from Redis alone, with no connection to FeatureHub and without writing. The store is read every 5
          seconds unless it is given a `refresh_interval`; another process has to keep it up to date
        - calling `init()` again no longer attaches the config's stores twice
        - streaming no longer stops for good after a very long outage (about 8 hours with the default delays)
        - each poll makes one request: a server that never answers is given up on after FEATUREHUB_POLLING_REQ_TIMEOUT,
          not 4 times that, and a Retry-After header doesn't hold the poll up. Streaming reconnects at its own delays
          only. Redirects are still followed
        - with passive polling, a second `init()` or `build()` while the first features are being fetched waits for them
        - a strategy attribute of a type this version doesn't know, and dates or numbers in the context that are out of
          range, don't match rather than raising
        - reading a feature just as its first value arrives on another thread no longer raises
        - a local YAML file with an impossible date, or that isn't UTF-8, is logged rather than raising
        - a repository subclass whose `find_interceptor` has no `locked` parameter, as in 1.x, keeps working
        - aligned with featurehub-protocol.yaml 1.6.0, feature-store.yaml 1.5.0, rollout-strategies.yaml 2.1.0 and
          feature-snapshot-protocol.yaml 2.2.0:
            - a feature deleted and made again with the same key (it has a new id, and a low version) replaces the old
              one when a full set arrives from FeatureHub, rather than once its version catches up
            - when several API keys' environments have a feature with the same key, the one with the highest version is
              used, whatever their order
            - building a context with the attributes already active waits for their features if they are still being
              fetched, and fetches them again if that failed, whatever the polling interval
              (`EdgeService.same_context()`); if they have arrived it does nothing
            - after a stream event whose features can't be read, no Last-Event-ID is sent until a full set has arrived,
              so the change isn't lost
            - the time given to `init(wait_for_ready=...)` includes the first poll
            - a Redis store refuses a config with several API keys (it mixed their environments' features), and a
              `refresh_interval` that isn't more than 0
            - in read-only mode what Redis holds replaces the features held, whatever their versions, and an API key
              with no environment id is refused
            - `FeatureSnapshotServer` refuses a `features_url` config with `send_context`, as every client would get the
              server's own context's values; the snapshot client forgets its ETag when the context changes
            - REGEX patterns are read as JavaScript does in more cases: `[\w-.]`, `[^]`, `[]`, `[^\S\n]`, `{,2}` and
              needless escapes; `.` doesn't match any line end; and what only Python has, such as `(?i)`, never matches. A date-time whose offset has more than 59 minutes is not one
        - listeners are called on a thread of the SDK's own, in order, and nothing else waits more than about half a second
          for one: a slow listener no longer holds up polling, streaming, a feature store, init(), build() or close()
        - a connection that finishes being made after a newer one has replaced it changes nothing, whatever it reported
        - a source whose name ends in `-store` is a store, one of your own included, and any other counts as FeatureHub: a
          Redis store now shares what a source of your own with another name brings
        - a custom edge service that brings a full set and then raises an error isn't told the same context again
        - an `edge_provider` that gives an edge service again as it is being closed gets it closed first, and then used
        - a thread waiting for a connection to be made no longer waits once the config is closed or the connection replaced
        - init(wait_for_ready=...) carries on waiting if a listener replaces a connection that has failed
        - the SDK holds no lock when it logs, so a logger may use the SDK from another thread
        - a feature no longer loses its value when a store still has a renamed feature under the key it has taken
        - aligned with featurehub-protocol.yaml 1.28.14, feature-snapshot-protocol.yaml 2.5.1, feature-store.yaml 1.14.5
          and rollout-strategies.yaml 2.1.5:
            - a server evaluated key (or `send_context=True`) is for one user, and that is now enforced: `build()` raises
              an `AnotherUserError`, which is a `ValueError`, for a context with another `user_key`, signing in and
              signing out included. Nothing is requested and the features stay as they were. Close the config and create
              a new one for another user: with a server evaluated key, one that is closed and started again is still for the
              same user
            - after a change of context the first full set of features replaces everything, whatever the versions, and
              until it arrives single updates don't change what is held. A listener that changes the context is safe
            - once a connection is closed nothing it still brings is used, a rejection or a stale environment included, so
              it can't undo what the connection that replaced it has fetched
            - a listener is no longer told that the connection failed, the environment is stale or the config isn't ready
              once that has stopped being true, as when another listener has already made a new connection
            - a connection that replaces one whose key was rejected, or whose environment was stale, starts afresh, however
              it is replaced: `connection_failed` and `environment_stale` are false again, and its features make the
              repository Ready. Only `close()` and `init()` did that. A listener is told again if it stops too
            - a URL whose host name has a `%` in it is refused with a `ValueError`: it is most likely a mistyped password.
              That is so after any number of slashes or backslashes
            - an `edge_provider` may return the same edge service each time: it fetches again after `close()` and `init()`
            - that is a new connection too: it starts again after a rejected key or a stale environment, and an answer
              the last one was still waiting for is ignored
            - the Redis store keeps a single feature that FeatureHub sent with the version already held, as the
              repository does
            - the Redis store writes FeatureHub's features at its next refresh if Redis was empty and writing them failed.
              It stayed empty until a feature changed, so processes that only read it had none
            - the Redis store keeps the features other processes add after its first write fails. It removed them if Redis
              was empty when first read
            - a custom edge service whose `context_change()` raises an error is told the context again when it is next built
            - what a custom edge service reports while it is being created counts for the new connection, and a readiness
              listener may replace the connection again when it is told that it has been replaced. If a listener replaces
              one that is still being created, only the newest is kept open
            - a replacement that can't be created leaves listeners told of the failure it was to replace, and the config
              `Stale` if it had brought features first
            - replacing a rejected connection makes readiness `Stale`, not `NotReady`, if a store has brought features
            - an `edge_provider` that returns nothing raises a `ValueError`
            - a listener may wait for another thread that uses the config (to replace the connection, change the context or
              read a feature). That could hang for good, as the SDK held a lock when it called some listeners
            - building the same context again, after a custom edge service failed to fetch it, leaves the config `Ready` if a
              store has brought features for it since
            - the Redis store doesn't write back older versions than it saw when a write failed and Redis was then emptied
            - a context changed after polling had stopped for good (a rejected key, or a stale environment) gets its own
              features from the next connection, even if their versions are lower
            - the Redis store keeps what FeatureHub sent last when a feature changes and its version doesn't
            - contexts carry on when a connection is replaced (another mode is chosen, or the config is closed and started
              again): the new one's first request has the user's current context, a change made while the config was closed
              included, and reading a feature starts it if it polls passively. A custom edge service can do the same by
              overriding `EdgeService.carry_on()`. If that request fails after a change, the repository is Stale rather than
              Ready with the earlier context's features, and a change made as the connection is replaced never starts the
              old one again
            - the local variables of an error's stack trace, which error reporters send, no longer have the API key, a URL
              or the extra headers: errors from creating a config, updater, edge service or Redis store start in one
              frame of the SDK without them, and `repr()` of a `FeatureStoreTarget` leaves them out
            - a poll that fetches a new context's features just as the context changes counts, rather than leaving the
              repository Stale until the next one
            - a store's copy of a feature that FeatureHub has since renamed, or given another type, no longer undoes that
            - nothing logged, and no error, has a URL's query, user or password, an API key, a user's context or a
              feature's value in it, what urllib3 logs about the SDK's requests included. Of an error that a server answers
              with only the status, or Redis's error code, is logged
            - with a polling interval of 0, `init(wait_for_ready=...)` fails as soon as its only request does. With
              passive polling it asks again once an interval while it waits
            - polling works in a process forked from one that had started it (`build()` hung, and `init()` made no
              request). The README says to create the config in each worker of a server that forks
            - the Redis store: a set with nothing valid in it is ignored rather than removing every feature, a refresh
              keeps FeatureHub's renames, a full set removes features that could not be written earlier and keeps the
              newer version of one it is out of date for, and the first read that succeeds after Redis was unreachable
              writes what FeatureHub has sent, trying again at each refresh until it succeeds. A newer single feature that came before the first full set is kept
            - a store that is already another config's is refused, with a `FeatureStoreRefusedError` that is logged, and
              a config closes only the stores that attached to it
            - a local YAML store is ignored, with a warning, once FeatureHub has sent its features, or a
              read-only config's shared store has loaded its own
            - an application's own If-None-Match header is never sent to a `features_url`
        - aligned with featurehub-protocol.yaml 1.13.1, feature-snapshot-protocol.yaml 2.4.1, feature-store.yaml 1.5.3 and
          rollout-strategies.yaml 2.1.2:
            - a feature renamed in FeatureHub moves to its new key when it arrives on its own, as it does in a full set:
              the old key kept its value too. Listeners for both keys are called
            - a feature whose strategies alone differ, at the same version, replaces the one held, and a listener is told
              when only the id of a feature with strategies changes, as its percentages then give other values
            - a server evaluated context change: a rejection, a stale environment or features for the last context that
              arrive just as it changes no longer count for the new one
            - `repository.receiver_for_context(header)` is for a custom edge service that is sent the context: it ignores
              what arrives for an earlier one
            - in a REGEX pattern with no named groups `\k` is the letter k, as in JavaScript
        - aligned with featurehub-protocol.yaml 1.12.0, feature-snapshot-protocol.yaml 2.4.0, feature-store.yaml 1.5.1 and
          rollout-strategies.yaml 2.1.1:
            - every request's URL is exactly the one the other SDKs send, so a CDN keeps one copy for all of them. Polling
              sends the `/` in an API key as `%2F` (`apiKey=default%2F...`), a snapshot client sorts the context's
              attributes, and the Edge URL's own query string is sent as given. The Edge URL may end with several `/`,
              or with `/features`
            - with a server evaluated key, `build()` waits at most 10 seconds for the new context's features (any that
              arrive later are still used), and if the context changes again meanwhile it waits for the newest one's
            - `init(wait_for_ready=...)` no longer closes the config when the features don't arrive in time: it still
              raises `FeatureHubNotReadyError`, but the connection and the stores go on trying, so an outage at start-up
              is recovered from. Call `close()` to give up. It is closed if the key is rejected or the connection can't
              be started
            - a delete is of the feature with its id, so a late one doesn't remove a feature made since with the same key
            - an IP address or block that isn't valid (IPv6 included) among a strategy's values doesn't stop EQUALS and
              INCLUDES matching the others, whatever their order, nor does an invalid pattern with REGEX
            - an edge service whose `refresh_if_stale()` raises no longer makes reading a feature raise: it is logged,
              and the features held are used
            - a feature whose lock changes with no new version is updated (it was ignored)
            - several threads calling `init()` at once make one connection, and attach each store once
            - once `config.close()` has been called nothing connects again: not a context being built (contexts made
              before it included), nor a feature being read. Only calling `init()` again does
        - fixes from reviewing this release:
            - starting: `init(wait_for_ready=...)` includes attaching the stores, so a Redis that doesn't answer no
              longer holds it (or the connection) up, and the store carries on. A second `init()` waits for a store the
              first is still attaching, and takes over if that was cancelled. `init()` after `close()` works after a
              rejected key or a stale environment too
            - `init()` shares a request that is already being made, or that a context change has had answered, so
              threads starting together poll once. On an active poller that is running and has its features, calling it
              again no longer polls again
            - `wait_for_ready()` could wait for ever if the features arrived as it was called, and a listener for a
              failed connection or a stale environment could miss it
            - a context change: the last context's features arriving late no longer make the repository Ready, and with
              `send_context` a list of values and the same text with commas in it are different contexts
            - `"features": false` (or 0, "" or {}) from FeatureHub no longer removes every feature, a snapshot that
              can't be loaded changes nothing and is asked for again, and a feature whose strategies or version are
              unusable is skipped without affecting the others
            - polling, snapshot and feature update timeouts are for the whole response, headers included, not each part of
              it
            - an event stream that isn't sent in chunks (through an HTTP/1.0 proxy, say) is read as it arrives
            - a slow YAML file doesn't hold up `init()` past its timeout, `init()` asks again with passive polling and an
              interval of 0, and a store attached again as the config is still closing isn't closed by that
            - the Redis store no longer remembers an old SHA for newer features, nor loses a single update that came
              before the first full set
            - small numbers in a context are written as the other SDKs do (0.000001, not 1e-06); years before 1000 have
              four digits; a number too big for a float, or a YAML file that contains itself, is no value; and a polling
              interval must be finite
        - closing a config whose stream was quiet waited for FeatureHub to send something, which could take minutes: it
          returns at once
        - creating a feature holder (`repository.feature(key)`) while a full set of features is applied on another
          thread no longer fails
        - aligned with featurehub-protocol.yaml 1.2.0, feature-snapshot-protocol.yaml 2.0.0 and
          rollout-strategies.yaml 1.2.0 (as amended by the later versions below):
            - the polling interval FeatureHub asks for comes from each environment's `pollInterval` (the smallest of at
              least 5 seconds; the configured interval again when there is none). `Cache-Control: max-age` is no longer
              read
            - date-times are UTC always (no offset, and a naive datetime, are UTC, never local time), ISO-8601 only (a
              lenient parse such as "2021-05-05 10:00:00Z" never matches), compared to the second, and sent to the
              second (`2026-11-17T02:47:28Z`)
            - extra headers named `x-featurehub`, `If-None-Match` or `Last-Event-ID` are never sent to FeatureHub
            - a streaming response with no Content-Type is the stream
            - readiness is broadcast only when it changes, and the connection failed / environment stale events after
              the readiness change they cause; `FeatureHubConfig` has `connection_failed`, `environment_stale` and
              their listeners; `register_feature_listener()` and `register_features_changed_listener()` tell
              changed features
            - `init(wait_for_ready=...)` fails if readiness is only Stale because a context change is in progress
            - a snapshot's sha covers its form and context. the snapshot client computes no SHA
        - aligned with featurehub-protocol.yaml 1.4.0, rollout-strategies.yaml 2.0.0 and
          feature-snapshot-protocol.yaml 2.1.0, so sending sdk_version=2 is allowed (it now means the SDK evaluates
          strategies by rollout-strategies.yaml 2.0.0):
            - SEMANTIC_VERSION attributes are SemVer 2.0.0: pre-releases are understood, a missing minor or patch is 0,
              and a value that is not a version never matches (values that are not versions are ignored). NOT_EQUALS
              and EXCLUDES mean none of the values (they matched if any value was unequal), INCLUDES and EXCLUDES take
              node-semver ranges (^1.2, ~1.2.3, >=1.0.0 <2.0.0, 1.x || >=3.0.0), and STARTS_WITH, ENDS_WITH and REGEX
              never match. Ranges are evaluated by `featurehub_sdk.semver`, a port of node-semver 7's (no new
              dependency)
            - NUMBER attributes: INCLUDES, EXCLUDES, STARTS_WITH, ENDS_WITH and REGEX never match (they compared the
              number's text)
            - a context attribute with several values: NOT_EQUALS and EXCLUDES match only if every value does (no
              value is excluded), where they matched if any did; a value that doesn't convert to the attribute's type
              is dropped, as if not supplied, and with none left the attribute doesn't match (a DATE or DATETIME is
              not then given today / now). A custom `StrategyMatcher` can say which values it accepts with
              `accepts()`; without it every value is kept
            - BOOLEAN attributes accept only a boolean or "true" / "false" in any case; anything else is not a boolean
              (it was false)
            - the golden fixture is the 2.0.0 one (9,493 matcher cases, 465 strategy scenarios), and every case is
              checked, strategy ids included
            - an SSE heartbeat (an `ack` whose data is a JSON string, with no id) is ignored, keeps the last event id
              and counts as the connection working
            - fhubWhenActive is withdrawn: it is an ordinary attribute and context key, kept in the context and sent in
              the x-featurehub header like any other. `ApplyFeature(clock=...)` still sets the time used for a DATE or
              DATETIME attribute the context doesn't supply
            - a snapshot's ETag is always `"<sha>"`, with no clock part; `feature_snapshot()` and
              `feature_snapshot_etag()` no longer take `now`, and the repository has no `now()`
* 1.1.0 - update dependencies
* 1.0.0 - added in support for server based poll interval changes, stale environments, consistent logging name (now "featurehub_sdk"), updated example to match. Production grade SDK.
* 0.0.2 - initial release
