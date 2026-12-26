# Setup

The example uses the SDK from the repository root (see `[tool.uv.sources]` in `pyproject.toml`),
so changes to the SDK are picked up without publishing it.

````
uv venv
source .venv/bin/activate
uv sync
uv run main.py
````

# Docker

The `Dockerfile` lives in the repository root so the image can include the local SDK. Build it
from the root (or run `./make-image.sh` from this folder):

````
docker build -t featurehub/python-example:1.0 .
````

# Settings

Set these environment variables to choose how the example gets its features:

- `FEATUREHUB_EDGE_URL`, and `FEATUREHUB_CLIENT_API_KEY` or `FEATUREHUB_SERVER_API_KEY` (the client key is used if both
  are set). A server evaluated key has to poll, and there is no `/features` endpoint with one. It is only supported
  here for the e2e tests: a server evaluated key's config must only ever have one user, so the example creates one for
  each user, each polling FeatureHub. Your own server needs a client evaluated key
- `FEATUREHUB_CONNECT_INTERVAL` (such as `5s`): poll at that interval rather than stream
- `FEATUREHUB_REDIS_URL` (such as `redis://localhost:6379`): share the features with other processes through Redis
- `FEATUREHUB_READ_ONLY=true`, with `FEATUREHUB_REDIS_URL`: get the features from Redis alone, with no connection to
  FeatureHub. Another process has to keep Redis up to date: run a second example, on another `PORT`, with only
  `FEATUREHUB_REDIS_URL` set
