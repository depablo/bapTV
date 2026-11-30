import gzip
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import reports  # noqa: E402


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.comments = []

    def create_issue(self, title, body):
        self.calls.append((title, body))
        return {"number": len(self.calls), "url": f"https://github.com/x/y/issues/{len(self.calls)}"}

    def add_comment(self, number, body):
        self.comments.append((number, body))
        return True


def body(**summary):
    summary.setdefault("appVersion", "1.0.0")
    return json.dumps({"summary": summary, "report": "full log\nPRIVATE-CHANNEL-DATA"}).encode()


class ReportsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {"DATA_DIR": self.tmp.name, "RATE_PER_IP_HOUR": "2", "MAX_ISSUES_PER_DAY": "1",
               "GITHUB_TOKEN_FILE": "/nonexistent", "ADMIN_PASSWORD_FILE": "/nonexistent"}
        self.github = FakeGitHub()
        self.app = reports.App(reports.Config(env), github=self.github)

    def tearDown(self):
        self.tmp.cleanup()

    def test_stores_report_and_opens_issue_without_full_report(self):
        status, resp = self.app.submit(body(model="X1", reason="scan_failed", error="no tuner <b>"), "", "1.2.3.4")
        self.assertEqual(201, status)
        self.assertEqual(1, resp["issue"]["number"])
        stored = self.app.store.load(resp["id"])
        self.assertIn("PRIVATE-CHANNEL-DATA", stored["report"])
        title, issue = self.github.calls[0]
        self.assertTrue(title.startswith("[report] scan failed – X1"), title)
        self.assertNotIn("PRIVATE-CHANNEL-DATA", issue)
        self.assertNotIn("<b>", issue)

    def test_response_keeps_the_fields_older_apps_read(self):
        # Apps before the follow-up form read only "id" and "issue" {"number", "url"}; "form" is an addition.
        status, resp = self.app.submit(body(), "", "1.2.3.4")
        self.assertEqual(201, status)
        self.assertEqual({"id", "issue", "form"}, set(resp))
        self.assertEqual({"number", "url"}, set(resp["issue"]))
        self.assertTrue(resp["issue"]["url"].startswith("https://"))

    def test_reports_stored_before_the_form_have_no_form(self):
        _, resp = self.app.submit(body(), "", "1.2.3.4")
        self.app.store.update(resp["id"], change=lambda r: r.pop("formKey"))
        self.assertEqual(404, self.app.followup_form(resp["id"], "", "en")[0])

    def test_gzip_body(self):
        status, _ = self.app.submit(gzip.compress(body()), "gzip", "1.2.3.4")
        self.assertEqual(201, status)

    def test_rejects_invalid_bodies(self):
        self.assertEqual(400, self.app.submit(b"not json", "", "a")[0])
        self.assertEqual(400, self.app.submit(json.dumps({"summary": {}}).encode(), "", "b")[0])
        self.assertEqual(400, self.app.submit(b"\x1f\x8bxx", "gzip", "c")[0])

    def test_rate_limits(self):
        self.assertEqual(201, self.app.submit(body(), "", "ip")[0])
        self.assertEqual(201, self.app.submit(body(), "", "ip")[0])
        self.assertEqual(429, self.app.submit(body(), "", "ip")[0])
        # Daily issue cap is 1: the second report is stored without an issue.
        self.assertEqual(1, len(self.github.calls))

    def test_mentions_and_unknown_reason_are_neutralized(self):
        parsed = reports.parse_report(body(reason="hack", model="@depablo"))
        self.assertEqual("other", parsed["summary"]["reason"])
        self.assertNotIn("@depablo", reports.issue_body("id", parsed["summary"]))

    def test_gzip_bomb_rejected(self):
        bomb = gzip.compress(b"0" * (reports.MAX_DECOMPRESSED + 10))
        self.assertEqual(400, self.app.submit(bomb, "gzip", "d")[0])

    def test_admin_list_and_text(self):
        _, first = self.app.submit(body(model="A1", error="<script>x</script>"), "", "ip1")
        _, second = self.app.submit(body(model="B2"), "", "ip2")
        listed = self.app.store.list()
        self.assertEqual({first["id"], second["id"]}, {r["id"] for r in listed})
        page = reports.admin_page(listed)
        self.assertIn(f'/admin/reports/{first["id"]}.txt', page)
        self.assertNotIn("<script>", page)
        text = reports.report_text(first["id"], self.app.store.load(first["id"]))
        self.assertIn("model: A1", text)
        self.assertIn("PRIVATE-CHANNEL-DATA", text)

    def test_load_rejects_path_traversal(self):
        self.assertIsNone(self.app.store.load("../../etc/passwd"))

    def test_admin_auth(self):
        self.app.cfg.admin_password = "secret"
        import base64
        good = "Basic " + base64.b64encode(b"admin:secret").decode()
        bad = "Basic " + base64.b64encode(b"admin:wrong").decode()
        self.assertTrue(self.app.check_admin(good))
        self.assertFalse(self.app.check_admin(bad))
        self.assertFalse(self.app.check_admin(""))

    def test_issue_network_errors_do_not_fail_the_report(self):
        cfg = reports.Config({"DATA_DIR": self.tmp.name, "GITHUB_REPO": "x/y", "GITHUB_TOKEN_FILE": __file__,
                              "ADMIN_PASSWORD_FILE": "/nonexistent"})
        github = reports.GitHub(cfg)
        original = reports.urllib.request.urlopen
        for error in (TimeoutError("timed out"), ConnectionResetError("reset")):
            def fail(*args, **kwargs):
                raise error
            reports.urllib.request.urlopen = fail
            try:
                self.assertIsNone(github.create_issue("t", "b"))
            finally:
                reports.urllib.request.urlopen = original

    def test_issue_bad_answers_do_not_fail_the_report(self):
        cfg = reports.Config({"DATA_DIR": self.tmp.name, "GITHUB_REPO": "x/y", "GITHUB_TOKEN_FILE": __file__,
                              "ADMIN_PASSWORD_FILE": "/nonexistent"})
        github = reports.GitHub(cfg)
        original = reports.urllib.request.urlopen

        class Unreadable(io.BytesIO):
            def read(self, *args):
                raise ConnectionResetError("reset")

        class Answer(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def http_error(*args, **kwargs):
            raise urllib.error.HTTPError("u", 502, "Bad Gateway", {}, Unreadable())

        def not_an_object(*args, **kwargs):
            return Answer(b"[1, 2]")

        for fake in (http_error, not_an_object):
            reports.urllib.request.urlopen = fake
            try:
                self.assertIsNone(github.create_issue("t", "b"))
            finally:
                reports.urllib.request.urlopen = original

    def test_update_and_list_survive_concurrent_prune(self):
        status, resp = self.app.submit(body(model="X1"), "", "1.2.3.4")
        self.app.store.update(resp["id"], issue={"number": 7, "url": "u"})
        self.assertEqual(7, self.app.store.load(resp["id"])["issue"]["number"])
        self.assertEqual([], list(Path(self.tmp.name, "reports").glob(".*.tmp")))
        original = Path.stat
        def vanished(path, *args, **kwargs):
            if path.suffix == ".json":
                raise FileNotFoundError(path)
            return original(path, *args, **kwargs)
        Path.stat = vanished
        try:
            self.app.store.list()
            self.app.store.prune()
        finally:
            Path.stat = original


class FollowupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {"DATA_DIR": self.tmp.name, "MAX_FOLLOWUPS_PER_REPORT": "2", "FOLLOWUP_RATE_PER_IP_HOUR": "50",
               "GITHUB_TOKEN_FILE": "/nonexistent", "ADMIN_PASSWORD_FILE": "/nonexistent"}
        self.github = FakeGitHub()
        self.app = reports.App(reports.Config(env), github=self.github)
        status, resp = self.app.submit(body(model="X1"), "", "1.2.3.4")
        self.id = resp["id"]
        self.form = resp["form"]
        self.key = self.form.split("k=", 1)[1]

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, key=None, ip="5.6.7.8", lang="pl", **fields):
        fields["k"] = self.key if key is None else key
        return self.app.followup(self.id, reports.urllib.parse.urlencode(fields).encode(), ip, lang)

    def test_submit_returns_relative_form_link(self):
        self.assertEqual(f"/r/{self.id}?k={self.key}", self.form)
        status, text = self.app.followup_form(self.id, self.key, "pl")
        self.assertEqual(200, status)
        self.assertIn("zgłoszenie #1", text)
        self.assertIn('name="email"', text)

    def test_wrong_key_or_expired_link(self):
        self.assertEqual(404, self.app.followup_form(self.id, "wrong", "en")[0])
        self.assertEqual(404, self.app.followup_form("../../etc/passwd", self.key, "en")[0])
        self.assertEqual(404, self.post(key="wrong", notes="x")[0])
        self.app.store.update(self.id, received=0)
        self.assertEqual(404, self.app.followup_form(self.id, self.key, "en")[0])

    def test_email_stays_private_notes_go_to_issue(self):
        status, text = self.post(email="jan@example.com", notes="Brak dźwięku\n@depablo <b>x</b>")
        self.assertEqual(200, status, text)
        stored = self.app.store.load(self.id)
        self.assertEqual("jan@example.com", stored["followups"][0]["email"])
        number, comment = self.github.comments[0]
        self.assertEqual(1, number)
        self.assertNotIn("jan@example.com", comment)
        self.assertIn("    Brak dźwięku", comment)
        self.assertIn("    @depablo <b>x</b>", comment)  # inside a code block: no mention, no HTML
        self.assertIn("left an email address", comment)
        listed = self.app.store.list()[0]
        self.assertEqual(["jan@example.com"], listed["contacts"])
        self.assertIn("<!--email_off-->jan@example.com<!--/email_off-->", reports.admin_page([listed]))
        self.assertIn("email: jan@example.com", reports.report_text(self.id, stored))
        self.assertNotIn("formKey", reports.admin_page([listed]))

    def test_validation_and_limits(self):
        self.assertEqual(400, self.post()[0])
        status, text = self.post(email="not-an-email", notes="x")
        self.assertEqual(400, status)
        self.assertIn("not-an-email", text)  # the form keeps what was typed
        self.assertEqual(200, self.post(email="a@b.pl")[0])
        self.assertEqual(200, self.post(notes="more")[0])
        self.assertEqual(429, self.post(notes="third")[0])
        self.assertEqual(2, len(self.github.comments))

    def test_form_escapes_values(self):
        status, text = self.post(email='"><script>', notes="</textarea><script>")
        self.assertEqual(400, status)
        self.assertNotIn("<script>", text)

    def test_language(self):
        self.assertEqual("pl", reports.pick_language("pl-PL,pl;q=0.9,en;q=0.8"))
        self.assertEqual("en", reports.pick_language("de-DE,de"))
        self.assertEqual("en", reports.pick_language(""))


if __name__ == "__main__":
    unittest.main()
