"""QuickBooks commands.

python -m invoice_agent qbo-connect      # one-time browser sign-in to the sandbox
python -m invoice_agent post             # post approved invoices as unpaid bills
"""

from __future__ import annotations

import argparse
import dataclasses
import hmac
import json
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from invoice_agent.db import Database
from invoice_agent.envfile import set_env_value
from invoice_agent.post import post_approved, to_post
from invoice_agent.quickbooks import (
    QBOConfig,
    QuickBooksClient,
    QuickBooksError,
    authorize_url,
    exchange_code,
    new_state,
    require_sandbox,
)

ENV_PATH = Path(".env")
CALLBACK_TIMEOUT_SECONDS = 300


def _wait_for_callback(redirect_uri: str, state: str) -> tuple[str, str]:
    """Listen on this PC for Intuit's redirect and return (code, realm_id)."""
    target = urlparse(redirect_uri)
    if target.hostname not in ("localhost", "127.0.0.1") or not target.port:
        raise QuickBooksError(
            f"QBO_REDIRECT_URI must be http://localhost:<port>/... to sign in from this PC, "
            f"not {redirect_uri}"
        )
    found: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlparse(self.path)
            params = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path != target.path:
                self.send_error(404)
                return
            if not hmac.compare_digest(params.get("state", ""), state):
                found["error"] = "The sign-in reply didn't match this request (state mismatch)."
            elif "error" in params:
                found["error"] = f"QuickBooks sign-in was cancelled or failed: {params['error']}"
            else:
                found["code"] = params.get("code", "")
                found["realm_id"] = params.get("realmId", "")
            ok = "code" in found
            body = (
                "<h2>Connected to QuickBooks sandbox.</h2><p>You can close this tab.</p>"
                if ok
                else "<h2>Sign-in didn't work.</h2><p>Go back to the terminal for details.</p>"
            )
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args: object) -> None:  # keep the code out of the console
            pass

    server = HTTPServer(("127.0.0.1", target.port), Handler)
    deadline = time.monotonic() + CALLBACK_TIMEOUT_SECONDS
    try:
        while not found:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise QuickBooksError("No reply from the QuickBooks sign-in within 5 minutes.")
            server.timeout = remaining
            server.handle_request()  # one request (e.g. a favicon) or the timeout
    finally:
        server.server_close()
    if "error" in found:
        raise QuickBooksError(found["error"])
    if not found.get("code") or not found.get("realm_id"):
        raise QuickBooksError("The sign-in reply had no code or company id.")
    return found["code"], found["realm_id"]


# Intuit's own OAuth Playground page; usually pre-listed on new apps' redirect URIs.
PLAYGROUND_REDIRECT_URI = "https://developer.intuit.com/v2/OAuth2Playground/RedirectUrl"


def code_from_pasted_url(pasted: str, state: str) -> tuple[str, str]:
    """Read the code and company id from the address the browser landed on after Connect."""
    params = {k: v[0] for k, v in parse_qs(urlparse(pasted.strip()).query).items()}
    if "error" in params:
        raise QuickBooksError(f"QuickBooks sign-in was cancelled or failed: {params['error']}")
    if not hmac.compare_digest(params.get("state", ""), state):
        raise QuickBooksError(
            "That address doesn't belong to this sign-in (state mismatch). Run qbo-connect again "
            "and paste the address from that attempt."
        )
    if not params.get("code") or not params.get("realmId"):
        raise QuickBooksError("That address has no code or realmId. Copy the whole address bar.")
    return params["code"], params["realmId"]


STATE_FILE = Path("data/qbo_signin_state.json")
STATE_MAX_AGE_SECONDS = 600


def _start_two_step(cfg: QBOConfig) -> int:
    """Step 1 of 2: open the sign-in page and remember which sign-in this is."""
    state = new_state()
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps({"state": state, "at": time.time()}), "utf-8")
    url = authorize_url(cfg, state)
    webbrowser.open(url)
    print("Sign-in page opened. Pick your SANDBOX company and click Connect, then copy the")
    print("whole address from the browser's address bar for step 2 (within 10 minutes).")
    print(f"If no browser opened, visit:\n  {url}")
    return 0


def _finish_two_step(address: str) -> tuple[str, str]:
    """Step 2 of 2: check the pasted address belongs to step 1, then forget step 1."""
    if not STATE_FILE.exists():
        raise QuickBooksError("No sign-in in progress. Run qbo-connect --start first.")
    saved = json.loads(STATE_FILE.read_text("utf-8"))
    STATE_FILE.unlink()  # one attempt per sign-in
    if time.time() - saved["at"] > STATE_MAX_AGE_SECONDS:
        raise QuickBooksError("That sign-in is over 10 minutes old. Start again with --start.")
    return code_from_pasted_url(address, saved["state"])


