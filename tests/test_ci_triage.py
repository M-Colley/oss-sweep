import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from oss_sweep import ci_triage
from oss_sweep.cli import main
from oss_sweep.github import GitHubError

HEAD = "a" * 40
BASE_SHA = "b" * 40
REPO = "o/r"
PATCH = "@@ -1,3 +1,4 @@\n ctx\n+new\n ctx\n-old\n@@ -20,2 +21,3 @@\n a\n+b\n+c\n\\ No newline at end of file"


def run(name, conclusion="failure", id_=1, status="completed", slug="github-actions"):
    return {"id": id_, "name": name, "status": status, "conclusion": conclusion,
            "html_url": f"https://example.test/{id_}", "app": {"slug": slug}}


def note(path, start, end=None, level="failure", message="m"):
    return {"path": path, "start_line": start, "end_line": end or start, "annotation_level": level, "message": message}


class FakeGitHub:
    """Serves canned API responses and records calls. Honors per_page and page."""

    def __init__(self, files=None, head_runs=(), base_runs=(), head_statuses=(), base_statuses=(), annotations=None, history=None):
        self.calls = []
        self.files = files if files is not None else [{"filename": "a.py", "patch": PATCH}]
        self.head_runs, self.base_runs = list(head_runs), list(base_runs)
        self.head_statuses, self.base_statuses = list(head_statuses), list(base_statuses)
        self.annotations = annotations or {}
        # Base commits, newest first: (sha, check runs, statuses).
        self.history = history or [(BASE_SHA, self.base_runs, self.base_statuses)]

    @staticmethod
    def _page(items, params):
        size, page = params["per_page"], params["page"]
        return items[(page - 1) * size: page * size]

    def __call__(self, path, params):
        self.calls.append((path, dict(params)))
        if path == f"repos/{REPO}/pulls/7":
            return {"html_url": f"https://github.com/{REPO}/pull/7", "head": {"sha": HEAD}, "base": {"ref": "main"}}
        if path == f"repos/{REPO}/pulls/7/files":
            return self._page(self.files, params)
        if path == f"repos/{REPO}/commits":
            assert params == {"sha": "main", "per_page": 5}, params
            return [{"sha": sha} for sha, _, _ in self.history]
        for ref, runs, statuses in [(HEAD, self.head_runs, self.head_statuses)] + [(sha, r, st) for sha, r, st in self.history]:
            if path == f"repos/{REPO}/commits/{ref}/check-runs":
                return {"check_runs": self._page(runs, params)}
            if path == f"repos/{REPO}/commits/{ref}/status":
                return {"statuses": self._page(statuses, params)}
        if path.endswith("/annotations"):
            return self._page(self.annotations.get(int(path.split("/")[-2]), []), params)
        raise AssertionError(path)


def report(fake):
    return ci_triage.triage([f"{REPO}#7"], fake)["reports"][0]


class ReferenceTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(ci_triage.parse_pr_reference("o/r#7"), ("o/r", 7))
        self.assertEqual(ci_triage.parse_pr_reference("https://github.com/o/r.js/pull/12/"), ("o/r.js", 12))

    def test_invalid(self):
        for bad in ("o/r", "o/r#0", "o/r#-1", "o/r#x", "http://github.com/o/r/pull/1", "https://gitlab.com/o/r/pull/1",
                    "https://github.com/o/r/issues/1", "../r#1", "o/r#1 extra", "", None, 5):
            with self.assertRaises(ValueError, msg=bad):
                ci_triage.parse_pr_reference(bad)


class HunkTests(unittest.TestCase):
    def test_multiple_hunks_deletions_context_and_marker(self):
        self.assertEqual(ci_triage.added_lines(PATCH), {2, 22, 23})

    def test_new_file(self):
        self.assertEqual(ci_triage.added_lines("@@ -0,0 +1,3 @@\n+a\n+b\n+c"), {1, 2, 3})

    def test_hunk_without_counts(self):
        self.assertEqual(ci_triage.added_lines("@@ -1 +1 @@\n-a\n+b"), {1})

    def test_marker_after_deletion_does_not_advance(self):
        self.assertEqual(ci_triage.added_lines("@@ -1,2 +1,2 @@\n-a\n\\ No newline at end of file\n+b\n c"), {1})


