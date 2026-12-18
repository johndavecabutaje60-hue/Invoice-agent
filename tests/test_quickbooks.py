"""QuickBooks posting, tested against a simulated QuickBooks (httpx.MockTransport). Offline."""

from __future__ import annotations

import base64
import json
import socket
import threading
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest

from conftest import EXPECTED
from invoice_agent.db import Database
from invoice_agent.envfile import set_env_value
from invoice_agent.models import Flag, Invoice, Status
from invoice_agent.post import dumps_exact, post_approved, request_id
from invoice_agent.quickbooks import (
    SANDBOX_API,
    TOKEN_URL,
    QBOConfig,
    QuickBooksClient,
    QuickBooksError,
)

REALM = "9341450000000000"


class FakeQuickBooks:
    """Just enough of QuickBooks: tokens, queries and creating bills."""

    def __init__(self) -> None:
        self.vendors = [
            {"Id": "56", "DisplayName": "Brightpine Supply Co.", "CurrencyRef": {"value": "USD"}},
            {"Id": "57", "DisplayName": "Copperleaf Catering Ltd", "CurrencyRef": {"value": "GBP"}},
            {"Id": "58", "DisplayName": "Harbor Lane Studio", "CurrencyRef": {"value": "EUR"}},
            {"Id": "59", "DisplayName": "Tidewell Plumbing Services"},  # home currency
        ]
        self.accounts = [
            {"Id": "7", "Name": "Office Expenses", "FullyQualifiedName": "Office Expenses"},
            {"Id": "8", "Name": "Travel", "FullyQualifiedName": "Travel"},
        ]
        self.home_currency = "USD"
        self.bills: list[dict] = []
        self.by_request_id: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.fail_create: str | None = None
        self.token_count = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url == TOKEN_URL:
            form = parse_qs(request.content.decode())
            expected = base64.b64encode(b"client-id:client-secret").decode()
            assert request.headers["Authorization"] == f"Basic {expected}"
            assert form["grant_type"] == ["refresh_token"]
            self.token_count += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{self.token_count}",
                    "refresh_token": f"refresh-{self.token_count}",
                    "expires_in": 3600,
                },
            )
        assert request.headers["Authorization"].startswith("Bearer access-")
        assert request.url.params["minorversion"] == "75"
        base = f"{SANDBOX_API}/company/{REALM}"
        if url == f"{base}/query":
            return self._query(request.content.decode())
        if url == f"{base}/bill":
            return self._create_bill(request)
        return httpx.Response(500, json={"unexpected": url})

    def _query(self, sql: str) -> httpx.Response:
        entity = sql.split()[3]
        if entity == "Vendor":
            rows = self.vendors
        elif entity == "Account":
            rows = self.accounts
        elif entity == "Preferences":
            rows = [{"CurrencyPrefs": {"HomeCurrency": {"value": self.home_currency}}}]
        elif entity == "CompanyInfo":
            rows = [{"CompanyName": "Sandbox Company_US_1"}]
        elif entity == "Bill":
            vendor = sql.split("VendorRef = '")[1].split("'")[0]
            rows = [b for b in self.bills if b["VendorRef"]["value"] == vendor]
        else:
            return httpx.Response(400, json={"unexpected": sql})
        body = json.loads(dumps_exact({"QueryResponse": {entity: rows}}))
        return httpx.Response(200, json=body)

    def _create_bill(self, request: httpx.Request) -> httpx.Response:
        if self.fail_create:
            return httpx.Response(
                400,
                json={
                    "Fault": {
                        "Error": [
                            {"Message": "Business Validation Error", "Detail": self.fail_create}
                        ]
                    }
                },
            )
        rid = request.url.params["requestid"]
        if rid in self.by_request_id:
            return httpx.Response(200, json={"Bill": self.by_request_id[rid]})
        bill = json.loads(request.content, parse_float=Decimal)
        bill["Id"] = str(100 + len(self.bills))
        bill["TotalAmt"] = sum((ln["Amount"] for ln in bill["Line"]), Decimal("0"))
        bill["_raw"] = request.content.decode()
        self.bills.append(bill)
        self.by_request_id[rid] = bill
        return httpx.Response(200, content=dumps_exact({"Bill": bill}))


@pytest.fixture
def qb():
    return FakeQuickBooks()


