"""Gmail commands.

python -m invoice_agent gmail-connect    # one-time browser sign-in (read-only access)
python -m invoice_agent gmail-fetch      # save new invoice attachments into data/inbox
"""

from __future__ import annotations

import argparse
import hmac
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from invoice_agent.collect import DEFAULT_FETCH_LIMIT, SeenEmails, fetch_from_gmail
from invoice_agent.envfile import set_env_value
from invoice_agent.gmail import (
    READONLY_SCOPE,
    GmailClient,
    GmailConfig,
    GmailError,
    authorize_url,
    exchange_code,
    new_state,
    pkce_pair,
)

ENV_PATH = Path(".env")
SEEN_PATH = Path("data/gmail_seen.json")
CALLBACK_TIMEOUT_SECONDS = 300


class LoopbackSignIn:
    """A one-off listener on this PC for Google's redirect after the user clicks Allow.

    Google lets 'Desktop app' clients use any port on 127.0.0.1, so a free one is picked.
    """

    def __init__(self, state: str, timeout: float = CALLBACK_TIMEOUT_SECONDS) -> None:
        self.state = state
        self.timeout = timeout
        self.found: dict[str, str] = {}
        found, expected_state = self.found, state

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urlparse(self.path)
                if url.path != "/":
                    self.send_error(404)  # e.g. the browser asking for a favicon
                    return
                params = {k: v[0] for k, v in parse_qs(url.query).items()}
                if not hmac.compare_digest(params.get("state", ""), expected_state):
                    found["error"] = "The sign-in reply didn't match this request (state mismatch)."
                elif "error" in params:
                    found["error"] = f"Gmail sign-in was cancelled or failed: {params['error']}"
                else:
                    found["code"] = params.get("code", "")
                ok = bool(found.get("code"))
                body = (
                    "<h2>Connected to Gmail (read-only).</h2><p>You can close this tab.</p>"
                    if ok
                    else "<h2>Sign-in didn't work.</h2><p>Go back to the terminal for details.</p>"
                )
                self.send_response(200 if ok else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args: object) -> None:  # keep the code out of the console
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self.server.server_address[1]}/"

    def wait(self) -> str:
        deadline = time.monotonic() + self.timeout
        try:
            while not self.found:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GmailError("No reply from the Gmail sign-in within 5 minutes.")
                self.server.timeout = remaining
                self.server.handle_request()
        finally:
            self.server.server_close()
        if "error" in self.found:
            raise GmailError(self.found["error"])
        if not self.found.get("code"):
            raise GmailError("The sign-in reply had no code.")
        return self.found["code"]


def check_granted(tokens: dict) -> str:
    """The refresh token, after checking Google gave read access and nothing more."""
    granted = set(tokens.get("scope", "").split())
    if READONLY_SCOPE not in granted:
        raise GmailError(
            "Permission to read your email wasn't granted. Run gmail-connect again and tick "
            "the box that lets the app view your email."
        )
    extra = {s for s in granted if "mail.google.com" in s or "gmail." in s} - {READONLY_SCOPE}
    if extra:
        raise GmailError(f"Google granted more Gmail access than asked for ({sorted(extra)}).")
    if not tokens.get("refresh_token"):
        raise GmailError(
            "Google didn't return a long-lived sign-in. Remove the app's access at "
            "myaccount.google.com/permissions, then run gmail-connect again."
        )
    return tokens["refresh_token"]


def _saver():
    return lambda token: set_env_value(ENV_PATH, "GMAIL_REFRESH_TOKEN", token)


def cmd_gmail_connect(args: argparse.Namespace) -> int:
    try:
        cfg = GmailConfig.from_env()
        state = new_state()
        verifier, challenge = pkce_pair()
        listener = LoopbackSignIn(state)
        url = authorize_url(cfg, listener.redirect_uri, state, challenge)
        print("Opening the Google sign-in page. Choose your Gmail account and click Allow.")
        print("The agent asks only to READ email; it can't send, delete or change anything.")
        print(f"If no browser opens, visit:\n  {url}")
        webbrowser.open(url)
        code = listener.wait()
        tokens = exchange_code(cfg, code, listener.redirect_uri, verifier)
        set_env_value(ENV_PATH, "GMAIL_REFRESH_TOKEN", check_granted(tokens))
        gmail = GmailClient(GmailConfig.from_env(), _saver())
        try:
            address = gmail.profile().get("emailAddress", "?")
            try:
                gmail.label_id(cfg.label)
                label_note = f"Label {cfg.label!r} found."
            except GmailError as e:
                label_note = str(e)
        finally:
            gmail.close()
    except GmailError as e:
        print(f"Not connected: {e}")
        return 1
    print(f"Connected to Gmail account {address} (read-only). Saved to .env.")
    print(label_note)
    return 0


def cmd_gmail_fetch(args: argparse.Namespace) -> int:
    try:
        cfg = GmailConfig.from_env()
        gmail = GmailClient(cfg, _saver())
        try:
            report = fetch_from_gmail(
                gmail, cfg.label, args.inbox, SeenEmails(SEEN_PATH), args.limit
            )
        finally:
            gmail.close()
    except GmailError as e:
        print(f"Couldn't fetch from Gmail: {e}")
        return 1

    print(f"Checked Gmail label {cfg.label!r}: {report.new_emails} new email(s).")
    for name in report.saved:
        print(f"  Saved: {name}")
    for name in report.duplicates:
        print(f"  Already in the inbox, not saved again: {name}")
    for name, reason in report.skipped:
        print(f"  Skipped {name}: {reason}")
    if report.no_files:
        print(f"  {report.no_files} email(s) had no PDF or image attached.")
    for message_id, reason in report.failed:
        print(f"  Couldn't read email {message_id}, will try again next time: {reason}")
    if report.more_waiting:
        print(f"More than {args.limit} new emails: run gmail-fetch again for the rest.")
    if report.saved:
        print(f"\nNext: python -m invoice_agent run --input {args.inbox.as_posix()} --dry-run")
    return 1 if report.failed else 0


def add_commands(sub: argparse._SubParsersAction) -> None:
    connect = sub.add_parser("gmail-connect", help="Sign in to Gmail (read-only access)")
    connect.set_defaults(func=cmd_gmail_connect)

    fetch = sub.add_parser(
        "gmail-fetch", help="Save PDF/image attachments from new emails under your Gmail label"
    )
    fetch.add_argument("--inbox", type=Path, default=Path("data/inbox"), help="Where to save")
    fetch.add_argument(
        "--limit", type=int, default=DEFAULT_FETCH_LIMIT, help="Most new emails per fetch"
    )
    fetch.set_defaults(func=cmd_gmail_fetch)