class ClassifyTests(unittest.TestCase):
    changed, unknown = {"a.py": {2, 22, 23}}, {"bin.png"}

    def classify(self, annotation):
        return ci_triage.classify_annotation(annotation, self.changed, self.unknown)

    def test_classes(self):
        self.assertEqual(self.classify(note("a.py", 2)), "added")
        self.assertEqual(self.classify(note("a.py", 3)), "unchanged")
        self.assertEqual(self.classify(note("other.py", 2)), "outside")
        self.assertEqual(self.classify(note("", 2)), "generic")
        self.assertEqual(self.classify(note(".github", 800)), "generic")
        self.assertEqual(self.classify(note("a.py", 2, level="notice")), "notice")
        self.assertEqual(self.classify(note("bin.png", 1)), "unknown")

    def test_range_overlap(self):
        self.assertEqual(self.classify(note("a.py", 20, 22)), "added")
        self.assertEqual(self.classify(note("a.py", 1, 5)), "added")
        self.assertEqual(self.classify(note("a.py", 3, 21)), "unchanged")

    def test_missing_line_is_unknown(self):
        self.assertEqual(self.classify({"path": "a.py"}), "unknown")


class VerdictTests(unittest.TestCase):
    def one(self, fake):
        result = report(fake)
        self.assertEqual(len(result["failing"]), 1)
        return result["failing"][0]

    def test_added_lines_wins_over_base_failure(self):
        fake = FakeGitHub(head_runs=[run("lint")], base_runs=[run("lint")], annotations={1: [note("a.py", 2)]})
        item = self.one(fake)
        self.assertEqual(item["verdict"], "added_lines")
        self.assertEqual(item["examples"], [{"path": "a.py", "line": 2, "message": "m"}])

    def test_also_fails_on_base(self):
        fake = FakeGitHub(head_runs=[run("test", "timed_out")], base_runs=[run("test")])
        item = self.one(fake)
        self.assertEqual((item["verdict"], item["base_conclusion"], item["base_match"], item["base_commit"]),
                         ("also_fails_on_base", "failure", "exact", BASE_SHA))

    def test_unchanged_lines_only(self):
        fake = FakeGitHub(head_runs=[run("lint")], base_runs=[run("lint", "success")],
                          annotations={1: [note("a.py", 3, level="warning"), note("elsewhere.py", 1, level="warning"),
                                           note(".github", 900), note("a.py", 2, level="notice")]})
        item = self.one(fake)
        self.assertEqual(item["verdict"], "unchanged_lines_only")
        self.assertEqual(item["annotations"], {"added": 0, "unchanged": 1, "outside": 1, "unknown": 0, "generic": 1, "notice": 1})

    def test_failure_level_on_unchanged_lines_falls_through(self):
        fake = FakeGitHub(head_runs=[run("test")], base_runs=[run("test", "success")], annotations={1: [note("a.py", 3)]})
        self.assertEqual(self.one(fake)["verdict"], "only_on_pr")
        self.assertEqual(self.one(FakeGitHub(head_runs=[run("test")], annotations={1: [note("a.py", 3)]}))["verdict"], "no_baseline")

    def test_only_outside_warnings_is_not_unchanged(self):
        fake = FakeGitHub(head_runs=[run("lint")], annotations={1: [note("elsewhere.py", 1, level="warning")]})
        self.assertEqual(self.one(fake)["verdict"], "no_baseline")

    def test_generic_and_notice_are_never_evidence(self):
        fake = FakeGitHub(head_runs=[run("t")], base_runs=[run("t", "success")],
                          annotations={1: [note(".github", 5), note("a.py", 2, level="notice")]})
        item = self.one(fake)
        self.assertEqual(item["verdict"], "only_on_pr")
        self.assertEqual(item["examples"], [])

    def test_unknown_annotation_blocks_unchanged(self):
        fake = FakeGitHub(files=[{"filename": "big.py"}], head_runs=[run("lint")], annotations={1: [note("big.py", 3)]})
        self.assertEqual(self.one(fake)["verdict"], "no_baseline")

    def test_only_on_pr(self):
        fake = FakeGitHub(head_runs=[run("test")], base_runs=[run("test", "success")])
        self.assertEqual(self.one(fake)["verdict"], "only_on_pr")

    def test_no_baseline(self):
        fake = FakeGitHub(head_runs=[run("test")], base_runs=[run("test", None, status="in_progress")])
        item = self.one(fake)
        self.assertEqual((item["verdict"], item["base_conclusion"], item["base_match"]), ("no_baseline", None, None))

    def test_statuses(self):
        fake = FakeGitHub(
            head_statuses=[{"context": "ci/a", "state": "failure", "target_url": "u"},
                           {"context": "ci/b", "state": "error"},
                           {"context": "ci/c", "state": "error"},
                           {"context": "ci/ok", "state": "success"}],
            base_statuses=[{"context": "ci/a", "state": "error"}, {"context": "ci/b", "state": "success"}])
        verdicts = {item["name"]: item["verdict"] for item in report(fake)["failing"]}
        self.assertEqual(verdicts, {"ci/a": "also_fails_on_base", "ci/b": "only_on_pr", "ci/c": "no_baseline"})

    def test_workflow_fails_on_base(self):
        fake = FakeGitHub(head_runs=[run("CI / lint")], base_runs=[run("CI / build")])
        item = self.one(fake)
        self.assertEqual((item["verdict"], item["base_match"]), ("workflow_fails_on_base", "workflow"))

    def test_workflow_pass_is_no_baseline(self):
        fake = FakeGitHub(head_runs=[run("CI / lint")], base_runs=[run("CI / build", "success")])
        self.assertEqual(self.one(fake)["verdict"], "no_baseline")

    def test_workflow_match_needs_separator(self):
        fake = FakeGitHub(head_runs=[run("lint")], base_runs=[run("lint-other")])
        self.assertEqual(self.one(fake)["base_match"], None)

    def test_pending_and_summary_and_shape(self):
        fake = FakeGitHub(head_runs=[run("t", id_=1), run("p", None, id_=2, status="queued"), run("ok", "success", id_=3)])
        result = report(fake)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["base"], {"ref": "main", "sha": BASE_SHA})
        self.assertEqual(result["summary"]["no_baseline"], 1)
        self.assertEqual(sum(result["summary"].values()), 1)
        self.assertNotIn("warnings", result)