def config(**overrides) -> QBOConfig:
    values = dict(
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="http://localhost:8766/callback",
        realm_id=REALM,
        refresh_token="refresh-0",
        expense_account="Office Expenses",
        accounting_env="sandbox",
    )
    values.update(overrides)
    return QBOConfig(**values)


@pytest.fixture
def saved_tokens():
    return []


@pytest.fixture
def client(qb, saved_tokens):
    c = QuickBooksClient(
        config(), saved_tokens.append, http=httpx.Client(transport=httpx.MockTransport(qb.handler))
    )
    yield c
    c.close()


@pytest.fixture
def db():
    with Database(":memory:") as database:
        yield database


def sample(stem: str) -> Invoice:
    return Invoice.model_validate_json((EXPECTED / f"{stem}.json").read_text("utf-8"))


def add(db, stem, status=Status.APPROVED) -> int:
    """Put a sample invoice in the database and take it to `status`."""
    inv = sample(stem)
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    flagged = status == Status.FLAGGED
    db.record_checks(
        invoice_id,
        Status.FLAGGED if flagged else Status.READY,
        [Flag(code="unknown_vendor", message="x")] if flagged else [],
    )
    if status == Status.APPROVED:
        db.approve(invoice_id, "Dana", flags_checked=True)
    return invoice_id


def creates(qb):
    return [r for r in qb.requests if str(r.url).split("?")[0].endswith("/bill")]


# --- posting -----------------------------------------------------------------------


def test_posts_approved_invoice_as_unpaid_bill(db, client, qb):
    invoice_id = add(db, "brightpine_supply_inv-1042")
    (result,) = post_approved(db, client, "Office Expenses")
    assert result.error is None and result.bill_id == "100"

    bill = qb.bills[0]
    assert bill["VendorRef"] == {"value": "56"}
    assert bill["CurrencyRef"] == {"value": "USD"}
    assert bill["DocNumber"] == "INV-1042"
    assert bill["TxnDate"] == "2026-11-02" and bill["DueDate"] == "2026-12-02"
    assert [ln["Amount"] for ln in bill["Line"]] == [
        Decimal("85.00"),
        Decimal("25.00"),
        Decimal("39.98"),
        Decimal("12.00"),
    ]
    assert bill["Line"][0]["Description"] == "Recycled copy paper (ream) (10 x 8.50)"
    assert bill["Line"][3]["Description"] == "Tax"
    assert {ln["AccountBasedExpenseLineDetail"]["AccountRef"]["value"] for ln in bill["Line"]} == {
        "7"
    }
    assert bill["TotalAmt"] == Decimal("161.98")
    assert "approved by Dana" in bill["PrivateNote"]
    for forbidden in ("Balance", "LinkedTxn", "PayType"):  # nothing about paying
        assert forbidden not in bill

    stored = db.get(invoice_id)
    assert stored.status == Status.POSTED and stored.accounting_bill_id == "100"
    assert db.audit_entries(invoice_id)[-1]["details"]["bill_id"] == "100"


def test_amounts_are_sent_as_exact_numbers(db, client, qb):
    add(db, "brightpine_supply_inv-1042")
    post_approved(db, client, "Office Expenses")
    raw = qb.bills[0]["_raw"]
    assert '"Amount": 39.98' in raw and '"Amount": 85.00' in raw
    assert "39.98000" not in raw and '"39.98"' not in raw


def test_discount_tax_and_shipping_lines(db, client, qb):
    add(db, "harbor_lane_studio_hl-2207")
    (result,) = post_approved(db, client, "Office Expenses")
    assert result.error is None
    lines = {ln["Description"]: ln["Amount"] for ln in qb.bills[0]["Line"]}
    assert lines["Discount"] == Decimal("-60.00")
    assert lines["Tax"] == Decimal("108.00") and lines["Shipping"] == Decimal("15.00")
    assert qb.bills[0]["TotalAmt"] == Decimal("663.00")
    assert qb.bills[0]["CurrencyRef"] == {"value": "EUR"}


def test_vendor_without_currency_uses_home_currency(db, client, qb):
    add(db, "tidewell_plumbing_tps-5531")
    (result,) = post_approved(db, client, "Office Expenses")
    assert result.error is None and qb.bills[0]["CurrencyRef"] == {"value": "USD"}


