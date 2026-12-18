"""Gmail collection, tested against a simulated Gmail (httpx.MockTransport). Offline."""

from __future__ import annotations

import base64
import hashlib
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from conftest import FIXTURES
from invoice_agent import gmail as gmail_module
from invoice_agent import gmail_commands
from invoice_agent.collect import (
    MAX_ATTACHMENT_BYTES,
    SeenEmails,
    content_matches_type,
    fetch_from_gmail,
    safe_filename,
)
from invoice_agent.envfile import set_env_value
from invoice_agent.gmail import (
    GMAIL_API,
    READONLY_SCOPE,
    TOKEN_URL,
    GmailClient,
    GmailConfig,
    GmailError,
    authorize_url,
    pkce_pair,
)
from invoice_agent.gmail_commands import LoopbackSignIn, check_granted

PDF = (FIXTURES / "invoices" / "brightpine_supply_inv-1042.pdf").read_bytes()
PDF2 = (FIXTURES / "invoices" / "tidewell_plumbing_tps-5531.pdf").read_bytes()
PNG = b"\x89PNG\r\n\x1a\n" + b"fake image body"
CFG = GmailConfig("client-id", "client-secret", "Invoices", "refresh-0")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def part(pid, filename, mime, *, att=None, data=None, disposition="attachment", size=None):
    body: dict = {"size": size if size is not None else len(data or b"x" * 10)}
    if att:
        body["attachmentId"] = att
    if data is not None and not att:
        body["data"] = b64(data)
    headers = [{"name": "Content-Disposition", "value": f'{disposition}; filename="{filename}"'}]
    return {"partId": pid, "filename": filename, "mimeType": mime, "headers": headers, "body": body}


def email(*parts):
    text = {"partId": "0", "mimeType": "text/plain", "filename": "", "body": {"data": b64(b"Hi")}}
    return {
        "payload": {
            "partId": "",
            "mimeType": "multipart/mixed",
            "filename": "",
            "parts": [text, *parts],
        }
    }


class FakeGmail:
    """Just enough of Gmail: tokens, labels, listing, reading emails and attachments."""

    def __init__(self) -> None:
        self.labels = [{"id": "INBOX", "name": "INBOX"}, {"id": "Label_7", "name": "Invoices"}]
        self.messages: dict[str, dict] = {}  # newest first, like Gmail
        self.attachments: dict[tuple[str, str], bytes] = {}
        self.requests: list[httpx.Request] = []
        self.fail_attachment_once: set[str] = set()
        self.token_reply: dict | None = None
        self.token_count = 0

    def add(self, message_id: str, *parts, files: dict[str, bytes] | None = None) -> None:
        self.messages[message_id] = email(*parts)
        for att_id, data in (files or {}).items():
            self.attachments[(message_id, att_id)] = data

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url == TOKEN_URL:
            form = parse_qs(request.content.decode())
            assert form["client_id"] == ["client-id"]
            assert form["grant_type"] == ["refresh_token"]
            self.token_count += 1
            if self.token_reply is not None:
                return httpx.Response(400, json=self.token_reply)
            return httpx.Response(
                200, json={"access_token": f"access-{self.token_count}", "expires_in": 3599}
            )
        assert request.method == "GET"
        assert request.headers["Authorization"].startswith("Bearer access-")
        path = url.removeprefix(GMAIL_API + "/")
        if path == "profile":
            return httpx.Response(200, json={"emailAddress": "someone@example.com"})
        if path == "labels":
            return httpx.Response(200, json={"labels": self.labels})
        if path == "messages":
            return self._list(request)
        bits = path.split("/")
        if len(bits) == 2 and bits[0] == "messages":
            assert request.url.params["format"] == "full"
            return httpx.Response(200, json={"id": bits[1], **self.messages[bits[1]]})
        if len(bits) == 4 and bits[2] == "attachments":
            if bits[3] in self.fail_attachment_once:
                self.fail_attachment_once.discard(bits[3])
                return httpx.Response(500, json={"error": {"message": "Backend Error"}})
            data = self.attachments[(bits[1], bits[3])]
            return httpx.Response(200, json={"size": len(data), "data": b64(data)})
        return httpx.Response(404, json={"error": {"message": f"unexpected {path}"}})

    def _list(self, request: httpx.Request) -> httpx.Response:
        assert request.url.params["labelIds"] == "Label_7"
        ids = list(self.messages)
        size = int(request.url.params["maxResults"])
        start = int(request.url.params.get("pageToken", "0"))
        body: dict = {"messages": [{"id": i} for i in ids[start : start + size]]}
        if start + size < len(ids):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)

    def gets(self, kind: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "GET" and f"/{kind}" in str(r.url)]


