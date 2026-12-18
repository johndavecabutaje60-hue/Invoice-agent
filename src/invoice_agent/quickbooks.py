"""QuickBooks Online client: sign-in (OAuth 2.0), reading, and creating bills. Nothing else.

Safety by design:
* Sandbox only. There is no production address in this file; anything but
  ACCOUNTING_ENV=sandbox is refused.
* The only calls this client can make are: the token endpoint, read-only queries, and
  creating a Bill. It has no way to pay, edit, void or delete anything.
* Tokens are never logged or printed. The refresh token changes when used, so every new one
  is saved straight away through `save_refresh_token`.

Endpoints are from Intuit's OpenID discovery documents
(developer.api.intuit.com/.well-known/openid_sandbox_configuration/).
"""

from __future__ import annotations

import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
SANDBOX_API = "https://sandbox-quickbooks.api.intuit.com/v3"
ACCOUNTING_SCOPE = "com.intuit.quickbooks.accounting"
MINOR_VERSION = "75"  # Intuit stopped supporting minor versions below 75
DEFAULT_REDIRECT_URI = "http://localhost:8766/callback"
PAGE_SIZE = 1000  # QuickBooks' maximum results per query


class QuickBooksError(Exception):
    """QuickBooks refused a request, or the connection isn't set up."""


@dataclass(frozen=True)
class QBOConfig:
    client_id: str
    client_secret: str
    redirect_uri: str
    realm_id: str | None
    refresh_token: str | None
    expense_account: str | None
    accounting_env: str

    @classmethod
    def from_env(cls) -> QBOConfig:
        def get(name: str) -> str | None:
            value = os.environ.get(name, "").strip()
            return value or None

        client_id, client_secret = get("QBO_CLIENT_ID"), get("QBO_CLIENT_SECRET")
        if not client_id or not client_secret:
            raise QuickBooksError(
                "QBO_CLIENT_ID and QBO_CLIENT_SECRET must be set in .env "
                "(from your app's Keys & credentials page at developer.intuit.com)."
            )
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=get("QBO_REDIRECT_URI") or DEFAULT_REDIRECT_URI,
            realm_id=get("QBO_REALM_ID"),
            refresh_token=get("QBO_REFRESH_TOKEN"),
            expense_account=get("QBO_EXPENSE_ACCOUNT"),
            accounting_env=get("ACCOUNTING_ENV") or "sandbox",
        )


def require_sandbox(accounting_env: str) -> None:
    if accounting_env != "sandbox":
        raise QuickBooksError(
            f"ACCOUNTING_ENV is {accounting_env!r}. This agent only works with the QuickBooks "
            "sandbox; connecting a live company needs the user's explicit decision and code "
            "that doesn't exist yet."
        )


