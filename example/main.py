#!/usr/bin/env python3
"""
Documentation

See also https://www.python-boilerplate.com/flask
"""
import os
import asyncio
import logging.config
import threading
from contextlib import nullcontext
from typing import List

from flask import Flask, jsonify, abort, request, Response
from flask_cors import CORS

from featurehub_sdk.client_context import ClientContext, Readiness
from featurehub_sdk.version import sdk_version
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.snapshot_server import FeatureSnapshotServer

# GET /features re-serves this server's features to its own clients (feature snapshots). A request with no query
# parameters is evaluated as for an empty context unless this is True, when it gets the features with their strategies
# (for clients that evaluate locally, such as FeatureHubConfig(features_url=...) without send_context). Serving
# strategies exposes every one of them and their values: only do it for clients you trust
SERVE_STRATEGIES_WITHOUT_CONTEXT = False

app = None

users = dict()
config: FeatureHubConfig = None

class Todo:
    def __init__(self, todo_id, title, resolved):
        self.todo_id = todo_id
        self.title = title
        self.resolved = resolved

    def __str__(self):
        return f"{self.todo_id} {self.title} {self.resolved}"

    def to_dict(self):
        return {'id': self.todo_id,
                'title': self.title,
                'resolved': self.resolved}

# this server's FeatureHub configuration, from the environment:
# - FEATUREHUB_CLIENT_API_KEY, or else FEATUREHUB_SERVER_API_KEY, which has to poll (FEATUREHUB_CONNECT_INTERVAL). the
#   server key is only for the e2e tests: it must only ever have one user, so a real server needs a client evaluated key
# - FEATUREHUB_REDIS_URL shares the features with other processes through Redis. with FEATUREHUB_READ_ONLY=true they come
#   from Redis alone, and another process has to keep it up to date
def featurehub_config() -> FeatureHubConfig:
    edge_url = os.environ.get("FEATUREHUB_EDGE_URL") or "http://localhost:8085"
    api_key = os.environ.get("FEATUREHUB_CLIENT_API_KEY") or os.environ.get("FEATUREHUB_SERVER_API_KEY") or \
        "default/845717ab-357e-4ce6-953c-2cb139974f2d/Zmv6OWy9K76IqnfeglTwSJoHbAAqhf*rjXljuNvAtoPVM4tpPIn"
    redis_url = os.environ.get("FEATUREHUB_REDIS_URL")

    if os.environ.get("FEATUREHUB_READ_ONLY", "").strip().lower() == "true":
        if not redis_url:
            raise ValueError("FEATUREHUB_READ_ONLY needs FEATUREHUB_REDIS_URL, as the features come from Redis alone")
        print("reading features from redis, with no connection to featurehub")
        return FeatureHubConfig.read_only(RedisFeatureStore(url=redis_url), api_key)

    fh_config = FeatureHubConfig(edge_url, [api_key])
    if redis_url:
        print("sharing features through redis")
        fh_config.add_store(RedisFeatureStore(url=redis_url))

    # streams by default; the SDK polls instead if FEATUREHUB_CONNECT_INTERVAL is set (a number and a unit, such as
    # 30s: 0 to poll once, otherwise at least 5s), passively with FEATUREHUB_CONNECT_TYPE=passive. to
    # choose polling in code, call fh_config.use_polling_edge_service(interval)
    if os.environ.get("FEATUREHUB_CONNECT_INTERVAL"):
        print(f"polling featurehub, interval {os.environ.get('FEATUREHUB_CONNECT_INTERVAL')}"
              f"{' (passive)' if os.environ.get('FEATUREHUB_CONNECT_TYPE', '').strip().lower() == 'passive' else ''}")
    return fh_config