@pytest.fixture
def fake():
    return FakeGmail()


@pytest.fixture
def saved_tokens():
    return []


@pytest.fixture
def client(fake, saved_tokens):
    c = GmailClient(
        CFG, saved_tokens.append, http=httpx.Client(transport=httpx.MockTransport(fake.handler))
    )
    yield c
    c.close()


@pytest.fixture
def inbox(tmp_path):
    return tmp_path / "inbox"


@pytest.fixture
def seen(tmp_path):
    return SeenEmails(tmp_path / "gmail_seen.json")


def fetch(client, inbox, seen, **kw):
    return fetch_from_gmail(client, "Invoices", inbox, seen, **kw)


# -- what gets saved ------------------------------------------------------------------------


def test_saves_pdf_and_image_attachments(fake, client, inbox, seen):
    fake.add(
        "m1",
        part("1", "INV-1042.pdf", "application/pdf", att="a1"),
        part("2", "receipt.png", "image/png", data=PNG),  # small: inside the email itself
        files={"a1": PDF},
    )
    report = fetch(client, inbox, seen)
    assert report.new_emails == 1
    assert report.saved == ["gmail-m1-1-INV-1042.pdf", "gmail-m1-2-receipt.png"]
    assert (inbox / "gmail-m1-1-INV-1042.pdf").read_bytes() == PDF
    assert (inbox / "gmail-m1-2-receipt.png").read_bytes() == PNG
    assert "m1" in seen


def test_skips_files_that_arent_invoices(fake, client, inbox, seen):
    fake.add(
        "m1",
        part("1", "notes.docx", "application/vnd.openxmlformats", att="a1"),
        part("2", "logo.png", "image/png", data=PNG, disposition="inline"),
        part("3", "invoice.pdf", "application/pdf", att="a3"),  # really a program
        part("4", "huge.pdf", "application/pdf", att="a4", size=MAX_ATTACHMENT_BYTES + 1),
        files={"a1": b"PK..", "a3": b"MZ\x90\x00 not a pdf", "a4": PDF},
    )
    report = fetch(client, inbox, seen)
    assert report.saved == []
    assert dict(report.skipped) == {
        "notes.docx": "not a PDF or image",
        "logo.png": "picture inside the email text (e.g. a logo)",
        "invoice.pdf": "content isn't really a .pdf file",
        "huge.pdf": "larger than 20 MB",
    }
    downloaded = [str(r.url) for r in fake.gets("attachments")]
    assert not any(u.endswith(("/a1", "/a4")) for u in downloaded)  # never fetched
    assert not inbox.exists() or not any(inbox.iterdir())


def test_inline_pdf_is_still_saved(fake, client, inbox, seen):
    """Some mail apps (e.g. Apple Mail) mark attached PDFs as 'inline'."""
    fake.add(
        "m1",
        part("1", "bill.pdf", "application/pdf", att="a1", disposition="inline"),
        files={"a1": PDF},
    )
    assert fetch(client, inbox, seen).saved == ["gmail-m1-1-bill.pdf"]


def test_email_without_files_is_counted_and_not_read_again(fake, client, inbox, seen):
    fake.add("m1")
    report = fetch(client, inbox, seen)
    assert (report.new_emails, report.no_files, report.saved) == (1, 1, [])
    assert "m1" in seen


