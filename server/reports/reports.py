#!/usr/bin/env python3
"""
bapTV report intake service.

The app sends a diagnostics report (only after the user agrees) to POST /v1/report. The service
stores the full report on disk and opens a GitHub issue with a short, non-sensitive summary.
The full report (log, channel list) never goes to GitHub; it can be read only with the admin
password at GET /v1/reports/<id>.

Each report gets a secret follow-up link (GET /r/<id>?k=<key>, shown on the TV as a QR code): a form
without any login where the user can leave an email address and notes. The email address is stored
only on this server; the notes are added to the GitHub issue as a comment.

Standard library only. Configuration through environment variables; secrets from files
(Docker Compose secrets).
"""
import base64
import hmac
import html
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _read_secret(path):
    try:
        return Path(path).read_text().strip() or None
    except FileNotFoundError:
        return None
    except OSError as e:
        # Typically the secret file on the host is not readable by the container user (uid 10001).
        logging.warning("cannot read secret %s: %s", path, e)
        return None


class Config:
    def __init__(self, env=os.environ):
        self.data_dir = Path(env.get("DATA_DIR", "/data"))
        self.port = int(env.get("PORT", "8080"))
        self.github_repo = env.get("GITHUB_REPO", "")
        self.github_labels = [l for l in env.get("GITHUB_LABELS", "").split(",") if l.strip()]
        self.github_token_file = env.get("GITHUB_TOKEN_FILE", "/run/secrets/github_token")
        self.admin_password = _read_secret(env.get("ADMIN_PASSWORD_FILE", "/run/secrets/admin_password"))
        self.trust_proxy = env.get("TRUST_PROXY", "0") == "1"
        self.max_body = int(env.get("MAX_BODY_BYTES", 2 * 1024 * 1024))
        self.per_ip_per_hour = int(env.get("RATE_PER_IP_HOUR", "5"))
        self.issues_per_day = int(env.get("MAX_ISSUES_PER_DAY", "30"))
        self.retention_days = int(env.get("RETENTION_DAYS", "180"))
        # Follow-up form: how long the link works, how often one report can be amended, limit per IP.
        self.followup_days = int(env.get("FOLLOWUP_DAYS", "30"))
        self.followups_per_report = int(env.get("MAX_FOLLOWUPS_PER_REPORT", "5"))
        self.followups_per_ip_hour = int(env.get("FOLLOWUP_RATE_PER_IP_HOUR", "10"))
        # Optional ntfy topic URL for "new follow-up" notifications (never carries the email address).
        self.notify_url = env.get("NOTIFY_URL", "")


# Summary fields that may appear in the public GitHub issue, with their maximum length.
SUMMARY_FIELDS = {
    "appVersion": 32, "appVersionCode": 12, "manufacturer": 64, "model": 64, "android": 16, "sdk": 4,
    "tuner": 120, "reason": 64, "error": 300, "region": 8, "language": 16,
}
REASONS = {"user", "scan_failed", "no_tuner", "crash", "playback", "other"}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
EMAIL_RE = re.compile(r"^[^@\s<>\"']{1,64}@[^@\s<>\"']{1,190}\.[^@\s<>\"']{2,63}$")
MAX_NOTES = 4000
MAX_FORM_BODY = 16 * 1024


class ValidationError(Exception):
    pass


MAX_DECOMPRESSED = 8 * 1024 * 1024


