from base64 import b64encode
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from oss_sweep.alerts import AlertStore
from oss_sweep.inbox import write_inbox


class _Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags = []
        self.parts = {}
        self.capture = None
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag in {"script", "style"}:
            self.capture = tag

    def handle_endtag(self, tag):
        if tag == self.capture:
            self.capture = None

    def handle_data(self, data):
        if self.capture:
            self.parts[self.capture] = data

    def attrs(self, tag):
        return [attrs for name, attrs in self.tags if name == tag]


class InboxTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        self.destination = self.state / "reports" / "inbox.html"

    def render(self, **summary):
        write_inbox(self.state, self.destination, summary)
        return self.destination.read_text(encoding="utf-8")

    def test_active_pull_requests_group_by_priority(self):
        store = AlertStore(self.state)
        pr1 = "https://github.com/Someone/Example/pull/1"
        pr2 = "https://github.com/Someone/Example/pull/2"
        store.record(
            "github:account:someone/example#1:changes", "Review", url=pr1 + "/files"
        )
        store.record(
            "github:account:someone/example#1:ci", "Tests", url=pr1 + "/checks"
        )
        store.record(
            "github:account:someone/example#2:ci", "Tests", url=pr2 + "/checks"
        )
        store.record(
            "github:account:someone/example#3:discussion",
            "Old alert",
            url="https://github.com/Someone/Example/pull/3",
        )
        store.resolve("github:account:someone/example#3:discussion")
        html = self.render(
            checked=4200,
            complete=True,
            errors=["sensitive error body"],
            timestamp="2026-12-14T12:00:00+02:00",
        )
        page = _Page(html)
        self.assertEqual(
            [entry["aria-labelledby"] for entry in page.attrs("section")],
            ["maintainer-heading", "checks-heading"],
        )
        self.assertEqual(
            [entry["data-types"] for entry in page.attrs("article")],
            ["changes ci", "ci"],
        )
        self.assertEqual(
            [entry["href"] for entry in page.attrs("a")],
            [pr1, pr1 + "/files", pr1 + "/checks", pr2, pr2 + "/checks"],
        )
        self.assertEqual(page.attrs("time")[0]["datetime"], "2026-12-14T10:00:00+00:00")
        self.assertIn("<dd>4,200</dd>", html)
        self.assertIn("<dd>Complete</dd>", html)
        self.assertIn("<dd>1</dd>", html)
        self.assertNotIn("sensitive error body", html)
        self.assertNotIn("/pull/3", html)

    def test_rejects_unverified_links_and_omits_untrusted_text(self):
        bogus = [
            "javascript:alert(1)",
            "https://github.com.evil.example/owner/repo/pull/1",
            "https://github.com@evil.example/owner/repo/pull/2",
            "https://other.example/owner/repo/pull/3",
            "https://github.com/owner/other/pull/4",
            "https://github.com/owner/repo/pull/5?next=evil",
            "https://github.com/owner/repo/pull/6/files",
            "https://github.com/owner/repo/pull/32",
        ]
        store = AlertStore(self.state)
        for index, url in enumerate(bogus, start=1):
            store.record(
                f"github:reader:owner/repo#{index}:discussion", "Invalid", url=url
            )
        valid = "https://github.com/owner/repo/pull/10"
        injected = '</script><img src="https://evil.example/leak">'
        store.record("github:reader:owner/repo#10:discussion", injected, url=valid)
        store.record("worker:failure", injected)
        html = self.render(
            checked=injected, complete=injected, errors=[injected], timestamp=injected
        )
        page = _Page(html)
        self.assertEqual({entry["href"] for entry in page.attrs("a")}, {valid})
        self.assertEqual(page.attrs("img"), [])
        self.assertNotIn("evil.example", html)
        self.assertIn("Worker alerts (1)", html)

    def test_empty_page_has_hashed_local_assets_and_accessible_status(self):
        html = self.render()
        page = _Page(html)
        self.assertIn("no active pull request alerts", html)
        self.assertEqual(page.attrs("article"), [])
        self.assertEqual(page.attrs("script"), [{}])
        self.assertEqual(page.attrs("style"), [{}])
        self.assertEqual(page.attrs("link"), [])
        metas = page.attrs("meta")
        self.assertIn({"name": "referrer", "content": "no-referrer"}, metas)
        policy = next(meta["content"] for meta in metas if "http-equiv" in meta)
        self.assertIn("default-src 'none'", policy)
        for tag, directive in (("style", "style-src"), ("script", "script-src")):
            digest = b64encode(sha256(page.parts[tag].encode("utf-8")).digest()).decode(
                "ascii"
            )
            self.assertIn(f"{directive} 'sha256-{digest}'", policy)
        self.assertTrue(any(item.get("role") == "status" for item in page.attrs("p")))

    def test_export_preserves_thousands_of_active_pull_requests(self):
        alerts = [
            {
                "key": f"github:reader:owner/repo#{number}:ci",
                "url": f"https://github.com/owner/repo/pull/{number}/checks",
            }
            for number in range(1, 4301)
        ]
        with patch.object(AlertStore, "list", return_value=alerts) as list_alerts:
            page = _Page(self.render(checked=4300, complete=False))
        list_alerts.assert_called_once_with(active_only=True)
        self.assertEqual(len(page.attrs("article")), 4300)
        self.assertEqual(len(page.attrs("select")), 1)
        self.assertEqual(len(page.attrs("button")), 2)