def test_each_email_is_fetched_only_once(fake, client, inbox, seen):
    fake.add("m1", part("1", "a.pdf", "application/pdf", att="a1"), files={"a1": PDF})
    fetch(client, inbox, seen)
    reads = len(fake.gets("messages/"))
    report = fetch(client, inbox, SeenEmails(seen.path))  # a later run, read from disk
    assert report.new_emails == 0 and report.saved == []
    assert len(fake.gets("messages/")) == reads  # no email opened again


def test_same_file_in_two_emails_is_saved_once(fake, client, inbox, seen):
    fake.add("m2", part("1", "fwd.pdf", "application/pdf", att="a1"), files={"a1": PDF})
    fake.add("m1", part("1", "orig.pdf", "application/pdf", att="a1"), files={"a1": PDF})
    report = fetch(client, inbox, seen)
    assert report.saved == ["gmail-m2-1-fwd.pdf"]
    assert report.duplicates == ["orig.pdf"]


def test_file_already_in_inbox_is_not_saved_again(fake, client, inbox, seen):
    inbox.mkdir()
    (inbox / "dropped-by-hand.pdf").write_bytes(PDF)
    fake.add("m1", part("1", "a.pdf", "application/pdf", att="a1"), files={"a1": PDF})
    assert fetch(client, inbox, seen).duplicates == ["a.pdf"]


@pytest.mark.parametrize(
    "name, expected",
    [
        ("INV 1042.pdf", "gmail-m1-2-INV 1042.pdf"),
        ("../../../Windows/evil.pdf", "gmail-m1-2-evil.pdf"),
        ("..\\..\\evil.PDF", "gmail-m1-2-evil.pdf"),
        ("faktura č.5|<>.pdf", "gmail-m1-2-faktura _.5.pdf"),
        ("....pdf", "gmail-m1-2-attachment.pdf"),
        ("CON.pdf", "gmail-m1-2-CON.pdf"),
    ],
)
def test_file_names_from_email_are_made_safe(name, expected):
    assert safe_filename("m1", "2", name) == expected


def test_saved_files_stay_inside_the_inbox(fake, client, inbox, seen):
    fake.add("m1", part("1", "../../escape.pdf", "application/pdf", att="a1"), files={"a1": PDF})
    (saved,) = fetch(client, inbox, seen).saved
    assert (inbox / saved).resolve().parent == inbox.resolve()
    assert not (inbox.parent.parent / "escape.pdf").exists()


@pytest.mark.parametrize(
    "suffix, data, ok",
    [
        (".pdf", PDF, True),
        (".PDF", PDF, True),
        (".pdf", PNG, False),
        (".png", PNG, True),
        (".jpg", b"\xff\xd8\xff\xe0rest", True),
        (".gif", b"GIF89a...", True),
        (".webp", b"RIFF\x00\x00\x00\x00WEBPVP8 ", True),
        (".webp", b"RIFF\x00\x00\x00\x00WAVEfmt ", False),
        (".exe", b"MZ", False),
    ],
)
def test_content_must_match_the_file_type(suffix, data, ok):
    assert content_matches_type(suffix, data) is ok


# -- reliability ------------------------------------------------------------------------------


def test_failed_email_is_tried_again_next_time(fake, client, inbox, seen):
    fake.add("m1", part("1", "a.pdf", "application/pdf", att="a1"), files={"a1": PDF})
    fake.fail_attachment_once.add("a1")
    first = fetch(client, inbox, seen)
    assert first.saved == [] and first.failed[0][0] == "m1"
    assert "m1" not in seen
    assert fetch(client, inbox, seen).saved == ["gmail-m1-1-a.pdf"]