def _gunzip(raw: bytes) -> bytes:
    """Decompresses with a size cap (a small gzip body must not expand into gigabytes)."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(raw, MAX_DECOMPRESSED + 1)
    except zlib.error as e:
        raise ValidationError("invalid gzip body") from e
    if len(out) > MAX_DECOMPRESSED or d.unconsumed_tail:
        raise ValidationError("report too large")
    if not d.eof:
        raise ValidationError("invalid gzip body")
    return out


def parse_report(raw: bytes, content_encoding: str = "") -> dict:
    """Decodes and validates a report body: {"summary": {...}, "report": "<full text>"}."""
    if content_encoding.lower() == "gzip":
        raw = _gunzip(raw)
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValidationError("body must be UTF-8 JSON") from e
    if not isinstance(body, dict) or not isinstance(body.get("summary"), dict):
        raise ValidationError("missing summary object")
    report = body.get("report", "")
    if not isinstance(report, str):
        raise ValidationError("report must be a string")
    summary = {}
    for key, limit in SUMMARY_FIELDS.items():
        value = body["summary"].get(key)
        if value is None:
            continue
        value = re.sub(r"[\x00-\x1f\x7f]", " ", str(value)).strip()[:limit]
        if value:
            summary[key] = value
    if not summary.get("appVersion"):
        raise ValidationError("summary.appVersion is required")
    if summary.get("reason", "user") not in REASONS:
        summary["reason"] = "other"
    return {"summary": summary, "report": report}


def _md(text: str) -> str:
    """Neutralizes Markdown/HTML and @-mentions in values that go into the issue."""
    text = re.sub(r"[<>`|*_\[\]#]", " ", text)
    return text.replace("@", "@​")


def issue_title(summary: dict) -> str:
    # Titles are plain text on GitHub (no Markdown, no mention notifications); values are already length-limited.
    reason = summary.get("reason", "user").replace("_", " ")
    device = " ".join(x for x in (summary.get("manufacturer"), summary.get("model")) if x) or "unknown device"
    return f"[report] {reason} – {device}, {summary['appVersion']}"[:200]


def issue_body(report_id: str, summary: dict) -> str:
    rows = "\n".join(f"| {k} | {_md(v)} |" for k, v in summary.items() if k != "error")
    error = summary.get("error")
    error_block = f"\n**Last error:**\n\n    {_md(error)}\n" if error else ""
    return (
        "Automatic report sent from the app by a user.\n\n"
        "| Field | Value |\n|---|---|\n" + rows + "\n" + error_block +
        f"\nFull report (log, channel list) is stored privately on the report server: `{report_id}`.\n"
    )


class RateLimiter:
    def __init__(self, limit: int, window_s: float):
        self.limit, self.window = limit, window_s
        self.hits = {}
        self.lock = threading.Lock()

    def allow(self, key: str, now: float = None) -> bool:
        now = time.time() if now is None else now
        with self.lock:
            recent = [t for t in self.hits.get(key, []) if now - t < self.window]
            if len(recent) >= self.limit:
                self.hits[key] = recent
                return False
            recent.append(now)
            self.hits[key] = recent
            if len(self.hits) > 10000:  # drop idle keys
                self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] < self.window}
            return True


class GitHub:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def token(self):
        # Read on every use: a token added or rotated later works without a restart.
        return _read_secret(self.cfg.github_token_file)

    def create_issue(self, title: str, body: str):
        payload = {"title": title, "body": body}
        if self.cfg.github_labels:
            payload["labels"] = self.cfg.github_labels
        data = self._post("issues", payload, "issue")
        try:
            return {"number": data["number"], "url": data["html_url"]} if data is not None else None
        except (KeyError, TypeError) as e:  # TypeError – a JSON answer that is not an object
            logging.warning("GitHub issue failed: %s", e)
            return None

    def add_comment(self, issue_number: int, body: str) -> bool:
        return self._post(f"issues/{int(issue_number)}/comments", {"body": body}, "comment") is not None

    def _post(self, endpoint: str, payload: dict, what: str):
        """POSTs to the repository API; returns the decoded answer or None (never raises)."""
        token = self.token()
        if not (token and self.cfg.github_repo):
            logging.warning("no GitHub token or repo – %s not created", what)
            return None
        req = urllib.request.Request(
            f"https://api.github.com/repos/{self.cfg.github_repo}/{endpoint}",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "baptv-reports",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            # Reading the error body may fail too (connection reset) – the report is stored already, so no
            # exception may reach the client: it would send the report again and make a duplicate.
            try:
                detail = e.read(500).decode("utf-8", "replace")
            except OSError:
                detail = ""
            logging.warning("GitHub %s failed: HTTP %s %s", what, e.code, detail)
            return None
        # URLError, socket timeouts and resets are all OSError; ValueError – an answer that is not JSON.
        except (OSError, ValueError) as e:
            logging.warning("GitHub %s failed: %s", what, e)
            return None


def notify(url: str, text: str):
    """Best-effort ntfy notification in the background; failures are only logged."""
    if not url:
        return

    def send():
        try:
            req = urllib.request.Request(url, data=text.encode(), method="POST",
                                         headers={"Title": "bapTV report", "User-Agent": "baptv-reports"})
            urllib.request.urlopen(req, timeout=10).close()
        except (OSError, ValueError) as e:
            logging.warning("notification failed: %s", e)
    threading.Thread(target=send, daemon=True).start()


class Store:
    def __init__(self, cfg: Config):
        self.dir = cfg.data_dir / "reports"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.retention_s = cfg.retention_days * 86400
        self.lock = threading.Lock()

    def save(self, record: dict) -> str:
        report_id = secrets.token_urlsafe(18)
        tmp = self.dir / f".{report_id}.tmp"
        tmp.write_text(json.dumps(record, ensure_ascii=False))
        tmp.replace(self.dir / f"{report_id}.json")
        return report_id

    def update(self, report_id: str, change=None, **fields):
        """Sets [fields]; [change] (record -> None) may modify the record under the same lock."""
        path = self.dir / f"{report_id}.json"
        with self.lock:
            record = json.loads(path.read_text())
            record.update(fields)
            if change:
                change(record)
            # Same as save(): a crash mid-write must not leave a truncated report.
            tmp = self.dir / f".{report_id}.tmp"
            tmp.write_text(json.dumps(record, ensure_ascii=False))
            tmp.replace(path)

    def load(self, report_id: str):
        if not ID_RE.match(report_id):
            return None
        path = self.dir / f"{report_id}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def list(self, limit: int = 500):
        """Newest first: id, receive time, summary and issue of each stored report."""
        def mtime(path):
            try:
                return path.stat().st_mtime
            except FileNotFoundError:  # pruned in the meantime
                return 0
        paths = sorted(self.dir.glob("*.json"), key=mtime, reverse=True)[:limit]
        result = []
        for path in paths:
            try:
                record = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            result.append({"id": path.stem, "received": record.get("received"),
                           "summary": record.get("summary", {}), "issue": record.get("issue"),
                           "contacts": sorted({f["email"] for f in record.get("followups", []) if f.get("email")}),
                           "followups": len(record.get("followups", []))})
        return result

    def prune(self, now: float = None):
        now = time.time() if now is None else now
        removed = 0
        for path in self.dir.glob("*.json"):
            try:
                age = now - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > self.retention_s:
                path.unlink(missing_ok=True)
                removed += 1
        if removed:
            logging.info("pruned %d old reports", removed)


def admin_page(reports: list) -> str:
    """Plain HTML list of stored reports for the admin (behind HTTP Basic auth)."""
    def esc(v):
        return html.escape(str(v if v is not None else ""))
    rows = []
    for r in reports:
        s = r["summary"]
        when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(r["received"])) if r.get("received") else ""
        issue = r.get("issue")
        issue_link = f'<a href="{esc(issue["url"])}">#{esc(issue["number"])}</a>' if issue else ""
        device = " ".join(x for x in (s.get("manufacturer"), s.get("model")) if x)
        rows.append(
            f'<tr><td>{esc(when)}</td><td><a href="/admin/reports/{esc(r["id"])}.txt">{esc(r["id"])}</a></td>'
            f'<td>{esc(s.get("reason", ""))}</td><td>{esc(device)}</td><td>{esc(s.get("appVersion", ""))}</td>'
            f'<td>{esc(s.get("android", ""))}</td><td>{esc(s.get("error", ""))}</td><td>{issue_link}</td>'
            # email_off: Cloudflare's marker to leave the addresses alone (second line of defence after no-transform).
            f'<td><!--email_off-->{esc(", ".join(r.get("contacts", [])))}<!--/email_off-->'
            f'{" (" + esc(r["followups"]) + ")" if r.get("followups") else ""}</td></tr>')
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>bapTV reports</title><style>body{font-family:sans-serif;margin:16px}table{border-collapse:collapse;width:100%}'
        'td,th{border-bottom:1px solid #ccc;padding:4px 8px;text-align:left;vertical-align:top;font-size:14px}'
        'td:nth-child(7){max-width:420px;word-break:break-word}@media (prefers-color-scheme:dark){body{background:#111;color:#ddd}a{color:#8ab4f8}}</style>'
        f'</head><body><h1>bapTV reports ({len(reports)})</h1><table><tr><th>Received (UTC)</th><th>Report</th><th>Reason</th>'
        '<th>Device</th><th>Version</th><th>Android</th><th>Error</th><th>Issue</th><th>Contact (notes)</th></tr>' + "".join(rows) + '</table></body></html>')


def report_text(report_id: str, record: dict) -> str:
    """Full report as plain text: summary header, then the diagnostics report from the app."""
    lines = [f"Report {report_id}"]
    if record.get("received"):
        lines.append("Received: " + time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(record["received"])))
    if record.get("issue"):
        lines.append(f"Issue: {record['issue'].get('url')}")
    lines += [f"{k}: {v}" for k, v in record.get("summary", {}).items()]
    for f in record.get("followups", []):
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(f.get("time", 0)))
        lines.append(f"\nFollow-up {when}" + (f" – email: {f['email']}" if f.get("email") else ""))
        if f.get("notes"):
            lines.append(f["notes"])
    return "\n".join(lines) + "\n\n" + record.get("report", "")


def clean_notes(text: str) -> str:
    """Drops control characters except newlines and tabs, normalizes line ends, limits the length."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text).strip()[:MAX_NOTES]