def authorize_url(cfg: QBOConfig, state: str) -> str:
    params = {
        "client_id": cfg.client_id,
        "response_type": "code",
        "scope": ACCOUNTING_SCOPE,
        "redirect_uri": cfg.redirect_uri,
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def new_state() -> str:
    return secrets.token_urlsafe(24)


def _token_request(cfg: QBOConfig, http: httpx.Client, data: dict[str, str]) -> dict[str, Any]:
    resp = http.post(
        TOKEN_URL,
        data=data,
        auth=(cfg.client_id, cfg.client_secret),
        headers={"Accept": "application/json"},
    )
    if resp.status_code != 200:
        # The body names the OAuth error (e.g. invalid_grant) and holds no token.
        raise QuickBooksError(f"QuickBooks sign-in failed ({resp.status_code}): {resp.text[:300]}")
    return resp.json()


def exchange_code(cfg: QBOConfig, code: str, http: httpx.Client | None = None) -> dict[str, Any]:
    """Swap the one-time code from the browser sign-in for tokens."""
    require_sandbox(cfg.accounting_env)
    with _client(http) as h:
        return _token_request(
            cfg,
            h,
            {"grant_type": "authorization_code", "code": code, "redirect_uri": cfg.redirect_uri},
        )


class _client:
    """Use the given httpx client, or make (and later close) a fresh one."""

    def __init__(self, http: httpx.Client | None) -> None:
        self.given = http
        self.own: httpx.Client | None = None

    def __enter__(self) -> httpx.Client:
        if self.given is not None:
            return self.given
        self.own = httpx.Client(timeout=30)
        return self.own

    def __exit__(self, *exc: object) -> None:
        if self.own is not None:
            self.own.close()


class QuickBooksClient:
    def __init__(
        self,
        cfg: QBOConfig,
        save_refresh_token: Callable[[str], None],
        http: httpx.Client | None = None,
    ) -> None:
        require_sandbox(cfg.accounting_env)
        if not cfg.realm_id or not cfg.refresh_token:
            raise QuickBooksError(
                "Not connected to QuickBooks yet. Run: python -m invoice_agent qbo-connect"
            )
        self.cfg = cfg
        self.realm_id = cfg.realm_id
        self._refresh_token = cfg.refresh_token
        self._save_refresh_token = save_refresh_token
        self._http = http or httpx.Client(timeout=30)
        self._access_token: str | None = None
        self._expires_at = 0.0

    def close(self) -> None:
        self._http.close()

    # -- auth ----------------------------------------------------------------------

    def _token(self) -> str:
        if self._access_token and time.monotonic() < self._expires_at:
            return self._access_token
        data = _token_request(
            self.cfg,
            self._http,
            {"grant_type": "refresh_token", "refresh_token": self._refresh_token},
        )
        self._access_token = data["access_token"]
        self._expires_at = time.monotonic() + int(data.get("expires_in", 3600)) - 60
        new_refresh = data.get("refresh_token")
        if new_refresh and new_refresh != self._refresh_token:
            self._refresh_token = new_refresh
            self._save_refresh_token(new_refresh)  # the old one may stop working
        return self._access_token

    def _url(self, entity: str) -> str:
        return f"{SANDBOX_API}/company/{self.realm_id}/{entity}"

    def _headers(self, content_type: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token()}",
            "Accept": "application/json",
            "Content-Type": content_type,
        }

    @staticmethod
    def _check(resp: httpx.Response) -> dict[str, Any]:
        if resp.status_code >= 400:
            raise QuickBooksError(_fault_message(resp))
        body = resp.json(parse_float=Decimal)  # amounts stay exact
        if "Fault" in body:
            raise QuickBooksError(_fault_message(resp))
        return body

    # -- the only operations: read, and create a bill -------------------------------

    def query(self, sql: str) -> list[dict[str, Any]]:
        """Run a read-only query and return every row, following pages."""
        entity = sql.split()[3]  # "select * from <Entity> ..."
        rows: list[dict[str, Any]] = []
        start = 1
        while True:
            resp = self._http.post(
                self._url("query"),
                params={"minorversion": MINOR_VERSION},
                content=f"{sql} STARTPOSITION {start} MAXRESULTS {PAGE_SIZE}",
                headers=self._headers("application/text"),
            )
            page = self._check(resp).get("QueryResponse", {}).get(entity, [])
            rows.extend(page)
            if len(page) < PAGE_SIZE:
                return rows
            start += PAGE_SIZE

    def create_bill(self, body: bytes, request_id: str) -> dict[str, Any]:
        """Create one unpaid Bill. `request_id` makes a resent request return the same bill."""
        resp = self._http.post(
            self._url("bill"),
            params={"minorversion": MINOR_VERSION, "requestid": request_id},
            content=body,
            headers=self._headers("application/json"),
        )
        return self._check(resp)["Bill"]


def _fault_message(resp: httpx.Response) -> str:
    try:
        errors = resp.json()["Fault"]["Error"]
        detail = "; ".join(f"{e.get('Message', '')}: {e.get('Detail', '')}" for e in errors)
    except (ValueError, KeyError, TypeError):
        detail = resp.text[:300]
    return f"QuickBooks error {resp.status_code}: {detail}"