def test_limit_leaves_the_rest_for_next_time(fake, client, inbox, seen):
    for i, data in enumerate([PDF, PDF2, PNG]):
        name = "x.png" if data is PNG else "x.pdf"
        fake.add(f"m{i}", part("1", name, "", att="a"), files={"a": data})
    first = fetch(client, inbox, seen, limit=2)
    assert (first.new_emails, first.more_waiting) == (2, True)
    second = fetch(client, inbox, seen, limit=2)
    assert (second.new_emails, second.more_waiting, len(second.saved)) == (1, False, 1)


def test_pages_through_every_email_under_the_label(fake, client, inbox, seen, monkeypatch):
    monkeypatch.setattr(gmail_module, "PAGE_SIZE", 1)
    fake.add("m1", part("1", "a.pdf", "", att="a"), files={"a": PDF})
    fake.add("m2", part("1", "b.pdf", "", att="a"), files={"a": PDF2})
    assert fetch(client, inbox, seen).new_emails == 2


# -- the label ------------------------------------------------------------------------------


def test_missing_label_is_explained(fake, client, inbox, seen):
    fake.labels = [{"id": "INBOX", "name": "INBOX"}]
    with pytest.raises(GmailError, match="No Gmail label named 'Invoices'. Create it"):
        fetch(client, inbox, seen)


def test_label_name_ignores_case(fake, client):
    fake.labels = [{"id": "Label_7", "name": "invoices"}]
    assert client.label_id("Invoices") == "Label_7"


def test_only_emails_under_the_label_are_listed(fake, client, inbox, seen):
    fake.add("m1")
    fetch(client, inbox, seen)
    (listing,) = fake.gets("messages?")
    assert listing.url.params["labelIds"] == "Label_7"
    assert "q" not in listing.url.params


# -- read-only, and the sign-in ---------------------------------------------------------------


def test_client_only_reads(fake, client, inbox, seen):
    fake.add("m1", part("1", "a.pdf", "", att="a1"), files={"a1": PDF})
    fetch(client, inbox, seen)
    client.profile()
    for r in fake.requests:
        if str(r.url) == TOKEN_URL:
            assert r.method == "POST"
        else:
            assert r.method == "GET" and str(r.url).startswith(GMAIL_API + "/")
    public = {n for n in dir(GmailClient) if not n.startswith("_")}
    assert public == {"attachment", "close", "label_id", "message", "message_ids", "profile"}