def create_app(config=None):
    logging.config.fileConfig('logging.conf')

    app = Flask(__name__)

    # See http://flask.pocoo.org/docs/latest/config/
    app.config.update(dict(DEBUG=True))
    app.config.update(config or {})

    # Setup cors headers to allow all domains
    # https://flask-cors.readthedocs.io/en/latest/
    CORS(app)

    print(f"Using featurehub version {sdk_version}")
    fh_config = featurehub_config()

    print("starting featurehub")
    asyncio.run(fh_config.init())

    # don't copy this: a server evaluated key must only ever have one user, but the e2e tests run several through this
    # server. the lock is held from building a context until its features have been read, so that another request can't
    # replace them in between. a client evaluated key's contexts don't affect each other, so nothing has to wait
    context_lock = nullcontext() if fh_config.client_evaluated() else threading.Lock()

    # build() returns after 10 seconds, or if the request fails, with the previous context's features still held: with
    # several users those would be someone else's, so the request fails instead
    def check_current():
        if not fh_config.client_evaluated() and fh_config.repository().readiness != Readiness.Ready:
            abort(503)

    # Definition of the routes. Put them into their own file. See also
    # Flask Blueprints: http://flask.pocoo.org/docs/latest/blueprints

    @app.route("/async-name/<name>")
    async def async_name_arg(name):
        with context_lock:
            ctx = await fh_config.new_context().user_key(name).build()
            check_current()
            uppercase = ctx.feature('FEATURE_TITLE_TO_UPPERCASE').get_flag
        return "HELLO WORLD" if uppercase else "hello world"

    @app.route("/name/<name>")
    def name_arg(name):
        with context_lock:
            ctx = fh_config.new_context().user_key(name).build_sync()
            check_current()
            uppercase = ctx.feature('FEATURE_TITLE_TO_UPPERCASE').get_flag
        return "HELLO WORLD" if uppercase else "hello world"


    # not with a server evaluated key: every client would get the values for this server's own context
    if fh_config.client_evaluated():
        snapshots = FeatureSnapshotServer(fh_config,
                                          include_strategies_without_context=SERVE_STRATEGIES_WITHOUT_CONTEXT)

        @app.route("/features")
        def features():
            answer = snapshots.handle(request.query_string, request.headers.get("If-None-Match"))
            return Response(answer.body, status=answer.status, headers=answer.headers)

    @app.route("/foo/<someId>")
    def foo_url_arg(someId):
        return jsonify({"echo": someId})

    # /todo/:user/:id/resolve
    @app.route("/todo/<user>/<id>/resolve", methods = ["PUT"])
    def resolve_to(user, id):
        for todo in user_todos(user):
            if todo.todo_id == id:
                todo.resolved = True
                return todo_list(user), 200

        return "", 404

    # delete: /todo/:user/:id
    @app.route("/todo/<user>/<id>", methods = ["DELETE"])
    def delete_todo(user, id):
        todos = user_todos(user)
        for todo in todos:
            if todo.todo_id == id:
                todos.remove(todo)
                return todo_list(user), 200

        return "", 404

    # # /delete('/todo/:user/:id')
    # @app.route("/todo/<user>/<id>/resolve", methods = ["DELETE"])
    # def resolve_to(user, id):
    #     print(user, id)
    #     return 'wat'

    # delete('/todo/:user') do
    @app.route("/todo/<user>", methods = ["DELETE"])
    def delete_user(user):
        if user in users:
            del users[user]

        return "", 204

        # return "", 404

    # post('/todo/:user')
    @app.route("/todo/<user>", methods = ["POST"])
    def create_user_todo(user):
        data = request.json
        print(data)

        if data['title'] is None:
            return "", 400

        todos = user_todos(user)
        print(todos)
        todos.append(Todo(data["id"], data["title"], data.get("resolved") or False ))
        print(todos)

        return todo_list(user), 201

    @app.route("/health/liveness", methods = ["GET"])
    def get_liveness():
        return "OK"

    @app.route("/health/readiness", methods = ["GET"])
    def get_health_check():
        if fh_config.repository().is_ready():
            return "OK"

        return "", 500

    def user_todos(user) -> List[Todo]:
        return users.setdefault(user, [])

    def process_title(ctx: ClientContext, title: str) -> str:
        new_title = title

        if ctx.is_set("FEATURE_STRING") and title == "buy":
            new_title = f"{title} {ctx.get_string('FEATURE_STRING')}"

        if ctx.is_set("FEATURE_NUMBER") and title == 'pay':
            new_title = f"{title} {ctx.get_number('FEATURE_NUMBER')}"

        if ctx.is_set('FEATURE_JSON') and title == 'find':
            new_title = f"{title} {ctx.get_json('FEATURE_JSON')['foo']}"

        if ctx.is_enabled('FEATURE_TITLE_TO_UPPERCASE'):
            new_title = new_title.upper()

        return new_title

    def todo_list(user: str) -> Response:
        todos = user_todos(user)
        new_todos = []

        with context_lock:
            ctx = fh_config.new_context().user_key(user).build_sync()
            check_current()
            for todo in todos:
                new_todos.append(Todo(todo.todo_id, process_title(ctx, todo.title), todo.resolved).to_dict())

        return jsonify(new_todos)

    @app.route("/todo/<user>", methods = ["GET"])
    def get_list(user):
        return todo_list(user), 200

    return app

if __name__ == "__main__":
    if app is None:
        port = int(os.environ.get("PORT", 8099))
        app = create_app()
        app.run(host="0.0.0.0", port=port, use_reloader=False)
