"""Review screen: a local web page where a person approves or rejects invoices.

    python -m invoice_agent review --docs data/inbox

Safety:
* Listens on 127.0.0.1 only, and refuses requests whose Host isn't this machine (stops
  DNS-rebinding tricks from other websites).
* Approve/Reject forms carry a secret token created at start-up, so another website can't
  submit them from your browser.
* Invoice text is untrusted: templates escape everything, and the page runs no scripts.
* The original document is served only if its SHA-256 matches an invoice in the database.
"""

from __future__ import annotations

import hmac
import secrets
from pathlib import Path
from typing import Any

from flask import Flask, abort, redirect, render_template, request, send_file, url_for

from invoice_agent.collect import MEDIA_TYPES, sha256_of
from invoice_agent.db import Database, InvalidTransition
from invoice_agent.models import Status

LIST_FILTERS = {
    "review": (Status.FLAGGED, Status.READY),
    "flagged": (Status.FLAGGED,),
    "ready": (Status.READY,),
    "approved": (Status.APPROVED,),
    "rejected": (Status.REJECTED,),
    "posted": (Status.POSTED,),
    "new": (Status.NEW,),
    "all": tuple(Status),
}
REVIEWABLE = (Status.FLAGGED, Status.READY)


class DocumentIndex:
    """Finds original files in the docs folder by SHA-256. Re-hashes only changed files."""

    def __init__(self, folder: Path) -> None:
        # Absolute: Flask's send_file reads relative paths from the package folder, not the cwd.
        self.folder = Path(folder).resolve()
        self._cache: dict[Path, tuple[float, int, str]] = {}

    def find(self, sha256: str) -> Path | None:
        if not self.folder.is_dir():
            return None
        for path in sorted(self.folder.iterdir()):
            if not path.is_file() or path.suffix.lower() not in MEDIA_TYPES:
                continue
            stat = path.stat()
            cached = self._cache.get(path)
            if cached is None or cached[:2] != (stat.st_mtime, stat.st_size):
                cached = (stat.st_mtime, stat.st_size, sha256_of(path.read_bytes()))
                self._cache[path] = cached
            if cached[2] == sha256:
                return path
        return None


def create_app(
    db_path: Path | str,
    docs_folder: Path,
    reviewer: str,
    allowed_hosts: set[str] | None = None,
) -> Flask:
    app = Flask(__name__)
    csrf_token = secrets.token_urlsafe(32)
    documents = DocumentIndex(docs_folder)
    hosts = allowed_hosts or {"127.0.0.1", "localhost"}

    def open_db() -> Database:
        # One connection per request: SQLite connections can't be shared across threads.
        return Database(db_path)

    @app.before_request
    def check_host() -> None:
        if request.host.split(":")[0] not in hosts:
            abort(403)

    @app.after_request
    def security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "no-referrer"
        if response.mimetype == "text/html":
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
                "frame-src 'self'; object-src 'self'; form-action 'self'; "
                "frame-ancestors 'self'; base-uri 'none'"
            )
        return response

    @app.context_processor
    def common() -> dict[str, Any]:
        return {"reviewer": reviewer, "csrf_token": csrf_token, "Status": Status}

    def require_csrf() -> None:
        sent = request.form.get("csrf_token", "")
        if not hmac.compare_digest(sent, csrf_token):
            abort(400, "Missing or wrong form token. Reload the page and try again.")

    @app.get("/")
    def index():
        name = request.args.get("status", "review")
        if name not in LIST_FILTERS:
            abort(404)
        with open_db() as db:
            rows = [s for s in db.list_invoices() if s.status in LIST_FILTERS[name]]
            counts = {key: 0 for key in LIST_FILTERS}
            for s in db.list_invoices():
                for key, statuses in LIST_FILTERS.items():
                    if s.status in statuses:
                        counts[key] += 1
        return render_template(
            "list.html",
            rows=rows,
            current=name,
            filters=list(LIST_FILTERS),
            counts=counts,
            message=request.args.get("message"),
        )

    def render_detail(invoice_id: int, error: str | None = None, status_code: int = 200):
        with open_db() as db:
            stored = db.get(invoice_id)
            if stored is None:
                abort(404)
            audit = db.audit_entries(invoice_id)
        doc = documents.find(stored.sha256)
        return (
            render_template(
                "detail.html",
                s=stored,
                inv=stored.invoice,
                audit=audit,
                doc_found=doc is not None,
                doc_is_pdf=doc is not None and doc.suffix.lower() == ".pdf",
                docs_folder=str(docs_folder),
                can_review=stored.status in REVIEWABLE,
                error=error,
                done=request.args.get("done"),
            ),
            status_code,
        )

    @app.get("/invoice/<int:invoice_id>")
    def detail(invoice_id: int):
        return render_detail(invoice_id)

    @app.get("/invoice/<int:invoice_id>/document")
    def document(invoice_id: int):
        with open_db() as db:
            stored = db.get(invoice_id)
        if stored is None:
            abort(404)
        path = documents.find(stored.sha256)
        if path is None:
            abort(404)
        return send_file(path, mimetype=MEDIA_TYPES[path.suffix.lower()], as_attachment=False)

    def next_to_review(after_id: int) -> int | None:
        with open_db() as db:
            pending = [s.id for s in db.list_invoices() if s.status in REVIEWABLE]
        later = [i for i in pending if i > after_id]
        return (later or pending or [None])[0]

    def done(invoice_id: int, message: str):
        nxt = next_to_review(invoice_id)
        if nxt is None:
            return redirect(url_for("index", message=message + " Nothing left to review."))
        return redirect(url_for("detail", invoice_id=nxt, done=message))

    @app.post("/invoice/<int:invoice_id>/approve")
    def approve(invoice_id: int):
        require_csrf()
        try:
            with open_db() as db:
                db.approve(
                    invoice_id,
                    reviewer,
                    flags_checked=request.form.get("flags_checked") == "yes",
                    note=request.form.get("note", "").strip() or None,
                )
        except KeyError:
            abort(404)
        except (InvalidTransition, ValueError) as e:
            return render_detail(invoice_id, error=str(e), status_code=400)
        return done(invoice_id, f"Invoice #{invoice_id} approved.")

    @app.post("/invoice/<int:invoice_id>/reject")
    def reject(invoice_id: int):
        require_csrf()
        try:
            with open_db() as db:
                db.reject(invoice_id, reviewer, request.form.get("reason", ""))
        except KeyError:
            abort(404)
        except (InvalidTransition, ValueError) as e:
            return render_detail(invoice_id, error=str(e), status_code=400)
        return done(invoice_id, f"Invoice #{invoice_id} rejected.")

    return app
