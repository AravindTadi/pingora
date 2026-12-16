"""Connecting a restaurant's WhatsApp number.

Onboarding is provider-neutral on the outside and has nothing to do with sending or
receiving messages: it ends with a ``channel_account`` row, and from then on the messaging
adapter only reads that row.

Two ways to get there:

* :func:`connect_sender` records a sender that already exists: the Twilio Sandbox, a
  sender on the platform account, or a subaccount an operator set up by hand.
* :class:`WhatsAppOnboarding` creates what is missing at the provider.
  :class:`TwilioSubaccountOnboarding` is the Twilio implementation: one subaccount per
  tenant, its credentials in the secret store, and the sender registered inside it.

Its input, :class:`SenderRequest`, is what Meta Embedded Signup hands back (a WABA id and
a phone number). The browser part of Embedded Signup is not in this repository; when it
is added, its callback only has to build a ``SenderRequest``. An integration with the Meta
Cloud API directly would be another ``WhatsAppOnboarding`` implementation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.types import SenderAccount
from app.config import Settings
from app.db.session import set_tenant
from app.integrations.secrets import SecretStore, SecretStoreError, is_supported_ref
from app.integrations.twilio.credentials import (
    CredentialsUnavailable,
    TwilioCredentialResolver,
    TwilioCredentials,
    platform_credentials,
)
from app.integrations.twilio.provisioning import TwilioProvisioningClient, TwilioProvisioningError
from app.logging_config import get_logger
from app.models import ChannelAccount, ChannelAccountStatus, ChannelType, Restaurant, Tenant
from app.services.errors import Conflict, DomainError, ValidationFailed

log = get_logger(__name__)

_SINGLE_TENANT_CONSTRAINT = "channel_account_single_tenant"


class OnboardingFailed(DomainError):
    """The provider or the secret store did not complete a step. Safe to retry."""

    code = "ONBOARDING_FAILED"
    http_status = 502


class OnboardingNotConfigured(DomainError):
    code = "ONBOARDING_NOT_CONFIGURED"
    http_status = 409


@dataclass(frozen=True)
class SenderRequest:
    """A WhatsApp number to connect, as Meta Embedded Signup returns it."""

    phone_number: str  # digits with country code
    waba_id: str  # the restaurant's WhatsApp Business Account
    display_name: str  # the WhatsApp profile name customers see
    display_phone: str | None = None


class WhatsAppOnboarding(Protocol):
    async def onboard(self, session: AsyncSession, restaurant: Restaurant, request: SenderRequest) -> ChannelAccount:
        """Create whatever the provider needs for this number and connect it to ``restaurant``.

        Idempotent: calling it again for the same number continues where it stopped.
        """
        ...


def _conflict(exc: IntegrityError) -> Conflict:
    # The driver's own error (under SQLAlchemy's wrapper) names the constraint that failed.
    constraint = getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)
    if constraint == _SINGLE_TENANT_CONSTRAINT:
        return Conflict("This Twilio account or its credentials are already connected to another tenant")
    return Conflict("This number is already connected")


async def connect_sender(
    session: AsyncSession,
    restaurant: Restaurant,
    *,
    settings: Settings,
    credentials: TwilioCredentialResolver,
    external_id: str,
    display_phone: str | None = None,
    channel: str = ChannelType.WHATSAPP,
    provider_account_sid: str | None = None,
    credentials_secret_arn: str | None = None,
) -> ChannelAccount:
    """Connect a sender that already exists at the provider.

    With ``provider_account_sid`` the sender is on a Twilio subaccount, and the stored
    credentials are read once here to prove they exist and are for that subaccount.
    """
    if provider_account_sid is not None:
        if provider_account_sid == settings.twilio_account_sid:
            raise ValidationFailed("Leave provider_account_sid empty for a sender on the platform Twilio account")
        if not credentials_secret_arn or not is_supported_ref(credentials_secret_arn, settings):
            raise ValidationFailed("credentials_secret_arn must be an AWS Secrets Manager ARN")
        try:
            await credentials.for_account(
                SenderAccount(external_id, provider_account_sid, credentials_secret_arn), refresh=True
            )
        except CredentialsUnavailable as exc:
            raise ValidationFailed(f"The stored credentials cannot be used: {exc}") from exc

    await set_tenant(session, restaurant.tenant_id)
    account = ChannelAccount(
        tenant_id=restaurant.tenant_id,
        restaurant_id=restaurant.id,
        channel=channel,
        external_id=external_id,
        display_phone=display_phone,
        provider_account_sid=provider_account_sid,
        credentials_secret_arn=credentials_secret_arn if provider_account_sid else None,
        provider_metadata={},
        status=ChannelAccountStatus.ACTIVE,
    )
    session.add(account)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise _conflict(exc) from exc
    return account


class TwilioSubaccountOnboarding:
    """One Twilio subaccount per tenant, one WhatsApp sender per number.

    Steps, each safe to repeat:

    1. reuse the tenant's subaccount, or create one and put its credentials in the secret store;
    2. save the channel account as ``pending`` and commit, so a failure in step 3 cannot
       lose track of a subaccount that already exists at Twilio;
    3. register the sender in the subaccount, with its webhooks pointed at this application;
    4. mark the channel account ``active``.
    """

    def __init__(
        self,
        settings: Settings,
        provisioning: TwilioProvisioningClient,
        secrets: SecretStore,
        credentials: TwilioCredentialResolver,
    ) -> None:
        self._settings = settings
        self._provisioning = provisioning
        self._secrets = secrets
        self._credentials = credentials

    async def aclose(self) -> None:
        await self._provisioning.aclose()

    async def onboard(self, session: AsyncSession, restaurant: Restaurant, request: SenderRequest) -> ChannelAccount:
        settings = self._settings
        if platform_credentials(settings) is None:
            raise OnboardingNotConfigured("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be set to create subaccounts")
        if not settings.twilio_webhook_url or not settings.twilio_status_callback_url:
            raise OnboardingNotConfigured(
                "TWILIO_WEBHOOK_URL and TWILIO_STATUS_CALLBACK_URL must be set: they are registered with the sender"
            )
        await set_tenant(session, restaurant.tenant_id)

        account = await session.scalar(
            select(ChannelAccount).where(
                ChannelAccount.channel == ChannelType.WHATSAPP, ChannelAccount.external_id == request.phone_number
            )
        )
        if account is not None:
            if account.restaurant_id != restaurant.id:
                raise Conflict("This number is already connected")
            if account.status != ChannelAccountStatus.PENDING or not account.provider_account_sid:
                return account  # already connected: nothing to do
            credentials = await self._stored_credentials(account.sender_account())
        else:
            sid, ref, credentials = await self._subaccount_for(session, restaurant)
            account = ChannelAccount(
                tenant_id=restaurant.tenant_id,
                restaurant_id=restaurant.id,
                channel=ChannelType.WHATSAPP,
                external_id=request.phone_number,
                display_phone=request.display_phone,
                provider_account_sid=sid,
                credentials_secret_arn=ref,
                provider_metadata={"waba_id": request.waba_id},
                status=ChannelAccountStatus.PENDING,
            )
            session.add(account)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise _conflict(exc) from exc

        try:
            sender = await self._provisioning.register_whatsapp_sender(
                credentials,
                phone_number=request.phone_number,
                waba_id=request.waba_id,
                display_name=request.display_name,
                callback_url=settings.twilio_webhook_url,
                status_callback_url=settings.twilio_status_callback_url,
            )
        except TwilioProvisioningError as exc:
            log.warning("onboarding.sender_registration_failed", channel_account_id=str(account.id), code=exc.code)
            raise OnboardingFailed(
                f"Twilio did not register the sender: {exc}. The number stays pending; run onboarding again.",
                channel_account_id=str(account.id),
            ) from exc

        account.provider_metadata = {
            **account.provider_metadata,
            "waba_id": request.waba_id,
            "sender_sid": sender.sid,
            "sender_status": sender.status,
        }
        account.status = ChannelAccountStatus.ACTIVE
        await session.commit()
        log.info("onboarding.sender_connected", channel_account_id=str(account.id), sender_status=sender.status)
        return account

    async def _stored_credentials(self, sender: SenderAccount) -> TwilioCredentials:
        try:
            return await self._credentials.for_account(sender)
        except CredentialsUnavailable as exc:
            raise OnboardingFailed(f"The subaccount's stored credentials cannot be read: {exc}") from exc

    async def _subaccount_for(
        self, session: AsyncSession, restaurant: Restaurant
    ) -> tuple[str, str, TwilioCredentials]:
        """The tenant's subaccount SID, its credentials reference and the credentials."""
        existing = await session.scalar(
            select(ChannelAccount)
            .where(
                ChannelAccount.tenant_id == restaurant.tenant_id,
                ChannelAccount.provider_account_sid.is_not(None),
            )
            .order_by(ChannelAccount.created_at)
            .limit(1)
        )
        if existing is not None and existing.provider_account_sid and existing.credentials_secret_arn:
            # Twilio maps one subaccount to one WhatsApp Business Account, so every further
            # number of the same business goes into the subaccount it already has.
            credentials = await self._stored_credentials(existing.sender_account())
            return existing.provider_account_sid, existing.credentials_secret_arn, credentials

        tenant = await session.get(Tenant, restaurant.tenant_id)
        assert tenant is not None
        try:
            subaccount = await self._provisioning.create_subaccount(f"{tenant.name} [{tenant.id}]")
        except TwilioProvisioningError as exc:
            raise OnboardingFailed(f"Twilio did not create a subaccount: {exc}") from exc
        name = f"{self._settings.secrets_name_prefix}/tenants/{tenant.id}/twilio"
        try:
            ref = await self._secrets.put(name, {"account_sid": subaccount.sid, "auth_token": subaccount.auth_token})
        except SecretStoreError as exc:
            # The subaccount exists at Twilio but nothing here points at it yet. Its SID is
            # logged so an operator can store the credentials and connect it by hand.
            log.error("onboarding.orphan_subaccount", provider_account_sid=subaccount.sid, tenant_id=str(tenant.id))
            raise OnboardingFailed(
                f"The subaccount was created but its credentials could not be stored: {exc}",
                provider_account_sid=subaccount.sid,
            ) from exc
        log.info("onboarding.subaccount_created", provider_account_sid=subaccount.sid, tenant_id=str(tenant.id))
        return subaccount.sid, ref, subaccount.credentials
