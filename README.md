# Official FeatureHub Python SDK.

## Overview
To control the feature flags from the FeatureHub Admin console, either use our [demo](https://demo.featurehub.io) version for evaluation or install the app using our guide [here](https://docs.featurehub.io/featurehub/latest/installation.html)

Versions 3.11+ of Python are supported.

## SDK installation

`pip install featurehub-sdk`

The Redis feature store and the local YAML store and interceptor need extra packages, installed with the SDK's extras:
`pip install 'featurehub-sdk[redis]'`, `pip install 'featurehub-sdk[yaml]'` (or both: `'featurehub-sdk[redis,yaml]'`).

## Upgrading from 1.x to 2.0

Version 2.0 brings the SDK in line with the [FeatureHub SDK protocol](https://github.com/featurehub-io/featurehub-sdk-docs/blob/main/specs/featurehub-protocol.yaml)
and [rollout strategy](https://github.com/featurehub-io/featurehub-sdk-docs/blob/main/specs/rollout-strategies.yaml)
specifications. Most applications need no code changes, but go through these steps before upgrading.

1. **Use Python 3.11 or later.** Older versions of Python will stay on 1.x.

2. **Server Evaluated API Keys must choose polling.** In 1.x a Server Evaluated key streamed by default, and the
   context was never sent, so FeatureHub evaluated your features without it. In 2.0 there is no default for these
   keys: unless you choose polling, `init()` (and `new_context()`) raise a `ValueError`. Choose it in code:

   ```python3
   config = FeatureHubConfig(edge_url, [server_eval_key])
   config.use_polling_edge_service(30)  # poll every 30 seconds
   ```

   or set the environment variable `FEATUREHUB_CONNECT_INTERVAL` (for example `FEATUREHUB_CONNECT_INTERVAL=30s`). If you
   create a `StreamingEdgeClient` yourself (for example in a custom edge provider), it now raises a `ValueError` for a
   Server Evaluated key. Client Evaluated keys (those containing `*`) still stream by default.

   The environment variables now use the same names, and the same duration format, as the other FeatureHub SDKs.
   The 1.x `FEATUREHUB_POLL_INTERVAL` (a number of seconds) is now `FEATUREHUB_CONNECT_INTERVAL`, whose value needs a
   unit: `FEATUREHUB_POLL_INTERVAL=30` becomes `FEATUREHUB_CONNECT_INTERVAL=30s`. The old name is still read by
   `use_polling_edge_service()`, as seconds, with a deprecation warning, but only if neither `FEATUREHUB_CONNECT_TYPE`
   nor `FEATUREHUB_CONNECT_INTERVAL` is set.

   `FEATUREHUB_CONNECT_INTERVAL` chooses polling for any key: if it is set, a Client Evaluated key polls too, unless
   your code chooses the edge service itself. If you only want it to set the interval for `use_polling_edge_service()`
   and want a Client Evaluated key to stream otherwise, set `FEATUREHUB_CONNECT_TYPE=streaming` as well.

   `use_polling_edge_service()` no longer defaults to 30 seconds: without an interval it takes
   `FEATUREHUB_CONNECT_INTERVAL` (or the 1.x `FEATUREHUB_POLL_INTERVAL`), and raises a `ValueError` if neither is set.

3. **Check your polling intervals.** An interval must be `0` (poll once) or at least 5 seconds; anything else raises a
   `ValueError`. Check calls to `use_polling_edge_service()` and `update_interval()`, `PollingEdgeService` if you create
   it yourself, and the `FEATUREHUB_CONNECT_INTERVAL` environment variable in every environment you deploy to. The
   `Cache-Control: max-age` of FeatureHub's responses no longer changes the interval (it is for HTTP caches); an
   environment's polling interval set in FeatureHub (`pollInterval`) does.

4. **Check how you use `is_ready()`.** It is now true whenever features are held, including:
   - while a change to a Server Evaluated context's attributes is being fetched (the values for the previous attributes
     are still returned). They are the same user's values, as a Server Evaluated key must only ever have
     [one user, one config and one context](#server-evaluated-api-keys-one-user-one-config-one-context);
   - after FeatureHub has rejected the API key, if features had already been received;
   - after the environment has gone stale.

   The exception is an API key rejected before any features arrived: it then stays false, even if a feature store
   supplies some later.

   If you used `is_ready()` going false to detect a rejected key, use `config.repository().readiness`,
   `connection_failed` or `environment_stale`, or register a listener (see
   [readiness](#3-check-featurehub-repository-readiness-and-request-feature-state)).

5. **Review rollout strategies whose results may change.** Strategy evaluation now follows the specification, which
   fixes bugs but means some users can get a different value than before, with no change to your code. In the
   FeatureHub Admin console, look for strategies that:
   - **stack percentage rollouts** (two or more percentage strategies on one feature). In 1.x only the first was ever
     applied, so users in the later ones got the default value; they now get the later strategy's value.
   - use **`SEMANTIC_VERSION`** attributes. Versions are now [SemVer 2.0.0](https://semver.org): pre-releases are
     understood (`1.2.3-beta` is below `1.2.3`), a missing minor or patch is 0 (`2.0` equals `2.0.0`), and a value
     that is not a version (`1.2.3.4`, `01.2.3`) never matches. `NOT_EQUALS` and `EXCLUDES` now mean *none* of the
     values (1.x matched if the version was unequal to *any* of them, which was almost always true). `INCLUDES` and
     `EXCLUDES` now take [node-semver ranges](https://github.com/npm/node-semver#ranges) (`^1.2`, `~1.2.3`,
     `>=1.0.0 <2.0.0`, `1.x || >=3.0.0`), where 1.x treated them as `EQUALS` and `NOT_EQUALS`: note that `1.2` as a
     range is `1.2.x`. `STARTS_WITH`, `ENDS_WITH` and `REGEX` never match a version.
   - use **`BOOLEAN`** attributes. Only a Python boolean, or the string `"true"` or `"false"` in any case, is a
     boolean. Anything else (`"yes"`, `"1"`, `" true"`) is not, where 1.x read it as false: it now never matches, not
     even `NOT_EQUALS`. Pass Python booleans where you can.
   - use **`NOT_EQUALS` or `EXCLUDES`** with a context attribute that has several values (a list). These now match
     only if *none* of the user's values is excluded: `roles` of `["admin", "viewer"]` no longer matches
     `roles EXCLUDES admin`. In 1.x they matched if any one value was not excluded. A value that doesn't convert to
     the attribute's type (`"abc"` for a `NUMBER`, `"x.y"` for a `SEMANTIC_VERSION`, an IPv6 address for an
     `IP_ADDRESS`) is now ignored, as if it hadn't been supplied, and an attribute with no values left never matches.
   - use **`DATE` or `DATETIME`** attributes. Values are now converted to UTC before being compared (a date-time
     without an offset, or a naive `datetime`, is UTC, never local time), only ISO-8601 strings are date-times, and if
     the context doesn't supply the attribute at all, today's date (or now) is used.
   - use **`NUMBER`** attributes with values your application supplies as strings. Only a string that is exactly a
     decimal number (`"12"`, `"-0.5"`, `"+7"`) is a number: `"12abc"`, `"1e3"`, `" 3"`, `".5"` or `"Infinity"` is not,
     and never matches - not even `NOT_EQUALS`. Pass Python numbers where you can. `INCLUDES`, `EXCLUDES`,
     `STARTS_WITH`, `ENDS_WITH` and `REGEX` never match a number (1.x compared the number's text, so `10` included
     `1`).
   - compare an attribute (other than a `DATE` or `DATETIME`) that the context doesn't supply. It now never matches,
     even if the strategy has no values for it.

6. **Pass context values in their natural types.** `attribute_values()` (and `user_key()`, `version()` and the other
   well-known setters) now take one value or a list, tuple or set of values of any type - strings, numbers, booleans,
   dates, datetimes or enums - and convert them as each strategy needs. Passing `None` removes the attribute.

7. **Caches in front of FeatureHub Edge.** For Server Evaluated keys the `x-featurehub` header (and so the
   `contextSha` query parameter) is now written as the other SDKs write it, and every request carries
   `sdk_version=2`. If a proxy or CDN caches Edge polling responses by URL, expect cache misses once after upgrading.
   Event streams must not be cached at all: a stream that ends within 10 seconds of its request is treated as a
   failure.

8. **Custom repositories and matchers.** `InternalFeatureRepository` has new methods (`readiness`,
   `mark_environment_stale`, `connection_failed`, `environment_stale` and the listener methods), all with default
   implementations, so existing subclasses keep working. `find_interceptor` now also takes `locked`; an override without
   it keeps working, but is not told whether the feature is locked. A custom `StrategyMatcher` that overrides `match()` keeps
   working; it is now given context values as they were supplied (not always strings).

9. **`node-semver` is no longer installed** with the SDK. If your own code imports `nodesemver`, add it to your own
   dependencies.

10. **Value interceptors only change features that exist.** An interceptor (such as the `EnvironmentInterceptor`) no
    longer gives a value for a key the repository has no feature for, or for a getter of another type (`get_flag` on a
    `STRING` feature): both are `None`. Its value is converted to the feature's type, and a value that can't be (a
    `NUMBER` feature intercepted with `"many"`) is `None` rather than an exception. Interceptors now also override
    **locked** features, as in the other SDKs; to leave locked features alone, register it with
    `repository.register_interceptor(interceptor, allow_lock_override=False)`.

11. **Streaming takes a single API key.** With several Client Evaluated keys a stream only ever used the first, and
    ignored the others. That now raises a `ValueError`: poll instead (`use_polling_edge_service()`), as one poll fetches
    the features of every key.

12. **Streaming waits longer after a server error.** After a `5xx` (or another status that is retried) the reconnection
    delay starts at 10 seconds instead of 1, so a failing FeatureHub isn't hammered. Change it with
    `FEATUREHUB_SSE_STATUS_RETRY_DELAY`.

13. **Custom edge services.** `EdgeService.context_change()` now also takes the context's attributes
    (`context_change(header, attributes=None)`), and edge services have a `context_header` property, which every context
    of a config compares itself with. A subclass that overrides `context_change(self, header)` needs the new parameter.
    One that is sent the context should also notify the repository through
    `repository.receiver_for_context(header)`, taken in `context_change()` and kept by each request made for that context.
    It has `notify()` and `mark_environment_stale()`, and ignores whatever arrives after the context has changed again.
    Calling `repository.notify()` directly still works, but features that arrive late would be taken for the new
    context's. It should also implement `carry_on(header, attributes, started)`, which is called on a new edge service
    before it fetches anything. If `header` isn't `None`, a context has already been built: set `context_header` to it,
    take the receiver for it, and send it with the first request. Otherwise, after a reconnection, the features are
    fetched without your user's context until it is built again.
    If it reports anything while it is being made, do that on the thread your `edge_provider` was called on. If another
    connection has replaced it by then, the SDK ignores the report, but it can't tell which connection a report made on
    a thread of your own came from.

14. **One user for each server evaluated key.** `build()` raises an `AnotherUserError` for a context with another
    `user_key` than the first one built, signing in and signing out included. Create a new `FeatureHubConfig` for another
    user, or use a Client Evaluated key (see
    [Server Evaluated API Keys](#server-evaluated-api-keys-one-user-one-config-one-context)).

New in 2.0 and optional to adopt: extra headers for every request to FeatureHub
(`FeatureHubConfig(..., headers={...})`), readiness and failure listeners, waiting for features in `init()`
(`init(wait_for_ready=...)`), feature snapshots for your own server's clients, feature stores (Redis, local YAML),
getting features from Redis alone (`FeatureHubConfig.read_only()`), a
feature updater for tests, passive polling
(`FEATUREHUB_CONNECT_TYPE=passive` or `use_polling_edge_service(interval, passive=True)`), configuration from
`FEATUREHUB_EDGE_URL`, `FEATUREHUB_CLIENT_API_KEY` and `FEATUREHUB_SERVER_API_KEY`, and a configurable streaming backoff
(`FEATUREHUB_SSE_BACKOFF_MULTIPLIER`). See [CHANGELOG.md](CHANGELOG.md) for everything that changed.

## Options to get feature updates

There are 2 ways to request for feature updates via this SDK:

- **SSE (Server Sent Events) realtime updates mechanism**

  In this mode, you will make a connection to the FeatureHub Edge server using the EventSource (based on urllib3's `sseclient-py`), and any updates to any features will come through in _near realtime_, automatically updating the feature values in the repository. This method is recommended for server applications.
  It is only available for Client Evaluated API Keys: this SDK does not send the context over streaming, so Server
  Evaluated API Keys must use polling.

- **FeatureHub polling client (GET request updates)**

    In this mode you can set an interval of 0 (poll just once) or anything from 5 seconds upwards between polling. This is more useful for when you have short term single threaded
    processes like command line tools. Batch tools that iterate over data sets and wish to control when updates happen can also benefit from this method.

- **Your own server's feature snapshots**

    Your server, connected to FeatureHub, can re-serve its features to its own clients, which poll it instead of
    FeatureHub. See [Feature snapshots](#feature-snapshots-serving-features-from-your-own-server).

## Example

Check our example Flask app [here](https://github.com/featurehub-io/featurehub-python-sdk/tree/main/example)

## Quick start

### Connecting to FeatureHub
There are 3 steps to connecting:
1) Copy FeatureHub API Key from the FeatureHub Admin Console
2) Create FeatureHub config
3) Check FeatureHub Repository readiness and request feature state

#### 1. API Key from the FeatureHub Admin Console
Find and copy your API Key from the FeatureHub Admin Console on the API Keys page -
you will use this in your code to configure feature updates for your environments.
It should look similar to this: ```default/71ed3c04-122b-4312-9ea8-06b2b8d6ceac/fsTmCrcZZoGyl56kPHxfKAkbHrJ7xZMKO3dlBiab5IqUXjgKvqpjxYdI8zdXiJqYCpv92Jrki0jY5taE```.
There are two options - a Server Evaluated API Key and a Client Evaluated API Key. More on this [here](https://docs.featurehub.io/#_client_and_server_api_keys)

Client Side evaluation is intended for use in secure environments (such as microservices) and is intended for rapid client side evaluation, per request for example.

Server Side evaluation is more suitable when you are using an _insecure client_. (e.g. command line tool). A Server Evaluated key is for **one user, one `FeatureHubConfig` and one context**, never, ever more (see
[Server Evaluated API Keys](#server-evaluated-api-keys-one-user-one-config-one-context)). A server handling requests
for many users needs a Client Evaluated key.

#### 2. Create FeatureHub config:

Create `FeatureHubConfig`. You need to provide the API Key and the URL of the FeatureHub Edge server.

```python3
from featurehub_sdk.featurehub_config import FeatureHubConfig

edge_url = 'http://localhost:8085/'
client_eval_key = 'default/3f7a1a34-642b-4054-a82f-1ca2d14633ed/aH0l9TDXzauYq6rKQzVUPwbzmzGRqe*oPqyYqhUlVC50RxAzSmx'

config = FeatureHubConfig(edge_url, [client_eval_key])
asyncio.run(config.init()) # run async command in sync

```

If the URL or the API key isn't given, it is read from the environment: `FEATUREHUB_EDGE_URL`, and
`FEATUREHUB_CLIENT_API_KEY` or else `FEATUREHUB_SERVER_API_KEY`. What your code gives always wins.

Unless your code chooses how to get updates (below), the SDK chooses from the environment:

1. `FEATUREHUB_CONNECT_TYPE=active`: **polling** every `FEATUREHUB_CONNECT_INTERVAL`, which must be set.
2. `FEATUREHUB_CONNECT_TYPE=passive`: **passive polling** - features are fetched at start, and then only when they are
   read and are older than `FEATUREHUB_CONNECT_INTERVAL`, which must be set (`0` fetches them once, at start). Nothing
   polls in the background.
3. `FEATUREHUB_CONNECT_TYPE=streaming`: **SSE**, for a Client Evaluated API Key only. `FEATUREHUB_CONNECT_INTERVAL` is
   not used.
4. Only `FEATUREHUB_CONNECT_INTERVAL` set: **polling** at that interval.
5. Neither set: a Client Evaluated API Key uses **SSE**. A Server Evaluated API Key has no default: you must choose
   polling, with `config.use_polling_edge_service()` or the variables above, otherwise a `ValueError` is raised when
   the config is initialised.

`FEATUREHUB_CONNECT_TYPE` is not case sensitive; any other value raises a `ValueError`, as does an interval that is
missing where one is needed.

Intervals, delays and timeouts in environment variables are a single number and a unit, as in the other FeatureHub
SDKs: `30s`, `500ms`, `1.5m`, `1h` (`ms`, `s`, `m` and `h` are understood). A value without a unit, such as `30`, is
invalid, except `0`, and so are compound values such as `1m30s`. `FEATUREHUB_CONNECT_INTERVAL` must be `0` (fetch once)
or at least `5s`.

If the SSE connection fails, it reconnects after a delay that starts at 1 second (10 seconds after a server error, such
as a `503`) and doubles on each consecutive failure up to 30 seconds. These can be changed with the environment
variables `FEATUREHUB_SSE_INITIAL_RETRY_DELAY`, `FEATUREHUB_SSE_STATUS_RETRY_DELAY` and `FEATUREHUB_SSE_MAX_RETRY_DELAY`
(at least 100ms) and `FEATUREHUB_SSE_BACKOFF_MULTIPLIER` (a number, at least 1). A stream takes a single API key: to
get the features of several keys, poll.
It reconnects if connecting takes longer than 12 seconds, or if no data arrives on an open stream for 6 minutes;
these can be changed with `FEATUREHUB_SSE_CONNECT_TIMEOUT` and `FEATUREHUB_SSE_READ_TIMEOUT`. Keep the read timeout
above 5 minutes: when nothing has changed, FeatureHub may hold a connection open, silent, for that long before it says
goodbye, and the SDK reconnects without backing off. A stream that ends within 10 seconds of its request counts as a
failed connection, as does one that ends without FeatureHub saying goodbye. If FeatureHub rejects the API key (any 4xx
response) it stops for good.

If you need to send extra headers with every request to FeatureHub (for example for an API gateway or a proxy in front
of it), pass them to the config. The SDK's own headers take precedence over any of the same name.

```python3
config = FeatureHubConfig(edge_url, [client_eval_key], headers={'X-Api-Gateway-Key': 'secret'})
```

If you decide to use FeatureHub polling client, after initialising the config, you can add this:

```python3
config.use_polling_edge_service(30)
# OR
config.use_polling_edge_service() # uses the environment variable FEATUREHUB_CONNECT_INTERVAL, which must be set
# OR, to poll only when features are read and are older than the interval
config.use_polling_edge_service(30, passive=True)
```

in this case it is configured for requesting an update every 30 seconds. The interval must be 0 (request once) or at
least 5 seconds, otherwise a `ValueError` is raised. If the environment has a polling interval set in FeatureHub, it
replaces yours while FeatureHub sends it (the smallest, with several API keys; never one below 5 seconds), and yours
applies again once it doesn't. It never starts polling again if your interval is 0, but calling `init()` again
makes one more request, with the current context.

You can change this while your application runs: call `use_polling_edge_service()` again, which closes the connection,
then `await config.init()` to start the new one. Contexts you already have carry on with it. `await context.build()`
starts it too and, with passive polling, so does reading a feature. After `config.close()` only `init()` connects again.
The new connection starts afresh, even if the last one was rejected or its environment was stale: until its features
arrive, the ones you have are still used.

Each polling request times out after 12 seconds, which can be changed with the environment variable
`FEATUREHUB_POLLING_REQ_TIMEOUT`.

#### 3. Check FeatureHub Repository readiness and request feature state

Check for FeatureHub Repository readiness:
```python3
 if config.repository().is_ready():
    # do something
```

`is_ready()` is true once features have been received. For more detail, `config.repository().readiness` is one of
(from `featurehub_sdk.client_context import Readiness`):

- `Readiness.NotReady`: no features have been received yet
- `Readiness.Ready`: the features are current
- `Readiness.Stale`: the features are still used, but may not be current - either a Server Evaluated context change is
  being fetched, or FeatureHub has stopped sending updates for good. `config.connection_failed` (the API key was
  rejected) and `config.environment_stale` (the environment is stale) say whether it has stopped
- `Readiness.Failed`: the API key was rejected before any features were received. This is final until the config is
  started again, or its connection is replaced: if a feature store supplies features later they are used, but
  `is_ready()` stays false

`init()` waits for the first poll when polling, but returns as soon as a stream has been started. To wait until the
features have arrived, give it the longest time to wait, in seconds (loading any feature stores and the first poll
included). If they haven't arrived by
then, or FeatureHub rejects the API key first, it raises `FeatureHubNotReadyError` (whose `readiness` says which).
Features that arrive just before FeatureHub stops sending updates (a stale environment) count as arrived.

If the features just haven't arrived in time (`Readiness.NotReady`), the config keeps trying: you can carry on, and it
becomes ready when they arrive. With passive polling it only asks again when a feature is read. There are two exceptions:
with a polling interval of 0 it asked once and doesn't ask again (call `init()` again to), and if
`config.environment_stale` is true FeatureHub will send nothing more. Call `config.close()` if you want to give up
instead. If the API key was rejected (`Readiness.Failed`), the config has been closed:

```python3
from featurehub_sdk.featurehub_config import FeatureHubNotReadyError

try:
    asyncio.run(config.init(wait_for_ready=10))
except FeatureHubNotReadyError as e:
    print(f"no features: {e} ({e.readiness})")
```

Call `config.close()` when you have finished with the config: it stops the connection and closes any feature stores. The
last features can still be read, but reading them or building a context doesn't connect again. To start again, call
`init()`: it makes one new connection, even if the last one was rejected or its environment was stale, and contexts you
already have use it. A closed Redis store can't be used again, so
if the config has one (a read-only config always does), create a new config and store instead.

You can also listen for these changes. Each register call returns a function that removes the listener. Listeners are
called one at a time, in order, on a thread of the SDK's own (or, when you register one and there is already something to
tell it, on yours). They should return quickly, as one that doesn't holds up the other listeners. Nothing else waits for
a listener for more than about half a second, so if one takes longer, `build()`, `init()` or `close()` may return before
it has finished. An exception in one is logged and doesn't affect the others. A listener that uses an asyncio event loop
has to hand its work to that loop, with `loop.call_soon_threadsafe()` for example.

`Readiness.Stale` means there are features to use, just as `Readiness.Ready` does. If you use a listener to wait for the
first features, carry on for either: when the first features arrive and FeatureHub then stops sending updates, the
listener may only be told `Stale`.

```python3
from featurehub_sdk.client_context import Readiness

repo = config.repository()

# called at once with the current readiness, then whenever it changes. a poll that brings the same features changes
# nothing, so it isn't called for it
remove = repo.register_readiness_listener(lambda readiness: print(f"features are {readiness.value}"))

# each called once, when it happens (or at once, if it already has), after any readiness change it causes. these are
# the only reliable signal that updates have stopped for good: during a context change readiness is already Stale
config.register_connection_failed_listener(lambda: print("FeatureHub rejected the API key"))
config.register_environment_stale_listener(lambda: print("the environment is stale, no more updates will arrive"))

# called with a feature whenever its value or lock changes (or it arrives, or is removed)
repo.register_feature_listener('new-checkout', lambda feature: print(f"new-checkout is now {feature.get_flag}"))

# called with the keys of the features that changed, whenever features change after the first set
repo.register_features_changed_listener(lambda keys: print(f"changed: {keys}"))

remove()  # stop listening
```

If you are not intending to use rollout strategies, you can pass empty context to the SDK:

**Synchronous function:**

```python3
    def name_arg(name):
        if config.new_context().build_sync().feature('FEATURE_TITLE_TO_UPPERCASE').get_flag:
            return "HELLO WORLD"
        else:
            return "hello world"
```

**Asynchronous function:**

```python3
async def async_name_arg(name):
        ctx = await config.new_context().build()
        if ctx.feature('FEATURE_TITLE_TO_UPPERCASE').get_flag:
            return "HELLO WORLD"
        else:
            return "hello world"
```


If you are using rollout strategies and targeting rules they are all determined by the active _user context_. In this example we pass `user_key` to the context :

**Synchronous function:**

```python3
    def name_arg(name):
        if config.new_context().user_key(name).build_sync().feature('FEATURE_TITLE_TO_UPPERCASE').get_flag:
            return "HELLO WORLD"
        else:
            return "hello world"
```

**Asynchronous function:**

```python3
async def async_name_arg(name):
        ctx = await config.new_context().user_key(name).build()
        if ctx.feature('FEATURE_TITLE_TO_UPPERCASE').get_flag:
            return "HELLO WORLD"
        else:
            return "hello world"
```

The examples above, which build a new context for each request, are for **Client Evaluated** keys: each context is
evaluated locally, so any number of threads and users can have their own contexts at the same time.

#### Servers that fork

Polling, streaming and the feature stores each use a thread and a connection. Neither can be shared with a forked process,
so with a server that forks (Gunicorn or uWSGI with preloading, Celery) create the `FeatureHubConfig` and its stores in
each worker, after the fork: in Gunicorn's `post_fork` hook, for example. Otherwise a worker can go on using the features
it was forked with.

#### Server Evaluated API Keys: one user, one config, one context

**A Server Evaluated key is for one user, with one `FeatureHubConfig` and one context. Never, ever use one for more
than one user.** A server handling many users needs a **Client Evaluated** key.

FeatureHub evaluates the features for the context, and the SDK holds only that one set of features: every context
created by `config.new_context()` shares it. The SDK enforces the rule: the first context you build says who the user is,
and `build()` raises an `AnotherUserError` (a `ValueError`) for a context with any other `user_key`. No request is made,
and the features stay as they were. A context with no `user_key`, or an empty one, is an anonymous user, so signing in and
signing out are changes of user too: set the `user_key` before the first `build()`. When a different user signs in, close
the config and create a new one for them: calling `init()` on the closed one starts it again for the same user only. A
`features_url` with `send_context=True` is for one user too.

Create the context once, for your one user, and keep it. If that user's attributes change, change them on the same
context and build it again:

```python3
ctx = await config.new_context().user_key('alice').build()

# later, when the same user upgrades their account
await ctx.attribute_values('plan', ['premium']).build()
```

Until the features for the new attributes arrive, the repository is `Readiness.Stale` and still returns that user's
previous values. `build()` waits for them, for up to 10 seconds. If they take longer, or the request fails, it logs that
and returns, still `Readiness.Stale`; features that arrive later are still used. If the attributes change again before
the first change has finished, both calls wait for the newest features.
Building with the same attributes again makes a new request; once the features have arrived it does nothing.

See more options to request feature states [here](https://github.com/featurehub-io/featurehub-python-sdk/blob/main/featurehub_sdk/client_context.py)

## Feature snapshots: serving features from your own server

Your own server, connected to FeatureHub, can re-serve the features it holds to its own clients (browsers, other
services) as feature snapshots, so they don't connect to FeatureHub themselves. The format is shared with the other
FeatureHub SDKs, so the clients can use any of them.

The server must use a **Client Evaluated** API key, so it has every feature's rollout strategies and can evaluate them
for each request. `FeatureSnapshotServer` refuses a config with a Server Evaluated key, or with a `features_url` and
`send_context=True`, as every client would get the server's own context's values. It works with any web framework: give it the request's query string (or its parameters)
and its `If-None-Match` header, and answer with the status, headers and body it returns. It answers `304` when the
client's ETag is current, `400` for an invalid context and `503` until the server has features.

```python3
from flask import Flask, Response, request
from featurehub_sdk.snapshot_server import FeatureSnapshotServer

app = Flask(__name__)
snapshots = FeatureSnapshotServer(config)  # config: a FeatureHubConfig with a Client Evaluated key, initialised

@app.get("/features")
def features():
    answer = snapshots.handle(request.query_string, request.headers.get("If-None-Match"))
    return Response(answer.body, status=answer.status, headers=answer.headers)
```

A request's query parameters are its context (`/features?userkey=user-123&country=nz&tags=a&tags=b`): every feature is
evaluated for it, and the clients get no strategies. **A request with no query parameters** is evaluated as for an
empty context by default. If your clients evaluate the strategies themselves (a snapshot client with
`send_context=False`, the default, sends no context), create the server with
`FeatureSnapshotServer(config, include_strategies_without_context=True)`: those requests then get the features as
FeatureHub delivered them, strategies included. Without it, such clients get every feature's default value, whatever
their own context. Serving strategies exposes every strategy and its values, so only do it for clients you trust.

For browsers on another origin, pass `cors=True` and answer the `OPTIONS` preflight with `snapshots.options()`.

The ETag is the snapshot's sha in quotes: it changes when the features change, and differs by context and between
evaluated features and features with their strategies. It does not change as time passes, so a `DATE` or `DATETIME`
attribute that the request doesn't supply (which is compared with the current time) can leave a client with an old
value, getting `304`s, until the features next change. Don't rely on evaluated snapshots for strategies that must
change at a moment in time.

To build a snapshot yourself, `config.repository().feature_snapshot(context, include_strategies=False)` returns a
`FeatureSnapshot` (`.features`, `.sha`, `.etag`, `.to_json()`), with the same rules.

## Getting features from your own server

A config with `features_url` (instead of `edge_url` and `api_keys`) polls a snapshot server rather than FeatureHub. It
is only polled, never streamed, and needs an interval, in code or from `FEATUREHUB_CONNECT_INTERVAL`
(`FEATUREHUB_CONNECT_TYPE=passive` polls passively):

```python3
config = FeatureHubConfig(features_url='https://my-app.example.com/features')
config.use_polling_edge_service(30)
asyncio.run(config.init())
```

By default the features come with their strategies, and each context is evaluated locally, so a context per request
works as with a Client Evaluated key (this needs a server that serves strategies without a context, above). With
`send_context=True` the context is sent as query parameters instead, and the server evaluates the features for it:
the client must then have only **one user, one config and one context**, as with a Server Evaluated key (see
[Server Evaluated API Keys](#server-evaluated-api-keys-one-user-one-config-one-context)). The client sends `If-None-Match`, so an
unchanged set of features is a `304`. A `4xx` response other than `429` stops it for good; anything else is retried at
the next poll.

## Feature stores

A feature store keeps a copy of the features outside the repository, or supplies features of its own, so that they are
there before (or without) FeatureHub's. Add stores to the config before `init()`, which attaches them, in order, before
it connects; `close()` closes them.

If you write a store of your own, end the name of its source with `-store`, for example
`repository.notify('features', features, 'my-cache-store')`. That tells the SDK that the features are a copy, which may be
out of date. Features from a source with any other name count as FeatureHub's own, and a Redis store shares them with
other processes.

### Redis

`RedisFeatureStore` (install `featurehub-sdk[redis]`) shares one copy of an environment's features between processes:
each starts with them, and gets the updates other processes write, even if its own connection to FeatureHub fails. Its
keys (`featurehub_<environment id>` and `featurehub_<environment id>_sha`) and format are those of the other FeatureHub
SDKs. Writes merge with what other processes wrote, keeping the newer version of each feature, and features deleted in
FeatureHub are removed. It needs a Client Evaluated key, as features evaluated for one context are not shared, and only
one: with several API keys it logs an error and isn't used. Redis Cluster is not supported.

```python3
import redis
from featurehub_sdk.redis_store import RedisFeatureStore

config.add_store(RedisFeatureStore(redis.Redis(host='localhost', port=6379)))
asyncio.run(config.init())
```

Add the store before anything starts getting features: call `add_store()` and then `init()`, and only then build
contexts. A store that is attached later isn't given what FeatureHub has already sent. It can bring back the old key of a
renamed feature, and it leaves an empty Redis empty until a feature next changes.

It also takes a `url`, a key `prefix` (default `featurehub`), and how often to check for other processes' writes
(`refresh_interval`, in seconds: more than 0, and 5 minutes by default).

The SDK keeps URLs, API keys and passwords out of what it logs and raises. A Redis client that you create is yours to
look after, though: its `repr()` has the password, which an error reporter can send if the client is a local variable in
your code. redis-py also has loggers of its own: at debug level `push_response` writes the messages that Redis pushes, and
those under `redis` write what a credential provider you give the client reports.

If Redis can't be reached, the store logs it and your application carries on with FeatureHub's features. If Redis loses
the features (it is flushed, for example), the next update from FeatureHub writes them all again. Only FeatureHub's own
features are written to Redis, not those of another store.

The store has a thread of its own, which does not survive a fork: create it in each worker (see
[Servers that fork](#servers-that-fork)).

A store belongs to the one config that attached it. Given to a second config, it is refused: that is logged, the second
config carries on without it, and closing that config leaves the store working for the first.

#### Read-only: features from Redis alone

A process that can't, or shouldn't, connect to FeatureHub can get its features from Redis alone: a short-lived job, one
of many workers, or one whose Redis credentials only allow reading. Choose it with `FeatureHubConfig.read_only()`:

```python3
config = FeatureHubConfig.read_only(RedisFeatureStore(url='redis://localhost:6379'), api_key=client_eval_key)
asyncio.run(config.init(wait_for_ready=10))
```

**Another process has to keep Redis up to date**: at least one application, using any FeatureHub SDK, with a connection
to FeatureHub and a Redis store that is not read-only, for the same environment, Redis and `prefix`.

- The API key must be a Client Evaluated one with an environment id in it, and only names the environment. Without `api_key` it comes from
  `FEATUREHUB_CLIENT_API_KEY`. `FEATUREHUB_EDGE_URL` and the other environment variables are ignored.
- Redis is read by `init()`, and then every 5 seconds; give the store a `refresh_interval` (in seconds) to change that.
- Nothing is ever written to Redis. The Redis user only needs `GET` and `MGET`.
- If Redis fails, or loses the features, the features the process has are kept, and it goes on looking.
- If there are no features when `wait_for_ready` runs out, `init()` raises `FeatureHubNotReadyError`, but the config is
  not closed: it becomes ready once there are features in Redis. Call `close()` if you don't want it to.
- There is no feature updater, as there is no connection to FeatureHub.

### Local YAML, for development

`LocalYamlFeatureStore` and `LocalYamlValueInterceptor` (install `featurehub-sdk[yaml]`) give features their values
from a YAML file: the file named, else `FEATUREHUB_LOCAL_YAML`, else `featurehub-features.yaml` in the current
directory.

```yaml
flagValues:
  new-checkout: true
  greeting: hello
  max-items: 42
  settings: {colour: blue}
```

The store creates a feature for every entry, so they all exist; the interceptor supplies the values (converted to each
feature's type) and, with `watch_for_changes=True`, picks up edits to the file. When FeatureHub's features arrive they
replace the store's (flags only in the file are removed), and the interceptor keeps overriding the flags in both.

```python3
from featurehub_sdk.yaml_store import LocalYamlFeatureStore, LocalYamlValueInterceptor

config.repository().register_interceptor(LocalYamlValueInterceptor(watch_for_changes=True))
config.add_store(LocalYamlFeatureStore())
```

An interceptor never creates a feature: on its own, it only overrides features that FeatureHub (or a store) supplies.

## Changing features, for tests

A `FeatureUpdater` changes a feature's value or lock in an environment through FeatureHub Edge, with the environment's
API key, whose service account needs the permission for it (`CHANGE_VALUE`, `LOCK` or `UNLOCK`). It is for tests and
test tools: FeatureHub makes the change, and it reaches every client later through their usual polling or streaming.

```python3
updater = config.feature_updater()  # or FeatureUpdater(edge_url, api_key)

result = updater.update('new-checkout', True)          # set a value
updater.update('settings', {'colour': 'green'})        # a JSON feature's value, sent as its JSON text
updater.update('new-checkout', lock=True)              # lock it
updater.update('greeting', 'hi', lock=False)           # unlock and change it in one update
updater.update('greeting', update_value=True)          # clear the value (not possible for a flag)

if not result.success:
    print(result.outcome, result.status, result.retry_after)
```

It never raises for an HTTP status or a network error: `result.outcome` says what happened (`APPLIED`, `UNCHANGED`,
`INVALID`, `FORBIDDEN`, `NOT_FOUND`, `NOT_POSSIBLE`, `UNAVAILABLE` or `FAILED`). It never retries either, so a test that
needs a change to have been made should watch for it through a client, and repeat it if it doesn't arrive (FeatureHub
can lose an update that races another). `update_async()` does the same without blocking the event loop.
