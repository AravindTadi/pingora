"""FastAPI application factory and lifecycle (background workers start with the app)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.ai.llm import LLMClient, build_llm_client
from app.ai.orchestrator import Orchestrator
from app.api.routes import access, clover, health, menu, orders, printing, restaurants, webhooks
from app.channels.types import ChannelSender
from app.config import Settings, get_settings
from app.db.session import dispose_engine, get_sessionmaker, init_engine
from app.integrations.pos import runtime as pos_runtime
from app.integrations.pos.clover.service import CloverService
from app.integrations.pos.types import PosError, ReauthRequired
from app.integrations.secrets import DefaultSecretStore, SecretStore
from app.integrations.twilio.client import TwilioWhatsAppClient
from app.integrations.twilio.credentials import TwilioCredentialResolver
from app.integrations.twilio.provisioning import TwilioProvisioningClient
from app.integrations.whatsapp.client import WhatsAppClient
from app.logging_config import configure_logging, get_logger
from app.services.errors import DomainError
from app.services.notifications import NotificationService, OutboxRelay
from app.services.onboarding import TwilioSubaccountOnboarding, WhatsAppOnboarding
from app.worker.pos_worker import PosWorker
from app.worker.processor import InboundProcessor
from app.worker.queue import LocalQueue

log = get_logger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    llm: LLMClient | None = None,
    sender: ChannelSender | None = None,
    secret_store: SecretStore | None = None,
    onboarding: WhatsAppOnboarding | None = None,
    clover_http: httpx.AsyncClient | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        sessionmaker = init_engine(settings)
        # Per-restaurant Twilio credentials: read from the secret store, cached in memory.
        # One resolver serves webhook verification, sending and onboarding.
        secrets = secret_store or DefaultSecretStore(settings)
        twilio_credentials = TwilioCredentialResolver(settings, secrets)
        whatsapp_onboarding = onboarding
        if sender is not None:
            channel_sender: ChannelSender = sender
        elif settings.whatsapp_provider == "meta":
            channel_sender = WhatsAppClient(settings)
        else:
            channel_sender = TwilioWhatsAppClient(settings, credentials=twilio_credentials)
            if not settings.twilio_credentials_configured:
                log.warning("twilio.not_configured", hint="set TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN")
        if whatsapp_onboarding is None and settings.whatsapp_provider == "twilio":
            whatsapp_onboarding = TwilioSubaccountOnboarding(
                settings, TwilioProvisioningClient(settings), secrets, twilio_credentials
            )
        orchestrator = Orchestrator(llm or build_llm_client(settings), settings)
        processor = InboundProcessor(sessionmaker, orchestrator, channel_sender)
        queue = LocalQueue(processor.handle, settings.worker_concurrency, on_dead_letter=processor.on_dead_letter)
        relay = OutboxRelay(sessionmaker, NotificationService(channel_sender), settings.outbox_poll_interval_seconds)

        # Clover POS: nothing is built, routed or polled unless the platform switched it on.
        clover_service: CloverService | None = None
        pos_worker: PosWorker | None = None
        if settings.clover_enabled:
            clover_service = CloverService(settings, secrets=secrets, sessionmaker=get_sessionmaker, http=clover_http)
            pos_worker = PosWorker(sessionmaker, clover_service, settings)
        pos_runtime.set_clover(clover_service)

        app.state.settings = settings
        app.state.clover = clover_service
        app.state.pos_worker = pos_worker
        app.state.sessionmaker = sessionmaker
        app.state.channel_sender = channel_sender
        app.state.twilio_credentials = twilio_credentials
        app.state.whatsapp_onboarding = whatsapp_onboarding
        app.state.inbound_queue = queue
        app.state.processor = processor
        app.state.outbox_relay = relay
        if settings.run_background_workers:
            queue.start()
            relay.start()
            if pos_worker is not None:
                pos_worker.start()
        log.info(
            "app.started",
            environment=settings.environment,
            model=settings.bedrock_model_id,
            whatsapp_provider=settings.whatsapp_provider,
        )
        try:
            yield
        finally:
            await queue.stop()
            await relay.stop()
            if pos_worker is not None:
                await pos_worker.stop()
            pos_runtime.set_clover(None)
            for closable in (channel_sender, whatsapp_onboarding, clover_service):
                close = getattr(closable, "aclose", None)
                if close is not None:
                    await close()
            await dispose_engine()

    app = FastAPI(
        title="Restaurant Ordering Platform",
        version="0.1.0",
        description="AI-powered WhatsApp ordering for restaurants (pickup, pay at counter).",
        lifespan=lifespan,
    )

    @app.exception_handler(DomainError)
    async def domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.to_dict()})

    @app.exception_handler(PosError)
    async def pos_error_handler(_: Request, exc: PosError) -> JSONResponse:
        # Clover refused or could not be reached. Only the safe code and message go out.
        code = 409 if isinstance(exc, ReauthRequired) else 502
        return JSONResponse(status_code=code, content={"detail": {"error": exc.code, "message": exc.message}})

    app.include_router(health.router)
    app.include_router(webhooks.router)
    app.include_router(restaurants.router)
    app.include_router(access.router)
    app.include_router(menu.router)
    app.include_router(orders.router)
    app.include_router(printing.router)
    app.include_router(clover.router)
    app.include_router(clover.public)
    return app


app = create_app()