def followup_comment(notes: str, has_email: bool) -> str:
    """Issue comment with the user's notes as an indented code block: no Markdown, HTML or mentions."""
    parts = ["Follow-up from the person who sent the report (no GitHub account needed)."]
    if notes:
        parts.append("\n".join("    " + line for line in notes.split("\n")))
    if has_email:
        parts.append("The reporter left an email address; it is visible only to the maintainer.")
    return "\n\n".join(parts) + "\n"


TEXTS = {
    "en": {
        "title": "Add details to your bapTV report",
        "intro": "Your report has been received{issue}. You can add a description of the problem and an email address "
                 "– no account or login needed.",
        "issue": " (issue #{n} on GitHub)",
        "email": "Email address (optional)",
        "email_hint": "Only the bapTV developer sees it, to be able to reply to you. It is never published.",
        "notes": "What happened? (optional)",
        "notes_hint": "Your notes are added to the public issue on GitHub – please do not write personal data here.",
        "send": "Send",
        "follow": "Follow the issue on GitHub",
        "thanks_title": "Thank you!",
        "thanks": "Your details have been added to the report.",
        "add_more": "Add more",
        "empty": "Please enter an email address or a description.",
        "bad_email": "This email address does not look right.",
        "expired": "This link is no longer valid. You can write to bap@bonsaponsi.com instead.",
        "too_many": "Too many submissions. Please try again later or write to bap@bonsaponsi.com.",
    },
    "pl": {
        "title": "Uzupełnij raport bapTV",
        "intro": "Raport dotarł{issue}. Możesz opisać problem i podać adres e-mail – bez konta i logowania.",
        "issue": " (zgłoszenie #{n} na GitHubie)",
        "email": "Adres e-mail (opcjonalnie)",
        "email_hint": "Widzi go tylko autor bapTV, żeby móc odpowiedzieć. Nigdy nie jest publikowany.",
        "notes": "Co się stało? (opcjonalnie)",
        "notes_hint": "Opis trafi do publicznego zgłoszenia na GitHubie – nie wpisuj tu danych osobowych.",
        "send": "Wyślij",
        "follow": "Śledź zgłoszenie na GitHubie",
        "thanks_title": "Dziękujemy!",
        "thanks": "Uzupełnienie zostało dodane do raportu.",
        "add_more": "Dopisz coś jeszcze",
        "empty": "Podaj adres e-mail albo opis.",
        "bad_email": "Ten adres e-mail wygląda na niepoprawny.",
        "expired": "Ten link już nie działa. Możesz napisać na bap@bonsaponsi.com.",
        "too_many": "Za dużo wysłanych formularzy. Spróbuj później albo napisz na bap@bonsaponsi.com.",
    },
}