def test_sign_in_asks_for_read_only_access():
    verifier, challenge = pkce_pair()
    url = authorize_url(CFG, "http://127.0.0.1:5555/", "st", challenge)
    params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert params["scope"] == READONLY_SCOPE
    assert params["access_type"] == "offline" and params["prompt"] == "consent"
    assert params["code_challenge_method"] == "S256"
    digest = hashlib.sha256(verifier.encode()).digest()
    assert params["code_challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert "client_secret" not in params


@pytest.mark.parametrize(
    "tokens, message",
    [
        ({"scope": "openid", "refresh_token": "r"}, "wasn't granted"),
        (
            {
                "scope": f"{READONLY_SCOPE} https://www.googleapis.com/auth/gmail.modify",
                "refresh_token": "r",
            },
            "more Gmail access",
        ),
        ({"scope": "https://mail.google.com/", "refresh_token": "r"}, "wasn't granted"),
        ({"scope": READONLY_SCOPE}, "didn't return a long-lived sign-in"),
    ],
)
def test_sign_in_result_is_checked(tokens, message):
    with pytest.raises(GmailError, match=message):
        check_granted(tokens)


def test_sign_in_result_with_read_only_access_is_accepted():
    assert check_granted({"scope": READONLY_SCOPE, "refresh_token": "r"}) == "r"


def _reply(listener: LoopbackSignIn, query: str) -> str:
    result: dict = {}

    def run():
        try:
            result["code"] = listener.wait()
        except GmailError as e:
            result["error"] = str(e)

    t = threading.Thread(target=run)
    t.start()
    httpx.get(listener.redirect_uri + "favicon.ico")  # ignored, keeps waiting
    httpx.get(listener.redirect_uri + "?" + query)
    t.join(10)
    return result.get("code") or result["error"]


def test_sign_in_listener_accepts_matching_reply():
    listener = LoopbackSignIn("good-state", timeout=10)
    assert listener.redirect_uri.startswith("http://127.0.0.1:")
    assert _reply(listener, "state=good-state&code=one-time-code") == "one-time-code"


def test_sign_in_listener_rejects_wrong_state():
    listener = LoopbackSignIn("good-state", timeout=10)
    assert "state mismatch" in _reply(listener, "state=evil&code=stolen")


def test_sign_in_listener_reports_cancel():
    listener = LoopbackSignIn("good-state", timeout=10)
    assert "cancelled" in _reply(listener, "state=good-state&error=access_denied")


# -- tokens -----------------------------------------------------------------------------------


def test_not_connected_yet():
    with pytest.raises(GmailError, match="gmail-connect"):
        GmailClient(GmailConfig("id", "secret", "Invoices", None), lambda t: None)


def test_settings_are_required(monkeypatch):
    monkeypatch.delenv("GMAIL_CLIENT_ID", raising=False)
    with pytest.raises(GmailError, match="GMAIL_CLIENT_ID"):
        GmailConfig.from_env()


def test_new_refresh_token_is_saved(fake, client, saved_tokens):
    original = fake.handler

    def rotating(request):
        if str(request.url) == TOKEN_URL:
            fake.requests.append(request)
            return httpx.Response(200, json={"access_token": "access-9", "refresh_token": "new"})
        return original(request)

    client._http = httpx.Client(transport=httpx.MockTransport(rotating))
    client.profile()
    assert saved_tokens == ["new"]


def test_expired_sign_in_says_how_to_fix_it(fake, client):
    fake.token_reply = {"error": "invalid_grant", "error_description": "Token has been expired"}
    with pytest.raises(GmailError, match="Sign in again: python -m invoice_agent gmail-connect"):
        client.profile()


def test_agent_may_save_the_gmail_token_in_env(tmp_path):
    env = tmp_path / ".env"
    env.write_text("GMAIL_CLIENT_SECRET=keep\nGMAIL_REFRESH_TOKEN=\n", "utf-8")
    set_env_value(env, "GMAIL_REFRESH_TOKEN", "tok")
    assert env.read_text("utf-8") == "GMAIL_CLIENT_SECRET=keep\nGMAIL_REFRESH_TOKEN=tok\n"
    with pytest.raises(ValueError):
        set_env_value(env, "GMAIL_CLIENT_SECRET", "changed")


# -- the command ------------------------------------------------------------------------------


def test_fetch_command_reports_and_never_prints_tokens(fake, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GMAIL_CLIENT_ID", "client-id")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("GMAIL_REFRESH_TOKEN", "refresh-0")
    monkeypatch.delenv("GMAIL_LABEL", raising=False)
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(
        gmail_commands,
        "GmailClient",
        lambda cfg, save: GmailClient(cfg, save, http=httpx.Client(transport=transport)),
    )
    fake.add(
        "m1",
        part("1", "INV-1042.pdf", "application/pdf", att="a1"),
        part("2", "notes.docx", "application/msword", att="a2"),
        files={"a1": PDF},
    )
    from invoice_agent.cli import main

    assert main(["gmail-fetch"]) == 0
    out = capsys.readouterr().out
    assert "Checked Gmail label 'Invoices': 1 new email(s)." in out
    assert "Saved: gmail-m1-1-INV-1042.pdf" in out
    assert "Skipped notes.docx: not a PDF or image" in out
    assert "Next: python -m invoice_agent run --input data/inbox --dry-run" in out
    for secret in ("refresh-0", "access-1", "client-secret"):
        assert secret not in out
    assert (tmp_path / "data/inbox/gmail-m1-1-INV-1042.pdf").exists()
    assert Path(tmp_path / "data/gmail_seen.json").read_text("utf-8").count("m1") == 1