@pytest.mark.parametrize("status", [Status.READY, Status.FLAGGED, Status.REJECTED])
def test_only_approved_invoices_are_posted(db, client, qb, status):
    if status == Status.REJECTED:
        invoice_id = add(db, "brightpine_supply_inv-1042", Status.READY)
        db.reject(invoice_id, "Dana", "no")
    else:
        add(db, "brightpine_supply_inv-1042", status)
    assert post_approved(db, client, "Office Expenses") == []
    assert qb.requests == []  # didn't even sign in


def test_never_posts_twice(db, client, qb):
    add(db, "brightpine_supply_inv-1042")
    post_approved(db, client, "Office Expenses")
    assert post_approved(db, client, "Office Expenses") == []
    assert len(creates(qb)) == 1 and len(qb.bills) == 1


def test_bill_already_in_quickbooks_is_recorded_not_recreated(db, client, qb):
    invoice_id = add(db, "brightpine_supply_inv-1042")
    qb.bills.append(
        {
            "Id": "77",
            "VendorRef": {"value": "56"},
            "DocNumber": "INV-1042",
            "TotalAmt": Decimal("161.98"),
            "Line": [],
        }
    )
    (result,) = post_approved(db, client, "Office Expenses")
    assert (result.bill_id, result.existing) == ("77", True)
    assert creates(qb) == []
    assert db.get(invoice_id).accounting_bill_id == "77"


def test_same_number_different_total_in_quickbooks_is_refused(db, client, qb):
    invoice_id = add(db, "brightpine_supply_inv-1042")
    qb.bills.append(
        {
            "Id": "77",
            "VendorRef": {"value": "56"},
            "DocNumber": "INV-1042",
            "TotalAmt": Decimal("99.00"),
            "Line": [],
        }
    )
    (result,) = post_approved(db, client, "Office Expenses")
    assert "already has bill 77" in result.error and creates(qb) == []
    assert db.get(invoice_id).status == Status.APPROVED


def test_request_id_is_stable_per_invoice(db, client, qb):
    invoice_id = add(db, "brightpine_supply_inv-1042")
    post_approved(db, client, "Office Expenses")
    sent = creates(qb)[0].url.params["requestid"]
    assert (
        sent
        == request_id(db.get(invoice_id))
        == f"ia-{sample('brightpine_supply_inv-1042').source_sha256[:40]}"
    )


def _refused(db, client, qb, stem):
    invoice_id = add(db, stem)
    (result,) = post_approved(db, client, "Office Expenses")
    stored = db.get(invoice_id)
    assert result.bill_id is None and creates(qb) == []
    assert stored.status == Status.APPROVED and stored.accounting_bill_id is None
    assert stored.error == result.error
    assert db.audit_entries(invoice_id)[-1]["action"] == "post_failed"
    return result.error


def test_missing_vendor_is_refused_not_created(db, client, qb):
    qb.vendors = [v for v in qb.vendors if v["Id"] != "56"]
    error = _refused(db, client, qb, "brightpine_supply_inv-1042")
    assert "isn't in QuickBooks" in error and "never creates vendors" in error


def test_currency_mismatch_is_refused(db, client, qb):
    qb.vendors[2]["CurrencyRef"] = {"value": "USD"}  # Harbor Lane, invoice is EUR
    assert "uses USD" in _refused(db, client, qb, "harbor_lane_studio_hl-2207")


def test_totals_that_dont_add_up_are_refused_not_adjusted(db, client, qb):
    error = _refused(db, client, qb, "copperleaf_catering_cc-0388")
    assert "261.60" in error and "271.60" in error and "never adjusted" in error


def test_too_many_decimal_places_is_refused(db, client, qb):
    inv = sample("tidewell_plumbing_tps-5531")
    inv.line_items[1].amount = Decimal("48.495")
    inv.total = Decimal("360.175")
    invoice_id = db.add_new(inv.source_file, inv.source_sha256)
    db.save_extraction(invoice_id, inv)
    db.record_checks(invoice_id, Status.READY, [])
    db.approve(invoice_id, "Dana", flags_checked=False)
    (result,) = post_approved(db, client, "Office Expenses")
    assert "decimal places" in result.error and creates(qb) == []