def pick_language(accept_language: str) -> str:
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in TEXTS:
            return code
    return "en"


def page(lang: str, title: str, content: str) -> str:
    return (
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
        f'<title>{html.escape(title)}</title><style>'
        ':root{--bg:#f6f6f4;--fg:#1d1d1b;--muted:#5d5d58;--card:#fff;--line:#d6d6d0;--accent:#1f6f5c;--err:#b3261e}'
        '@media (prefers-color-scheme:dark){:root{--bg:#121211;--fg:#e8e8e4;--muted:#a3a39c;--card:#1d1d1b;'
        '--line:#3a3a36;--accent:#5fc3a6;--err:#f2b8b5}}'
        'body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}'
        'main{max-width:560px;margin:0 auto;padding:24px 16px}h1{font-size:1.4em;margin:0 0 8px}'
        'p{margin:0 0 16px}.hint{color:var(--muted);font-size:.9em;margin:4px 0 16px}.err{color:var(--err);font-weight:600}'
        'label{display:block;font-weight:600;margin-top:8px}'
        'input,textarea{box-sizing:border-box;width:100%;font:inherit;padding:10px;border:1px solid var(--line);'
        'border-radius:8px;background:var(--card);color:var(--fg)}textarea{min-height:160px;resize:vertical}'
        'button{font:inherit;font-weight:600;padding:10px 24px;border:0;border-radius:8px;background:var(--accent);'
        'color:var(--bg);cursor:pointer}a{color:var(--accent)}'
        f'</style></head><body><main>{content}</main></body></html>')


