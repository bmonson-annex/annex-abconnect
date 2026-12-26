"""ABConnectAPI — top-level orchestrator for the SDK."""

from __future__ import annotations

import logging
from threading import RLock
from typing import TYPE_CHECKING, Any, Optional

from ab.auth.base import Token, TokenStorage
from ab.auth.file import FileTokenStorage
from ab.auth.session import SessionTokenStorage
from ab.cache import CodeResolver
from ab.config import ABConnectSettings, load_settings
from ab.http import HttpClient
from ab.telemetry import ResponseHook

if TYPE_CHECKING:
    from ab.api.endpoints import (
        AccountEndpoint,
        AddressEndpoint,
        AdminEndpoint,
        AutoPriceEndpoint,
        CatalogEndpoint,
        CommoditiesEndpoint,
        CommodityMapsEndpoint,
        CompaniesEndpoint,
        ContactsEndpoint,
        DashboardEndpoint,
        DocumentsEndpoint,
        FormsEndpoint,
        JobsEndpoint,
        LogBufferEndpoint,
        LookupEndpoint,
        LotsEndpoint,
        NotesEndpoint,
        NotificationsEndpoint,
        PartnersEndpoint,
        PaymentsEndpoint,
        PlatformsEndpoint,
        ReportsEndpoint,
        RFQEndpoint,
        SellersEndpoint,
        ShipmentsEndpoint,
        SmsTemplatesEndpoint,
        TestEndpoint,
        UsersEndpoint,
        ValuesEndpoint,
        ViewsEndpoint,
        Web2LeadEndpoint,
        WebhooksEndpoint,
    )

logger = logging.getLogger(__name__)