class TruncationTests(unittest.TestCase):
    def check(self, slug, level, count):
        fake = FakeGitHub(head_runs=[run("lint", slug=slug)],
                          annotations={1: [note("a.py", 3, level=level) for _ in range(count)]})
        return report(fake)["failing"][0]

    def test_flag(self):
        self.assertTrue(self.check("github-actions", "warning", 10)["possibly_truncated"])
        self.assertTrue(self.check("github-actions", "failure", 10)["possibly_truncated"])
        self.assertFalse(self.check("github-actions", "failure", 9)["possibly_truncated"])
        self.assertFalse(self.check("other-app", "failure", 12)["possibly_truncated"])

    def test_truncation_blocks_unchanged_verdict(self):
        self.assertEqual(self.check("github-actions", "warning", 10)["verdict"], "no_baseline")
        self.assertEqual(self.check("github-actions", "warning", 9)["verdict"], "unchanged_lines_only")
        self.assertEqual(self.check("other-app", "warning", 10)["verdict"], "unchanged_lines_only")


class BaseLookupTests(unittest.TestCase):
    def one(self, fake):
        return report(fake)["failing"][0]

    def test_matrix_variant(self):
        fake = FakeGitHub(head_runs=[run("R-CMD-check / ubuntu-latest (oldrel-1)")], base_runs=[run("R-CMD-check / ubuntu-latest")])
        item = self.one(fake)
        self.assertEqual((item["base_match"], item["verdict"]), ("matrix_variant", "also_fails_on_base"))

    def test_matrix_variant_with_groups_on_both_sides_and_failure_wins(self):
        fake = FakeGitHub(head_runs=[run("T / os (a)")],
                          base_runs=[run("T / os (b)", "success", id_=5), run("T / os (c)", id_=6)])
        item = self.one(fake)
        self.assertEqual((item["base_match"], item["base_conclusion"]), ("matrix_variant", "failure"))

    def test_exact_preferred_over_variant(self):
        fake = FakeGitHub(head_runs=[run("T (x)")], base_runs=[run("T (y)", id_=5), run("T (x)", "success", id_=6)])
        item = self.one(fake)
        self.assertEqual((item["base_match"], item["verdict"]), ("exact", "only_on_pr"))

    def test_walks_back_to_older_commit(self):
        older = "c" * 40
        fake = FakeGitHub(head_runs=[run("t")], history=[(BASE_SHA, [], []), (older, [run("t", "success")], [])])
        item = self.one(fake)
        self.assertEqual((item["base_commit"], item["verdict"]), (older, "only_on_pr"))
        self.assertEqual(report(fake)["base"]["sha"], BASE_SHA)

    def test_cancelled_neutral_and_skipped_runs_do_not_establish_a_passing_baseline(self):
        for conclusion in ("cancelled", "neutral", "skipped"):
            with self.subTest(conclusion=conclusion):
                fake = FakeGitHub(head_runs=[run("t")], base_runs=[run("t", conclusion)])
                item = self.one(fake)
                self.assertEqual((item["base_match"], item["verdict"]), (None, "no_baseline"))

    def test_older_success_is_still_considered_after_a_cancelled_base_run(self):
        older = "c" * 40
        fake = FakeGitHub(
            head_runs=[run("t")],
            history=[(BASE_SHA, [run("t", "cancelled")], []), (older, [run("t", "success")], [])],
        )
        item = self.one(fake)
        self.assertEqual((item["base_commit"], item["verdict"]), (older, "only_on_pr"))

    def test_stops_when_resolved(self):
        fake = FakeGitHub(head_runs=[run("t")], history=[(BASE_SHA, [run("t")], []), ("c" * 40, [run("t", "success")], [])])
        report(fake)
        self.assertFalse(any("c" * 40 in path for path, _ in fake.calls))

    def test_workflow_match_is_replaced_by_older_exact(self):
        older = "c" * 40
        fake = FakeGitHub(head_runs=[run("CI / lint")], history=[(BASE_SHA, [run("CI / build")], []), (older, [run("CI / lint", "success")], [])])
        item = self.one(fake)
        self.assertEqual((item["base_match"], item["base_commit"], item["verdict"]), ("exact", older, "only_on_pr"))

    def test_only_five_commits(self):
        fake = FakeGitHub(head_runs=[run("t")])
        report(fake)
        self.assertIn((f"repos/{REPO}/commits", {"sha": "main", "per_page": 5}), fake.calls)

    def test_status_walks_commits(self):
        older = "c" * 40
        fake = FakeGitHub(head_statuses=[{"context": "ci", "state": "failure"}],
                          history=[(BASE_SHA, [], [{"context": "ci", "state": "pending"}]), (older, [], [{"context": "ci", "state": "error"}])])
        item = self.one(fake)
        self.assertEqual((item["base_match"], item["base_commit"], item["verdict"]), ("exact", older, "also_fails_on_base"))