class App:
    def __init__(self, cfg: Config, github=None):
        self.cfg = cfg
        self.store = Store(cfg)
        self.github = github or GitHub(cfg)
        self.per_ip = RateLimiter(cfg.per_ip_per_hour, 3600)
        self.issues = RateLimiter(cfg.issues_per_day, 86400)
        self.followup_ip = RateLimiter(cfg.followups_per_ip_hour, 3600)

    def submit(self, raw: bytes, encoding: str, client_ip: str):
        """Returns (status, response dict)."""
        if not self.per_ip.allow(client_ip):
            return 429, {"error": "too many reports, try again later"}
        try:
            parsed = parse_report(raw, encoding)
        except ValidationError as e:
            return 400, {"error": str(e)}
        form_key = secrets.token_urlsafe(18)
        record = {"received": int(time.time()), "summary": parsed["summary"], "report": parsed["report"],
                  "formKey": form_key}
        report_id = self.store.save(record)
        logging.info("report %s: %s", report_id, parsed["summary"].get("reason", "user"))
        # Relative to the report URL; the app resolves it (no public host name to configure here).
        response = {"id": report_id, "form": f"/r/{report_id}?k={form_key}"}
        if self.issues.allow("global"):
            issue = self.github.create_issue(issue_title(parsed["summary"]), issue_body(report_id, parsed["summary"]))
            if issue:
                self.store.update(report_id, issue=issue)
                response["issue"] = issue
        return 201, response

    def _form_record(self, report_id: str, key: str):
        """The report if [key] opens its follow-up form and the link has not expired, else None."""
        record = self.store.load(report_id)
        if not record or not record.get("formKey") or not hmac.compare_digest(key or "", record["formKey"]):
            return None
        if time.time() - record.get("received", 0) > self.cfg.followup_days * 86400:
            return None
        return record

    def _form(self, t, report_id, key, record, email="", notes="", error=""):
        issue = record.get("issue")
        intro = t["intro"].format(issue=t["issue"].format(n=issue["number"]) if issue else "")
        esc = html.escape
        follow = f'<p><a href="{esc(issue["url"])}" rel="noreferrer">{esc(t["follow"])}</a></p>' if issue else ""
        return page(t["lang"], t["title"],
            f'<h1>{esc(t["title"])}</h1><p>{esc(intro)}</p>'
            + (f'<p class="err">{esc(error)}</p>' if error else "")
            + f'<form method="post" action="/r/{esc(report_id)}">'
            f'<input type="hidden" name="k" value="{esc(key)}">'
            f'<label for="email">{esc(t["email"])}</label>'
            f'<!--email_off--><input id="email" name="email" type="email" maxlength="254" autocomplete="email" value="{esc(email)}"><!--/email_off-->'
            f'<p class="hint">{esc(t["email_hint"])}</p>'
            f'<label for="notes">{esc(t["notes"])}</label>'
            f'<textarea id="notes" name="notes" maxlength="{MAX_NOTES}">{esc(notes)}</textarea>'
            f'<p class="hint">{esc(t["notes_hint"])}</p>'
            f'<button type="submit">{esc(t["send"])}</button></form>' + follow)

    def _texts(self, lang):
        return dict(TEXTS[lang], lang=lang)

    def followup_form(self, report_id: str, key: str, lang: str):
        """GET /r/<id>?k=<key>: returns (status, html)."""
        t = self._texts(lang)
        record = self._form_record(report_id, key)
        if not record:
            return 404, page(lang, t["title"], f'<h1>{html.escape(t["title"])}</h1><p>{html.escape(t["expired"])}</p>')
        return 200, self._form(t, report_id, key, record)

    def followup(self, report_id: str, raw: bytes, client_ip: str, lang: str):
        """POST /r/<id> (form-encoded k, email, notes): returns (status, html)."""
        t = self._texts(lang)
        fields = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), max_num_fields=10)
        key = fields.get("k", [""])[0]
        email = fields.get("email", [""])[0].strip()[:254]
        notes = clean_notes(fields.get("notes", [""])[0])
        record = self._form_record(report_id, key)
        if not record:
            return 404, page(lang, t["title"], f'<h1>{html.escape(t["title"])}</h1><p>{html.escape(t["expired"])}</p>')
        if len(record.get("followups", [])) >= self.cfg.followups_per_report or not self.followup_ip.allow(client_ip):
            return 429, self._form(t, report_id, key, record, email, notes, t["too_many"])
        if not email and not notes:
            return 400, self._form(t, report_id, key, record, email, notes, t["empty"])
        if email and not EMAIL_RE.match(email):
            return 400, self._form(t, report_id, key, record, email, notes, t["bad_email"])
        entry = {"time": int(time.time()), "email": email, "notes": notes}
        try:
            self.store.update(report_id, change=lambda r: r.setdefault("followups", []).append(entry))
        except FileNotFoundError:  # pruned in the meantime
            return 404, page(lang, t["title"], f'<h1>{html.escape(t["title"])}</h1><p>{html.escape(t["expired"])}</p>')
        logging.info("report %s: follow-up (%s%s)", report_id, "email" if email else "no email", ", notes" if notes else "")
        issue = record.get("issue")
        if issue:
            self.github.add_comment(issue["number"], followup_comment(notes, bool(email)))
        notify(self.cfg.notify_url, f"Follow-up to report {report_id}"
               + (f" (issue #{issue['number']})" if issue else "")
               + (": contact left" if email else "") + (", notes" if notes else ""))
        esc = html.escape
        return 200, page(lang, t["thanks_title"],
            f'<h1>{esc(t["thanks_title"])}</h1><p>{esc(t["thanks"])}</p>'
            f'<p><a href="/r/{esc(report_id)}?k={esc(key)}">{esc(t["add_more"])}</a></p>'
            + (f'<p><a href="{esc(issue["url"])}" rel="noreferrer">{esc(t["follow"])}</a></p>' if issue else ""))

    def check_admin(self, header: str) -> bool:
        if not self.cfg.admin_password or not header or not header.startswith("Basic "):
            return False
        try:
            _, _, password = base64.b64decode(header[6:]).decode().partition(":")
        except (ValueError, UnicodeDecodeError):
            return False
        return hmac.compare_digest(password, self.cfg.admin_password)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "baptv-reports"
        sys_version = ""
        # Socket timeout: a client that stops sending must not hold a thread forever.
        timeout = 30

        def log_message(self, fmt, *args):
            # The follow-up key is a secret: keep it out of the log.
            logging.info("%s %s", self.client_ip(), re.sub(r"([?&]k=)[^&\s\"]+", r"\1…", fmt % args))

        def client_ip(self):
            if app.cfg.trust_proxy:
                forwarded = self.headers.get("X-Forwarded-For", "")
                if forwarded:
                    return forwarded.split(",")[-1].strip()
            return self.client_address[0]

        def send_json(self, status, obj, extra=None):
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            # no-transform: a CDN in front (Cloudflare) must not rewrite pages – its email obfuscation
            # needs a script that our CSP blocks, so admin and form pages would show "[email protected]".
            self.send_header("Cache-Control", "no-store, no-transform")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def send_text(self, status, text, content_type):
            data = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            # no-transform: a CDN in front (Cloudflare) must not rewrite pages – its email obfuscation
            # needs a script that our CSP blocks, so admin and form pages would show "[email protected]".
            self.send_header("Cache-Control", "no-store, no-transform")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
            # The follow-up URL carries its key: never leak it to linked sites.
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def lang(self):
            return pick_language(self.headers.get("Accept-Language", ""))

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path.startswith("/r/"):
                key = urllib.parse.parse_qs(query).get("k", [""])[0]
                status, text = app.followup_form(path[3:], key, self.lang())
                return self.send_text(status, text, "text/html; charset=utf-8")
            if path == "/healthz":
                return self.send_json(200, {"ok": True, "github": bool(app.github.token() and app.cfg.github_repo)})
            admin_paths = ("/admin", "/v1/reports")
            if not any(path == p or path.startswith(p + "/") for p in admin_paths):
                return self.send_json(404, {"error": "not found"})
            if not app.check_admin(self.headers.get("Authorization", "")):
                return self.send_json(401, {"error": "authentication required"},
                                      {"WWW-Authenticate": 'Basic realm="baptv-reports"'})
            if path in ("/admin", "/admin/"):
                return self.send_text(200, admin_page(app.store.list()), "text/html; charset=utf-8")
            if path == "/v1/reports":
                return self.send_json(200, {"reports": app.store.list()})
            report_id = path.rsplit("/", 1)[-1]
            as_text = path.startswith("/admin/reports/") and report_id.endswith(".txt")
            report_id = report_id[:-4] if as_text else report_id
            record = app.store.load(report_id)
            if not record:
                return self.send_json(404, {"error": "not found"})
            if as_text:
                return self.send_text(200, report_text(report_id, record), "text/plain; charset=utf-8")
            self.send_json(200, record)

        def do_POST(self):
            if self.path.startswith("/r/"):
                try:
                    length = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    length = -1
                if not 0 <= length <= MAX_FORM_BODY:
                    return self.send_json(413, {"error": "form too large"})
                status, text = app.followup(self.path[3:].split("?", 1)[0], self.rfile.read(length),
                                            self.client_ip(), self.lang())
                return self.send_text(status, text, "text/html; charset=utf-8")
            if self.path != "/v1/report":
                return self.send_json(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                length = -1
            if length < 0:
                return self.send_json(411, {"error": "Content-Length required"})
            if length > app.cfg.max_body:
                return self.send_json(413, {"error": "report too large"})
            raw = self.rfile.read(length)
            status, body = app.submit(raw, self.headers.get("Content-Encoding", ""), self.client_ip())
            self.send_json(status, body)

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config()
    app = App(cfg)
    if not GitHub(cfg).token():
        logging.warning("no GitHub token yet – reports are stored but no issues are opened")
    if not cfg.admin_password:
        logging.warning("no admin password – stored reports cannot be read over HTTP")

    def prune_loop():
        while True:
            try:
                app.store.prune()
            except Exception:  # one failed pass must not stop pruning for good
                logging.exception("pruning failed")
            time.sleep(86400)

    threading.Thread(target=prune_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", cfg.port), make_handler(app))
    logging.info("listening on :%d, repo %s", cfg.port, cfg.github_repo or "-")
    server.serve_forever()


if __name__ == "__main__":
    main()
