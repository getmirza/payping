from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from importlib.metadata import version as package_version
from typing import Any

from fastapi import FastAPI

from app.payments.routes import router
from app.payments.store import create_store
from app.settings import Settings, settings
from app.tracing import install_tracing


def create_app(
    configuration: Settings = settings,
    store_factory: Callable[..., Any] = create_store,
) -> FastAPI:
    @asynccontextmanager
    async def app_lifespan(application: FastAPI) -> AsyncIterator[None]:
        store, client = await store_factory(
            configuration.mongo_uri, configuration.mongo_database
        )
        try:
            await store.initialize(configuration.legacy_database_path)
            application.state.payment_store = store
            application.state.settings = configuration
            application.state.mongo_client = client
            yield
        finally:
            await client.close()

    application = FastAPI(
        title="Mirza PayPing Payment Provider",
        version=package_version("mirza-payping-ipg"),
        docs_url="/api/payping/v1/docs",
        openapi_url="/api/payping/v1/openapi.json",
        lifespan=app_lifespan,
    )
    application.state.settings = configuration
    application.include_router(router)
    install_tracing(application)
    return application


app = create_app()