def cmd_qbo_connect(args: argparse.Namespace) -> int:
    try:
        cfg = QBOConfig.from_env()
        require_sandbox(cfg.accounting_env)
        if args.start or args.finish:
            cfg = dataclasses.replace(cfg, redirect_uri=PLAYGROUND_REDIRECT_URI)
            if args.start:
                return _start_two_step(cfg)
            code, realm_id = _finish_two_step(args.finish)
            return _complete(cfg, code, realm_id)
        if args.playground:
            cfg = dataclasses.replace(cfg, redirect_uri=PLAYGROUND_REDIRECT_URI)
        state = new_state()
        url = authorize_url(cfg, state)
        print("Opening the QuickBooks sign-in page. Pick your SANDBOX company and click Connect.")
        print(f"If no browser opens, visit:\n  {url}")
        webbrowser.open(url)
        if args.playground:
            print(
                "\nAfter you click Connect, you'll land on an Intuit page. Copy the WHOLE address "
                "from the browser's address bar and paste it here."
            )
            code, realm_id = code_from_pasted_url(_ask_raw("Address: "), state)
        else:
            code, realm_id = _wait_for_callback(cfg.redirect_uri, state)
    except QuickBooksError as e:
        print(f"Not connected: {e}")
        return 1
    return _complete(cfg, code, realm_id)


def _complete(cfg: QBOConfig, code: str, realm_id: str) -> int:
    """Swap the code for tokens, save them, and prove the connection works."""
    try:
        tokens = exchange_code(cfg, code)  # same redirect_uri as the sign-in, as Intuit requires
        set_env_value(ENV_PATH, "QBO_REALM_ID", realm_id)
        set_env_value(ENV_PATH, "QBO_REFRESH_TOKEN", tokens["refresh_token"])
        cfg = QBOConfig.from_env()
        qbo = QuickBooksClient(cfg, _saver())
        try:
            info = qbo.query("select * from CompanyInfo")
        finally:
            qbo.close()
    except QuickBooksError as e:
        print(f"Not connected: {e}")
        return 1
    name = info[0].get("CompanyName", "?") if info else "?"
    print(f"Connected to QuickBooks sandbox company {name!r} (id {realm_id}). Saved to .env.")
    return 0


def _saver():
    return lambda token: set_env_value(ENV_PATH, "QBO_REFRESH_TOKEN", token)


def cmd_post(args: argparse.Namespace) -> int:
    with Database(args.db) as db:
        pending = to_post(db)
        if not pending:
            print("Nothing to post: no approved invoices waiting.")
            return 0
        print("These approved invoices will be created as UNPAID bills in the QuickBooks sandbox:")
        for s in pending:
            inv = s.invoice
            print(f"  #{s.id}  {inv.vendor_name}  {inv.invoice_number}  {inv.total} {inv.currency}")
        if not args.yes and _ask("Type yes to continue: ") != "yes":
            print("Nothing posted.")
            return 0
        try:
            cfg = QBOConfig.from_env()
            qbo = QuickBooksClient(cfg, _saver())
        except QuickBooksError as e:
            print(f"Can't post: {e}")
            return 1
        try:
            results = post_approved(db, qbo, cfg.expense_account)
        except QuickBooksError as e:
            print(f"Can't post: {e}")
            return 1
        finally:
            qbo.close()
    failed = 0
    for r in results:
        if r.error:
            failed += 1
            print(f"  #{r.invoice_id} NOT posted: {r.error}")
        elif r.existing:
            print(
                f"  #{r.invoice_id} already in QuickBooks as bill {r.bill_id}; "
                "recorded, not re-created"
            )
        else:
            print(f"  #{r.invoice_id} posted as unpaid bill {r.bill_id}")
    print(f"Done: {len(results) - failed} posted, {failed} not posted.")
    return 1 if failed else 0


def _ask_raw(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        raise QuickBooksError("No address was pasted.") from None


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip().lower()
    except EOFError:  # no keyboard attached: treat as "no"
        return ""


def add_commands(sub: argparse._SubParsersAction) -> None:
    connect = sub.add_parser("qbo-connect", help="Sign in to your QuickBooks sandbox company")
    connect.add_argument(
        "--start",
        action="store_true",
        help="Two-step sign-in, step 1: open the sign-in page (Intuit Playground redirect)",
    )
    connect.add_argument(
        "--finish",
        metavar="ADDRESS",
        help="Two-step sign-in, step 2: the address the browser landed on after Connect",
    )
    connect.add_argument(
        "--playground",
        action="store_true",
        help="Use Intuit's OAuth Playground redirect and paste the address back here",
    )
    connect.set_defaults(func=cmd_qbo_connect)

    post = sub.add_parser("post", help="Post approved invoices to QuickBooks as unpaid bills")
    post.add_argument("--yes", action="store_true", help="Don't ask for confirmation")
    post.set_defaults(func=cmd_post)