class PaginationTests(unittest.TestCase):
    def test_stops_at_short_page(self):
        files = [{"filename": f"f{i}", "patch": "@@ -1 +1 @@\n+x"} for i in range(150)]
        fake = FakeGitHub(files=files)
        report(fake)
        pages = [params["page"] for path, params in fake.calls if path.endswith("/files")]
        self.assertEqual(pages, [1, 2])
        self.assertTrue(all(params["per_page"] == 100 for path, params in fake.calls if path.endswith("/files")))

    def test_page_cap_adds_warning(self):
        files = [{"filename": f"f{i}", "patch": "@@ -1 +1 @@\n+x"} for i in range(100 * 31)]
        fake = FakeGitHub(files=files)
        result = report(fake)
        pages = [params["page"] for path, params in fake.calls if path.endswith("/files")]
        self.assertEqual(max(pages), ci_triage.FILE_PAGES)
        self.assertEqual(len(pages), ci_triage.FILE_PAGES)
        self.assertEqual(len(result["warnings"]), 1)

    def test_check_run_requests(self):
        fake = FakeGitHub(head_runs=[run("t")])
        report(fake)
        self.assertIn((f"repos/{REPO}/commits/{HEAD}/check-runs", {"filter": "latest", "per_page": 100, "page": 1}), fake.calls)
        self.assertIn((f"repos/{REPO}/commits/{BASE_SHA}/check-runs", {"filter": "latest", "per_page": 100, "page": 1}), fake.calls)


class SanitizeTests(unittest.TestCase):
    def test_strips_escapes_and_caps(self):
        text = ci_triage.sanitize("\x1b[31mred\x1b[0m\x07 bell\x00\nline\u202e")
        self.assertEqual(text, "red bell line")
        self.assertEqual(len(ci_triage.sanitize("x" * 500)), 200)

    def test_example_message_is_sanitized(self):
        fake = FakeGitHub(head_runs=[run("lint")], annotations={1: [note("a.py", 2, message="\x1b[1mbad\x1b[0m\r\n" + "y" * 300)]})
        message = report(fake)["failing"][0]["examples"][0]["message"]
        self.assertTrue(message.startswith("bad yyy"))
        self.assertEqual(len(message), 200)


