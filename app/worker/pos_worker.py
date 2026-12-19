"""Background worker for POS connections: sends queued orders and print requests,
reconciles what is uncertain, refreshes the mirrored menu and checks authorization.

It polls the database, so nothing here depends on the process that queued the work still
being alive, and the WhatsApp webhook never waits on Clover. One connection that fails
does not stop the others.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.session import set_tenant
from app.integrations.pos.clover.service import CloverService
from app.integrations.pos.types import PosAuthError, PosError, ReauthRequired
from app.logging_config import get_logger
from app.models import PosConnection, PosConnectionStatus, PosProviderName, Restaurant
from app.services import pos_menu
from app.services.errors import DomainError
from app.services.pos_orders import PosOrderProcessor

log = get_logger(__name__)

_WORKING = (PosConnectionStatus.ACTIVE, PosConnectionStatus.PENDING_SETUP)


class PosWorker:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], service: CloverService, settings: Settings
    ) -> None:
        self._sessionmaker = sessionmaker
        self._service = service
        self._settings = settings
        self.processor = PosOrderProcessor(sessionmaker, service, settings)
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="pos-worker")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("pos_worker.pass_failed")
            await asyncio.sleep(self._settings.clover_worker_poll_seconds)

    async def run_once(self) -> int:
        """One pass over every connection of this environment. Returns the work items handled."""
        async with self._sessionmaker() as session:
            connections = list(
                await session.scalars(
                    select(PosConnection).where(
                        PosConnection.provider == PosProviderName.CLOVER,
                        PosConnection.environment == self._service.config.env,
                        PosConnection.status.in_(_WORKING),
                    )
                )
            )
        done = 0
        for connection in connections:
            try:
                done += await self.processor.run_connection(connection)
                done += await self._maintain(connection)
            except Exception:
                log.exception("pos_worker.connection_failed", connection_id=str(connection.id))
        return done

    async def _maintain(self, connection: PosConnection) -> int:
        done = 0
        if connection.verify_requested_at is not None:
            await self._verify(connection)
            done += 1
        interval = timedelta(minutes=self._settings.clover_menu_sync_interval_minutes)
        last = connection.last_menu_sync_at
        mirror = bool((connection.settings or {}).get("menu_mirror"))
        # Webhooks ask for a refresh; the timer is the backup for a webhook that never came.
        due = connection.menu_sync_requested_at is not None or (
            mirror and connection.menu_sync_status != "failed" and (last is None or datetime.now(UTC) - last > interval)
        )
        if due:
            await self._sync_menu(connection)
            done += 1
        return done

    async def _sync_menu(self, connection: PosConnection) -> None:
        async with self._sessionmaker() as session:
            await set_tenant(session, connection.tenant_id)
            current = await session.get(PosConnection, connection.id)
            restaurant = await session.get(Restaurant, connection.restaurant_id)
            if current is None or restaurant is None or current.status not in _WORKING:
                return
            try:
                await pos_menu.run_sync(session, restaurant, current, self._service)
                await session.commit()
            except (PosError, DomainError) as exc:
                # run_sync recorded a provider failure itself; the old menu is untouched.
                await session.rollback()
                log.warning("pos_worker.menu_sync_failed", connection_id=str(connection.id), code=exc.code)

    async def _verify(self, connection: PosConnection) -> None:
        """Clover said the app or the merchant changed: check the authorization still works."""
        failure: str | None = None
        try:
            await self._service.get_merchant(connection)
        except ReauthRequired:
            failure = None  # the token manager already marked the connection
        except PosAuthError as exc:
            failure = exc.code  # uninstalled, or a permission was removed
        except PosError as exc:
            log.warning("pos_worker.verify_failed", connection_id=str(connection.id), code=exc.code)
            return  # could not tell: leave the request in place and try again next pass
        async with self._sessionmaker() as session:
            current = await session.get(PosConnection, connection.id, with_for_update={"key_share": True})
            if current is None:
                return
            current.verify_requested_at = None
            if failure and current.status in _WORKING:
                current.status = PosConnectionStatus.REAUTH_REQUIRED
                current.last_error_code = failure
                self._service.tokens.forget(current.id)
                log.error("clover.reauth_required", connection_id=str(current.id), code=failure)
            await session.commit()
