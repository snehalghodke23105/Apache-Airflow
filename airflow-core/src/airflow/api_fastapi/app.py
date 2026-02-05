# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements...

from __future__ import annotations

import threading
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from functools import cache
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.routing import Mount

from airflow.api_fastapi.common.dagbag import create_dag_bag
from airflow.api_fastapi.core_api.app import (
    init_config,
    init_error_handlers,
    init_flask_plugins,
    init_middlewares,
    init_views,
)
from airflow.api_fastapi.execution_api.app import create_task_execution_api_app
from airflow.configuration import conf
from airflow.exceptions import AirflowConfigException
from airflow.utils.providers_configuration_loader import providers_configuration_loaded

if TYPE_CHECKING:
    from airflow.api_fastapi.auth.managers.base_auth_manager import BaseAuthManager


API_BASE_URL = conf.get("api", "base_url", fallback="")
if not API_BASE_URL or not API_BASE_URL.endswith("/"):
    API_BASE_URL += "/"
API_ROOT_PATH = urlsplit(API_BASE_URL).path

AUTH_MANAGER_FASTAPI_APP_PREFIX = f"{API_ROOT_PATH}auth"
RESERVED_URL_PREFIXES = ["/api/v2", "/ui", "/execution"]

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with AsyncExitStack() as stack:
        for route in app.routes:
            if isinstance(route, Mount) and isinstance(route.app, FastAPI):
                await stack.enter_async_context(
                    route.app.router.lifespan_context(route.app),
                )
        app.state.lifespan_called = True
        yield

def get_auth_manager_cls() -> type[BaseAuthManager]:
    auth_manager_cls = conf.getimport(section="core", key="auth_manager")

    if not auth_manager_cls:
        raise AirflowConfigException(
            "No auth manager defined in the config. Please specify one using section/key [core/auth_manager]."
        )

    return auth_manager_cls


def _ensure_auth_lock(app: FastAPI) -> None:
    if not hasattr(app.state, "auth_manager_lock"):
        app.state.auth_manager_lock = threading.RLock()


def _create_auth_manager_if_missing(app: FastAPI) -> BaseAuthManager:
    _ensure_auth_lock(app)

    with app.state.auth_manager_lock:
        if not hasattr(app.state, "auth_manager"):
            auth_manager_cls = get_auth_manager_cls()
            app.state.auth_manager = auth_manager_cls()
            app.state.auth_manager_initialized = False

    return app.state.auth_manager


def init_auth_manager(app: FastAPI | None = None) -> BaseAuthManager:
    """
    Initialize and attach the auth manager to FastAPI app.
    Thread-safe and app-lifecycle scoped.
    """
    if app is None:
        raise RuntimeError("init_auth_manager requires FastAPI app instance")

    am = _create_auth_manager_if_missing(app)

    with app.state.auth_manager_lock:
        if not app.state.auth_manager_initialized:
            am.init()
            app.state.auth_manager_initialized = True

            auth_manager_fastapi_app = am.get_fastapi_app()
            if auth_manager_fastapi_app:
                app.mount("/auth", auth_manager_fastapi_app)

    return am


def get_auth_manager(app: FastAPI) -> BaseAuthManager:
    """
    Return app-scoped auth manager.
    """
    return _create_auth_manager_if_missing(app)


@providers_configuration_loaded
def create_app(apps: str = "all") -> FastAPI:
    apps_list = apps.split(",") if apps else ["all"]

    app = FastAPI(
        title="Airflow API",
        description="Airflow API...",
        lifespan=lifespan,
        root_path=API_ROOT_PATH.removesuffix("/"),
        version="2",
    )

    dag_bag = create_dag_bag()

    if "all" in apps_list or "execution" in apps_list:
        task_exec_api_app = create_task_execution_api_app()
        task_exec_api_app.state.dag_bag = dag_bag
        init_error_handlers(task_exec_api_app)
        app.mount("/execution", task_exec_api_app)

    if "all" in apps_list or "core" in apps_list:
        app.state.dag_bag = dag_bag
        init_plugins(app)
        init_auth_manager(app)
        init_flask_plugins(app)
        init_views(app)
        init_error_handlers(app)
        init_middlewares(app)

    init_config(app)

    return app


@cache
def cached_app(config=None, testing=False, apps="all") -> FastAPI:
    return create_app(apps=apps)


def purge_cached_app() -> None:
    """
    Remove cached FastAPI app instance.
    Auth manager lifecycle is tied to app and will be recreated.
    """
    cached_app.cache_clear()




def init_plugins(app: FastAPI) -> None:
    from airflow import plugins_manager

    apps, root_middlewares = plugins_manager.get_fastapi_plugins()

    for subapp_dict in apps:
        name = subapp_dict.get("name")
        subapp = subapp_dict.get("app")

        if subapp is None:
            log.error("'app' key is missing for the fastapi app: %s", name)
            continue

        url_prefix = subapp_dict.get("url_prefix")
        if not url_prefix:
            log.error("'url_prefix' key invalid for fastapi app: %s", name)
            continue

        if any(url_prefix.startswith(prefix) for prefix in RESERVED_URL_PREFIXES):
            log.error("Plugin %s attempted to use reserved url_prefix '%s'", name, url_prefix)
            continue

        log.debug("Adding subapplication %s under prefix %s", name, url_prefix)
        app.mount(url_prefix, subapp)

    for middleware_dict in root_middlewares:
        name = middleware_dict.get("name")
        middleware = middleware_dict.get("middleware")
        args = middleware_dict.get("args", [])
        kwargs = middleware_dict.get("kwargs", {})

        if middleware is None:
            log.error("'middleware' key is missing for the fastapi middleware: %s", name)
            continue

        if not callable(middleware):
            log.error("'middleware' value for %s should be callable: %s", name, middleware)
            continue

        log.debug("Adding root middleware %s", name)
        app.add_middleware(middleware, *args, **kwargs)