def test_quickbooks_error_is_recorded_and_invoice_stays_approved(db, client, qb):
    qb.fail_create = "Duplicate Document Number Error"
    invoice_id = add(db, "brightpine_supply_inv-1042")
    (result,) = post_approved(db, client, "Office Expenses")
    error = result.error
    assert "Business Validation Error: Duplicate Document Number Error" in error
    assert db.get(invoice_id).status == Status.APPROVED

    qb.fail_create = None  # fixed in QuickBooks: posting again works
    (retry,) = post_approved(db, client, "Office Expenses")
    assert retry.error is None and db.get(invoice_id).status == Status.POSTED


def test_one_refusal_doesnt_stop_the_others(db, client, qb):
    add(db, "copperleaf_catering_cc-0388")  # math doesn't add up
    add(db, "brightpine_supply_inv-1042")
    results = post_approved(db, client, "Office Expenses")
    assert [r.error is None for r in results] == [False, True]


@pytest.mark.parametrize(
    ("accounts", "message"),
    [([], "Found no"), ([{"Id": "7", "Name": "Office Expenses"}] * 2, "Found 2")],
)
def test_expense_account_must_match_exactly_one(db, client, qb, accounts, message):
    add(db, "brightpine_supply_inv-1042")
    qb.accounts = accounts
    with pytest.raises(QuickBooksError, match=message):
        post_approved(db, client, "Office Expenses")
    assert creates(qb) == []


def test_expense_account_setting_is_required(db, client):
    add(db, "brightpine_supply_inv-1042")
    with pytest.raises(QuickBooksError, match="QBO_EXPENSE_ACCOUNT"):
        post_approved(db, client, None)


# --- the client ----------------------------------------------------------------------


@pytest.mark.parametrize("env", ["production", "live", "", "Sandbox"])
def test_anything_but_sandbox_is_refused(env):
    with pytest.raises(QuickBooksError, match="only works with the QuickBooks sandbox"):
        QuickBooksClient(config(accounting_env=env), lambda t: None)


def test_not_connected_yet():
    with pytest.raises(QuickBooksError, match="qbo-connect"):
        QuickBooksClient(config(refresh_token=None), lambda t: None)


def test_new_refresh_token_is_saved(db, client, qb, saved_tokens):
    add(db, "brightpine_supply_inv-1042")
    post_approved(db, client, "Office Expenses")
    assert saved_tokens == ["refresh-1"]
    assert qb.token_count == 1  # one sign-in reused for every call in the run


def test_client_can_only_read_and_create_bills(db, client, qb):
    public = {n for n in dir(QuickBooksClient) if not n.startswith("_")}
    assert public == {"query", "create_bill", "close"}
    for stem in ("brightpine_supply_inv-1042", "harbor_lane_studio_hl-2207"):
        add(db, stem)
    post_approved(db, client, "Office Expenses")
    for r in qb.requests:
        assert r.method == "POST"
        path = str(r.url).split("?")[0]
        assert path == TOKEN_URL or path.endswith(("/query", "/bill"))
        assert path == TOKEN_URL or path.startswith(SANDBOX_API)


def test_queries_never_contain_invoice_text(db, client, qb):
    qb.vendors[0]["DisplayName"] = "Brightpine Supply Co."
    add(db, "brightpine_supply_inv-1042")
    post_approved(db, client, "Office Expenses")
    for r in qb.requests:
        if str(r.url).split("?")[0].endswith("/query"):
            assert "Brightpine" not in r.content.decode() and "INV-1042" not in r.content.decode()


def test_dumps_exact():
    out = dumps_exact({"a": Decimal("0.10"), "b": [Decimal("-60.00"), Decimal("7")], "c": "x"})
    assert out == b'{"a": 0.10, "b": [-60.00, 7], "c": "x"}'


# --- .env --------------------------------------------------------------------------