class ErrorTests(unittest.TestCase):
    def test_malformed_pull_request(self):
        result = ci_triage.triage([f"{REPO}#7"], lambda path, params: {})
        self.assertEqual(list(result["reports"][0]), ["pr", "error"])

    def test_per_pr_error_does_not_hide_other_prs(self):
        good = FakeGitHub(head_runs=[run("t")])

        def fetch(path, params):
            if path.startswith("repos/x/y/"):
                raise GitHubError("boom")
            return good(path, params)

        result = ci_triage.triage(["x/y#1", f"{REPO}#7"], fetch)
        self.assertEqual(result["reports"][0], {"pr": "x/y#1", "error": "boom"})
        self.assertEqual(len(result["reports"][1]["failing"]), 1)

    def test_malformed_nested_metadata_does_not_interrupt_the_batch(self):
        good = FakeGitHub(head_runs=[run("t")])
        for fields in (
            {"head": ["invalid"], "base": {"ref": "main"}},
            {"head": {"sha": HEAD}, "base": "invalid"},
        ):
            with self.subTest(fields=fields):
                def fetch(path, params):
                    return fields if path == "repos/x/y/pulls/1" else good(path, params)

                result = ci_triage.triage(["x/y#1", f"{REPO}#7"], fetch)
                self.assertIn("unexpected pull request", result["reports"][0]["error"])
                self.assertEqual(len(result["reports"][1]["failing"]), 1)

    def test_gh_missing(self):
        with patch("oss_sweep.ci_triage.subprocess.run", side_effect=FileNotFoundError), self.assertRaises(GitHubError) as context:
            ci_triage.gh_fetch("repos/o/r", {})
        self.assertIn("gh auth login", str(context.exception))


class CliTests(unittest.TestCase):
    def test_json_output(self):
        fake = FakeGitHub(head_runs=[run("lint")], base_runs=[run("lint")], annotations={1: [note("a.py", 2)]})
        out = io.StringIO()
        with patch("oss_sweep.ci_triage.gh_fetch", fake), redirect_stdout(out):
            code = main(["--json", "ci-triage", f"https://github.com/{REPO}/pull/7"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["status"], "ci_triage")
        item = data["reports"][0]["failing"][0]
        self.assertEqual(set(item), {"name", "kind", "conclusion", "url", "base_conclusion", "annotations",
                                     "possibly_truncated", "examples", "verdict", "base_match", "base_commit"})
        self.assertEqual(item["annotations"], {"added": 1, "unchanged": 0, "outside": 0, "unknown": 0, "generic": 0, "notice": 0})
        self.assertEqual(data["reports"][0]["summary"]["added_lines"], 1)

    def test_readable_output(self):
        fake = FakeGitHub(head_runs=[run("test")], base_runs=[run("test")])
        out = io.StringIO()
        with patch("oss_sweep.ci_triage.gh_fetch", fake), redirect_stdout(out):
            self.assertEqual(main(["ci-triage", f"{REPO}#7"]), 0)
        self.assertIn("also_fails_on_base | test | base: failure", out.getvalue())
        self.assertIn("compare details before dismissing", out.getvalue())

    def test_error_entry_exits_2_after_printing_others(self):
        good = FakeGitHub(head_runs=[run("t")])

        def fetch(path, params):
            if path.startswith("repos/x/y/"):
                raise GitHubError("boom")
            return good(path, params)

        out = io.StringIO()
        with patch("oss_sweep.ci_triage.gh_fetch", fetch), redirect_stdout(out):
            code = main(["--json", "ci-triage", "x/y#1", f"{REPO}#7"])
        self.assertEqual(code, 2)
        reports = json.loads(out.getvalue())["reports"]
        self.assertEqual((reports[0]["error"], len(reports[1]["failing"])), ("boom", 1))

    def test_invalid_reference_exits_nonzero(self):
        err = io.StringIO()
        with patch("sys.stderr", err):
            self.assertEqual(main(["ci-triage", "nonsense"]), 2)
        self.assertIn("OWNER/REPO#N", err.getvalue())


if __name__ == "__main__":
    unittest.main()
