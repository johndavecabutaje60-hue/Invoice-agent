"""Gmail client: sign-in (OAuth 2.0 with PKCE) and read-only access. Nothing else.

Safety by design (user decisions, 2026-12-19):
* Read-only. The only permission asked for is gmail.readonly, and this client only makes GET
  requests to Gmail. It cannot send, delete, archive or label anything.
* One label. Callers look up a single label by name and list only the emails under it.
* Tokens are never logged or printed. The refresh token lives in .env (GMAIL_REFRESH_TOKEN);
  if Google ever returns a new one it is saved straight away through `save_refresh_token`.

Endpoints are from Google's discovery documents
(accounts.google.com/.well-known/openid-configuration and the Gmail v1 $discovery document).
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

import httpx

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DEFAULT_LABEL = "Invoices"
PAGE_SIZE = 100


class GmailError(Exception):
    """Gmail refused a request, or the connection isn't set up."""


@dataclass(frozen=True)
class GmailConfig:
    client_id: str
    client_secret: str
    label: str
    refresh_token: str | None

    @classmethod
    def from_env(cls) -> GmailConfig:
        def get(name: str) -> str | None:
            value = os.environ.get(name, "").strip()
            return value or None

        client_id, client_secret = get("GMAIL_CLIENT_ID"), get("GMAIL_CLIENT_SECRET")
        if not client_id or not client_secret:
            raise GmailError(
                "GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET must be set in .env (from the "
                "'Desktop app' OAuth client in your Google Cloud project)."
            )
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            label=get("GMAIL_LABEL") or DEFAULT_LABEL,
            refresh_token=get("GMAIL_REFRESH_TOKEN"),
        )


def new_state() -> str:
    return secrets.token_urlsafe(24)


def pkce_pair() -> tuple[str, str]:
    """Return (verifier, S256 challenge) for one sign-in."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorize_url(cfg: GmailConfig, redirect_uri: str, state: str, challenge: str) -> str:
    params = {
        "client_id": cfg.client_id,
        "response_type": "code",
        "scope": READONLY_SCOPE,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",  # gives a refresh token
        "prompt": "consent",  # ...every time, even if this app was allowed before
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def _token_request(cfg: GmailConfig, http: httpx.Client, data: dict[str, str]) -> dict[str, Any]:
    resp = http.post(
        TOKEN_URL,
        data={**data, "client_id": cfg.client_id, "client_secret": cfg.client_secret},
        headers={"Accept": "application/json"},
    )
    if resp.status_code != 200:
        error = _error_code(resp)
        if error == "invalid_grant":
            raise GmailError(
                "Google no longer accepts the saved Gmail sign-in (it may have expired or been "
                "removed). Sign in again: python -m invoice_agent gmail-connect"
            )
        # The body names the OAuth error and holds no token.
        raise GmailError(f"Gmail sign-in failed ({resp.status_code}): {resp.text[:300]}")
    return resp.json()


def _error_code(resp: httpx.Response) -> str | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    error = body.get("error")
    return error if isinstance(error, str) else None


def exchange_code(
    cfg: GmailConfig,
    code: str,
    redirect_uri: str,
    verifier: str,
    http: httpx.Client | None = None,
) -> dict[str, Any]:
    """Swap the one-time code from the browser sign-in for tokens."""
    own = http is None
    h = http or httpx.Client(timeout=30)
    try:
        return _token_request(
            cfg,
            h,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
    finally:
        if own:
            h.close()


def decode_base64url(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


class GmailClient:
    def __init__(
        self,
        cfg: GmailConfig,
        save_refresh_token: Callable[[str], None],
        http: httpx.Client | None = None,
    ) -> None:
        if not cfg.refresh_token:
            raise GmailError(
                "Not connected to Gmail yet. Run: python -m invoice_agent gmail-connect"
            )
        self.cfg = cfg
        self._refresh_token = cfg.refresh_token
        self._save_refresh_token = save_refresh_token
        self._http = http or httpx.Client(timeout=60)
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
            self._save_refresh_token(new_refresh)
        return self._access_token

    # -- the only kind of request: read -----------------------------------------------

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = self._http.get(
            f"{GMAIL_API}/{path}",
            params=params,
            headers={"Authorization": f"Bearer {self._token()}", "Accept": "application/json"},
        )
        if resp.status_code >= 400:
            try:
                message = resp.json().get("error", {}).get("message", "")
            except (ValueError, AttributeError):
                message = resp.text[:300]
            raise GmailError(f"Gmail refused the request ({resp.status_code}): {message}")
        return resp.json()

    def profile(self) -> dict[str, Any]:
        return self._get("profile")

    def label_id(self, name: str) -> str:
        """Find the one label with this name (exact first, then ignoring case)."""
        labels = self._get("labels").get("labels", [])
        exact = [lb for lb in labels if lb.get("name") == name]
        if not exact:
            exact = [lb for lb in labels if lb.get("name", "").casefold() == name.casefold()]
        if len(exact) != 1:
            raise GmailError(
                f"No Gmail label named {name!r}. Create it in Gmail (or set GMAIL_LABEL in .env "
                "to the label you use) and put invoice emails under it."
                if not exact
                else f"More than one Gmail label matches {name!r}; set GMAIL_LABEL exactly."
            )
        return exact[0]["id"]

    def message_ids(self, label_id: str) -> Iterator[str]:
        """Every email under the label, newest first, page by page."""
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"labelIds": label_id, "maxResults": PAGE_SIZE}
            if page_token:
                params["pageToken"] = page_token
            body = self._get("messages", params)
            for m in body.get("messages", []):
                yield m["id"]
            page_token = body.get("nextPageToken")
            if not page_token:
                return

    def message(self, message_id: str) -> dict[str, Any]:
        return self._get(f"messages/{quote(message_id, safe='')}", {"format": "full"})

    def attachment(self, message_id: str, attachment_id: str) -> bytes:
        path = f"messages/{quote(message_id, safe='')}/attachments/{quote(attachment_id, safe='')}"
        return decode_base64url(self._get(path).get("data", ""))