class ABConnectAPI:
    """Main SDK entry point.

    Initialises configuration, authentication, and HTTP clients for all
    three API surfaces.  Endpoint groups are available as attributes::

        api = ABConnectAPI(env="staging")
        catalog = api.catalog.get(1)

    Args:
        env: ``"staging"`` or ``"production"``.
        env_file: Explicit path to an env file (overrides *env*).
        request: Django ``HttpRequest`` — if provided, tokens are stored
            in the Django session via :class:`SessionTokenStorage`.
    """

    # Endpoint groups — declared at class level so static type checkers and
    # IDEs (Pylance/VS Code) surface them on ``api.<TAB>``, matching what
    # ``ab <enter>`` lists in the CLI. The instances are assigned in
    # :meth:`_init_endpoints`; under ``from __future__ import annotations``
    # these are type-only declarations (no runtime attribute is created).
    # Keep in sync with _init_endpoints — enforced by
    # tests/unit/test_client_discoverability.py.
    account: AccountEndpoint
    admin: AdminEndpoint
    companies: CompaniesEndpoint
    contacts: ContactsEndpoint
    jobs: JobsEndpoint
    documents: DocumentsEndpoint
    address: AddressEndpoint
    lookup: LookupEndpoint
    log_buffer: LogBufferEndpoint
    notifications: NotificationsEndpoint
    users: UsersEndpoint
    sms_templates: SmsTemplatesEndpoint
    test: TestEndpoint
    values: ValuesEndpoint
    forms: FormsEndpoint
    shipments: ShipmentsEndpoint
    payments: PaymentsEndpoint
    rfq: RFQEndpoint
    reports: ReportsEndpoint
    dashboard: DashboardEndpoint
    views: ViewsEndpoint
    commodities: CommoditiesEndpoint
    commodity_maps: CommodityMapsEndpoint
    notes: NotesEndpoint
    partners: PartnersEndpoint
    catalog: CatalogEndpoint
    lots: LotsEndpoint
    sellers: SellersEndpoint
    platforms: PlatformsEndpoint
    autoprice: AutoPriceEndpoint
    web2lead: Web2LeadEndpoint
    webhooks: WebhooksEndpoint
    # Backwards-compatibility aliases (same instances as above)
    docs: DocumentsEndpoint
    cmaps: CommodityMapsEndpoint

    def __init__(
        self,
        *,
        env: Optional[str] = None,
        env_file: Optional[str] = None,
        request: Any = None,
        token_storage: Optional[TokenStorage] = None,
        allow_password_fallback: Optional[bool] = None,
        anonymous: bool = False,
        extra_headers: Optional[Any] = None,
        partner_id: Optional[int] = None,
        settings: Optional[ABConnectSettings] = None,
        on_response: ResponseHook | None = None,
    ) -> None:
        """See class docstring. Additional keyword args:

        Args:
            settings: Ready-made settings to use instead of loading them from
                environment variables and ``.env`` files; ``env`` and
                ``env_file`` are then ignored. Use
                ``ABConnectSettings.explicit(environment=..., username=..., ...)``
                to give each client its own login without touching the process
                environment, for example one client per partner.
            partner_id: Partner this client acts for on the Catalog API calls
                that need one; overrides ``ABCONNECT_PARTNER_ID``. Required for a
                corporate login, optional for a partner login. See
                :meth:`resolve_partner_id`.
            anonymous: Build a client with no credentials and no persisted
                token. Only routes marked ``auth_optional`` (e.g. the
                AccessKey-authenticated ``api.autoprice`` quote endpoints)
                are callable; everything else raises
                :class:`~ab.exceptions.AuthenticationError`.
            on_response: Optional observer receiving a frozen RequestTelemetry
                for each API request attempt across all three surfaces.
            extra_headers: A ``dict`` — or zero-arg callable returning a
                ``dict`` — of headers attached to every request on all three
                API surfaces (e.g. ``X-Correlation-ID`` / ``traceparent``).
                Per-call ``headers=`` still win on conflict.
        """
        if anonymous and token_storage is None:
            from ab.auth.memory import MemoryTokenStorage

            token_storage = MemoryTokenStorage()
            if allow_password_fallback is None:
                allow_password_fallback = False
        external_storage = token_storage is not None or request is not None
        if settings is not None:
            if env is not None or env_file is not None:
                raise ValueError("Pass either settings= or env=/env_file=, not both.")
            self._settings = settings
        else:
            self._settings = load_settings(
                env=env,
                env_file=env_file,
                require_credentials=not external_storage,
            )
        if partner_id is not None:
            self._settings = self._settings.model_copy(update={"partner_id": int(partner_id)})
        self._allow_password_fallback = (
            True if allow_password_fallback is None else allow_password_fallback
        )

        # Token storage: explicit > Django request > file
        if token_storage is not None:
            self._token_storage: TokenStorage = token_storage
        elif request is not None:
            self._token_storage = SessionTokenStorage(request)
        else:
            self._token_storage = FileTokenStorage(
                environment=self._settings.environment,
                username=self._settings.username,
                client_id=self._settings.client_id,
            )

        # All three surfaces share one token and must serialize its rotation.
        auth_lock = RLock()
        self._acportal = HttpClient(
            self._settings.acportal_base_url,
            self._settings,
            self._token_storage,
            auth_lock=auth_lock,
            allow_password_fallback=self._allow_password_fallback,
            extra_headers=extra_headers,
            on_response=on_response,
        )
        self._catalog = HttpClient(
            self._settings.catalog_base_url,
            self._settings,
            self._token_storage,
            auth_lock=auth_lock,
            allow_password_fallback=self._allow_password_fallback,
            extra_headers=extra_headers,
            on_response=on_response,
        )
        self._abc = HttpClient(
            self._settings.abc_base_url,
            self._settings,
            self._token_storage,
            auth_lock=auth_lock,
            allow_password_fallback=self._allow_password_fallback,
            extra_headers=extra_headers,
            on_response=on_response,
        )

        # Code resolver (uses cache service for code→UUID)
        self._resolver = CodeResolver(self._acportal, self._settings.client_secret)

        # Endpoint groups — populated in T048 after all endpoints exist
        self._init_endpoints()

    def _client_for(self, surface: str) -> HttpClient:
        """Return the HttpClient for the given API surface name."""
        return {"acportal": self._acportal, "catalog": self._catalog, "abc": self._abc}[surface]

    def login(self, username: str, password: str) -> Token:
        """Authenticate with explicit credentials and prime token storage.

        This is the supported per-request login path for Django or custom
        session storage. The token is persisted through the storage backend
        selected at construction time.
        """
        return self._acportal._password_grant_with(username=username, password=password)

    def refresh_token(self) -> Token:
        """Force a token refresh and return the new token.

        Uses the stored refresh token, falling back to a password grant when
        no refresh token is stored or the exchange is rejected.
        """
        return self._acportal.refresh()

    def groups(self) -> list[str]:
        """Return the endpoint group names available as ``api.<name>``.

        Mirrors what ``ab <enter>`` lists in the CLI. Back-compat aliases that
        point at the same endpoint object (e.g. ``docs`` → ``documents``) are
        omitted so the list reflects the canonical surface.

        >>> api = ABConnectAPI(env="staging")
        >>> "jobs" in api.groups()
        True
        """
        from ab.api.base import BaseEndpoint

        seen: set[int] = set()
        names: list[str] = []
        for name, value in vars(self).items():
            if name.startswith("_") or not isinstance(value, BaseEndpoint):
                continue
            if id(value) in seen:
                continue  # skip aliases pointing at an already-listed group
            seen.add(id(value))
            names.append(name)
        return sorted(names)

    @property
    def partner_id(self) -> Optional[int]:
        """The partner configured for this client, or ``None``.

        Plain configuration: the value of ``ABCONNECT_PARTNER_ID`` or
        ``ABConnectAPI(partner_id=...)``. Reading it never raises, never obtains
        a token and never makes a request. It does not know a partner login's
        token partner; :meth:`resolve_partner_id` does.
        """
        return self._settings.partner_id

    def resolve_partner_id(self) -> int:
        """The partner this client acts for on the Catalog API, from token or configuration.

        A partner login takes it from its token's ``partnerIds`` claim. A
        corporate login has no such claim and must be configured with one
        (:attr:`partner_id`). A configured partner that contradicts a partner
        login's token is an error. Obtains a token if the client has none yet.

        Only calls that take a partner use it: ``lots.item_data`` fills in an
        omitted ``partner_id``, and
        ``platforms.list(partner_id=api.resolve_partner_id())`` gives the platform
        to name on ``catalog.bulk_upsert``. The server scopes a partner login's
        catalog and lot reads by its token; a corporate login's reads are
        unscoped and this does not filter them.

        Raises:
            ConfigurationError: No partner can be determined, or the configured
                partner contradicts the token.
        """
        return self._catalog.resolve_partner_id()

    def __repr__(self) -> str:
        env = getattr(self._settings, "environment", None)
        return f"<ABConnectAPI env={env!r} groups={len(self.groups())}>"

    def _init_endpoints(self) -> None:
        """Instantiate all endpoint groups as attributes."""
        from ab.api.endpoints import (
            AccountEndpoint,
            AddressEndpoint,
            AdminEndpoint,
            AutoPriceEndpoint,
            CatalogEndpoint,
            CommoditiesEndpoint,
            CommodityMapsEndpoint,
            CompaniesEndpoint,
            ContactsEndpoint,
            DashboardEndpoint,
            DocumentsEndpoint,
            FormsEndpoint,
            JobsEndpoint,
            LogBufferEndpoint,
            LookupEndpoint,
            LotsEndpoint,
            NotesEndpoint,
            NotificationsEndpoint,
            PartnersEndpoint,
            PaymentsEndpoint,
            PlatformsEndpoint,
            ReportsEndpoint,
            RFQEndpoint,
            SellersEndpoint,
            ShipmentsEndpoint,
            SmsTemplatesEndpoint,
            TestEndpoint,
            UsersEndpoint,
            ValuesEndpoint,
            ViewsEndpoint,
            Web2LeadEndpoint,
            WebhooksEndpoint,
        )

        # ACPortal endpoints
        self.account: AccountEndpoint = AccountEndpoint(self._acportal)
        self.admin: AdminEndpoint = AdminEndpoint(self._acportal)
        self.companies: CompaniesEndpoint = CompaniesEndpoint(self._acportal, self._resolver)
        self.contacts: ContactsEndpoint = ContactsEndpoint(self._acportal, self._resolver)
        self.jobs: JobsEndpoint = JobsEndpoint(self._acportal, self._abc, self._resolver)
        self.documents: DocumentsEndpoint = DocumentsEndpoint(self._acportal)
        self.address: AddressEndpoint = AddressEndpoint(self._acportal)
        self.lookup: LookupEndpoint = LookupEndpoint(self._acportal)
        self.notifications: NotificationsEndpoint = NotificationsEndpoint(self._acportal)
        self.users: UsersEndpoint = UsersEndpoint(self._acportal)
        self.sms_templates: SmsTemplatesEndpoint = SmsTemplatesEndpoint(self._acportal)
        self.values: ValuesEndpoint = ValuesEndpoint(self._acportal)
        self.forms: FormsEndpoint = FormsEndpoint(self._acportal)
        self.shipments: ShipmentsEndpoint = ShipmentsEndpoint(self._acportal)
        self.payments: PaymentsEndpoint = PaymentsEndpoint(self._acportal)
        self.rfq: RFQEndpoint = RFQEndpoint(self._acportal)
        self.reports: ReportsEndpoint = ReportsEndpoint(self._acportal)
        self.dashboard: DashboardEndpoint = DashboardEndpoint(self._acportal)
        self.views: ViewsEndpoint = ViewsEndpoint(self._acportal)
        self.commodities: CommoditiesEndpoint = CommoditiesEndpoint(self._acportal)
        self.commodity_maps: CommodityMapsEndpoint = CommodityMapsEndpoint(self._acportal)
        self.notes: NotesEndpoint = NotesEndpoint(self._acportal)
        self.partners: PartnersEndpoint = PartnersEndpoint(self._acportal)
        self.webhooks: WebhooksEndpoint = WebhooksEndpoint(self._acportal)

        # Catalog endpoints
        self.catalog: CatalogEndpoint = CatalogEndpoint(self._catalog)
        self.lots: LotsEndpoint = LotsEndpoint(self._catalog)
        self.sellers: SellersEndpoint = SellersEndpoint(self._catalog)
        self.platforms: PlatformsEndpoint = PlatformsEndpoint(self._catalog)

        # ABC endpoints
        self.autoprice: AutoPriceEndpoint = AutoPriceEndpoint(self._abc)
        self.log_buffer: LogBufferEndpoint = LogBufferEndpoint(self._abc)
        self.test: TestEndpoint = TestEndpoint(self._abc)
        self.web2lead: Web2LeadEndpoint = Web2LeadEndpoint(self._abc)

        # ---- Backwards Compatibility Aliases --------------------------------

        self.docs: DocumentsEndpoint = self.documents
        self.cmaps: CommodityMapsEndpoint = self.commodity_maps