def test_env_update_changes_only_its_own_line(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=keep-me\nQBO_REFRESH_TOKEN=old\n# comment\n", "utf-8")
    set_env_value(env, "QBO_REFRESH_TOKEN", "new")
    set_env_value(env, "QBO_REALM_ID", "123")
    assert env.read_text("utf-8") == (
        "ANTHROPIC_API_KEY=keep-me\nQBO_REFRESH_TOKEN=new\n# comment\nQBO_REALM_ID=123\n"
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [("ANTHROPIC_API_KEY", "x"), ("ACCOUNTING_ENV", "production"), ("QBO_REALM_ID", "1\nX=2")],
)
def test_env_update_refuses_other_keys_and_newlines(tmp_path, key, value):
    env = tmp_path / ".env"
    env.write_text("ACCOUNTING_ENV=sandbox\n", "utf-8")
    with pytest.raises(ValueError):
        set_env_value(env, key, value)
    assert env.read_text("utf-8") == "ACCOUNTING_ENV=sandbox\n"


# --- sign-in callback ------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _callback(port: int, *queries: str) -> None:
    def send():
        import time

        time.sleep(0.2)
        for q in queries:
            httpx.get(f"http://127.0.0.1:{port}{q}")

    threading.Thread(target=send, daemon=True).start()


def test_sign_in_callback_accepts_matching_state():
    from invoice_agent.qbo_commands import _wait_for_callback

    port = _free_port()
    _callback(port, "/favicon.ico", "/callback?code=abc&realmId=42&state=s3cret")
    assert _wait_for_callback(f"http://localhost:{port}/callback", "s3cret") == ("abc", "42")


def test_sign_in_callback_rejects_wrong_state():
    from invoice_agent.qbo_commands import _wait_for_callback

    port = _free_port()
    _callback(port, "/callback?code=abc&realmId=42&state=forged")
    with pytest.raises(QuickBooksError, match="state mismatch"):
        _wait_for_callback(f"http://localhost:{port}/callback", "s3cret")


def test_sign_in_needs_a_local_redirect():
    from invoice_agent.qbo_commands import _wait_for_callback

    with pytest.raises(QuickBooksError, match="localhost"):
        _wait_for_callback("https://example.com/callback", "s")


def test_post_command_asks_before_posting(tmp_path, monkeypatch, capsys):
    from invoice_agent import cli

    db_path = tmp_path / "agent.db"
    with Database(db_path) as database:
        add(database, "brightpine_supply_inv-1042")
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert cli.main(["--db", str(db_path), "post"]) == 0
    out = capsys.readouterr().out
    assert "UNPAID bills" in out and "Nothing posted." in out
    with Database(db_path) as database:
        assert database.list_invoices(Status.APPROVED)[0].accounting_bill_id is None


def test_pasted_address_gives_code_and_company():
    from invoice_agent.qbo_commands import code_from_pasted_url

    url = (
        "https://developer.intuit.com/v2/OAuth2Playground/RedirectUrl"
        "?code=AB11&state=s3cret&realmId=9341"
    )
    assert code_from_pasted_url(f"  {url}\n", "s3cret") == ("AB11", "9341")


@pytest.mark.parametrize(
    ("pasted", "message"),
    [
        ("https://x/RedirectUrl?code=AB11&state=forged&realmId=1", "state mismatch"),
        ("https://x/RedirectUrl?state=s3cret", "no code"),
        ("https://x/RedirectUrl?error=access_denied&state=s3cret", "cancelled"),
        ("not a url", "state mismatch"),
    ],
)
def test_pasted_address_is_checked(pasted, message):
    from invoice_agent.qbo_commands import code_from_pasted_url

    with pytest.raises(QuickBooksError, match=message):
        code_from_pasted_url(pasted, "s3cret")


def test_two_step_sign_in_checks_state_and_age(tmp_path, monkeypatch):
    from invoice_agent import qbo_commands as qc

    monkeypatch.setattr(qc, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(qc.webbrowser, "open", lambda url: None)
    qc._start_two_step(config(redirect_uri=qc.PLAYGROUND_REDIRECT_URI))
    state = json.loads((tmp_path / "state.json").read_text())["state"]
    url = f"{qc.PLAYGROUND_REDIRECT_URI}?code=C1&state={state}&realmId=77"
    assert qc._finish_two_step(url) == ("C1", "77")
    with pytest.raises(QuickBooksError, match="No sign-in in progress"):
        qc._finish_two_step(url)  # one use only

    qc._start_two_step(config())
    saved = json.loads((tmp_path / "state.json").read_text())
    saved["at"] -= qc.STATE_MAX_AGE_SECONDS + 1
    (tmp_path / "state.json").write_text(json.dumps(saved))
    with pytest.raises(QuickBooksError, match="over 10 minutes"):
        qc._finish_two_step(
            f"{qc.PLAYGROUND_REDIRECT_URI}?code=C1&state={saved['state']}&realmId=7"
        )
