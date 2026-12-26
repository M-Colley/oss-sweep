import io
import json
import re
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from oss_sweep import ci_triage
from oss_sweep.cli import main
from oss_sweep.github import GitHubError

HEAD = "a" * 40
BASE_SHA = "b" * 40
OLDER_SHA = "c" * 40
HEADS = {7: HEAD, 8: "d" * 40}
REPO = "o/r"
PR_HEAD = {"sha": HEAD, "ref": "patch", "repo": {"id": 9, "owner": {"login": "fork"}}}
PR_CREATED = "2026-12-01T12:00:00Z"
PATCH = "@@ -1,3 +1,4 @@\n ctx\n+new\n ctx\n-old\n@@ -20,2 +21,3 @@\n a\n+b\n+c\n\\ No newline at end of file"


def run(
    name,
    conclusion="failure",
    id_=1,
    status="completed",
    slug="github-actions",
    at=None,
):
    return {
        "id": id_,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "html_url": f"https://example.test/{id_}",
        "app": {"slug": slug},
        "completed_at": at,
    }


def note(path, start, end=None, level="failure", message="m"):
    return {
        "path": path,
        "start_line": start,
        "end_line": end or start,
        "annotation_level": level,
        "message": message,
    }


def workflow(name, conclusion, id_, **overrides):
    return {
        "id": id_,
        "workflow_id": id_,
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "event": "pull_request",
        "head_sha": HEAD,
        "head_branch": "patch",
        "head_repository": {"id": 9},
        "pull_requests": [],
        "created_at": "2026-12-01T12:01:00Z",
        **overrides,
    }


class FakeGitHub:
    """Serves canned API responses and records calls. Honors per_page and page.

    The pull requests in HEADS share their files and head check results.
    """

    def __init__(
        self,
        files=None,
        head_runs=(),
        base_runs=(),
        head_statuses=(),
        base_statuses=(),
        annotations=None,
        history=None,
        workflow_runs=(),
        head_pulls=None,
        peers=(),
    ):
        self.calls = []
        self.files = (
            files if files is not None else [{"filename": "a.py", "patch": PATCH}]
        )
        self.head_runs, self.base_runs = list(head_runs), list(base_runs)
        self.head_statuses, self.base_statuses = (
            list(head_statuses),
            list(base_statuses),
        )
        self.annotations = annotations or {}
        self.workflow_runs = list(workflow_runs)
        self.head_pulls = (
            [{"number": 7, "head": PR_HEAD}] if head_pulls is None else head_pulls
        )
        # Pull requests for the peer comparison, newest first:
        # (number, author, check runs, statuses).
        self.peers = list(peers)
        # Base commits, newest first: (sha, check runs, statuses).
        self.history = history or [(BASE_SHA, self.base_runs, self.base_statuses)]

    @staticmethod
    def _page(items, params):
        size, page = params["per_page"], params["page"]
        return items[(page - 1) * size : page * size]

    def __call__(self, path, params):
        self.calls.append((path, dict(params)))
        pull = re.fullmatch(rf"repos/{REPO}/pulls/(\d+)(/files)?", path)
        if pull and pull[2]:
            return self._page(self.files, params)
        if pull:
            return {
                "html_url": f"https://github.com/{REPO}/pull/{pull[1]}",
                "head": {**PR_HEAD, "sha": HEADS[int(pull[1])]},
                "base": {"ref": "main"},
                "created_at": PR_CREATED,
                "user": {"login": "me"},
            }
        if path == f"repos/{REPO}/pulls" and "sort" in params:
            order = (params["state"], params["sort"], params["direction"])
            assert order == ("all", "created", "desc"), params
            pulls = [
                {"number": n, "user": {"login": author}, "head": {"sha": peer_sha(n)}}
                for n, author, _, _ in self.peers
            ]
            return self._page(pulls, params)
        if path == f"repos/{REPO}/pulls":
            assert params["head"] == "fork:patch" and params["state"] == "all"
            return self._page(self.head_pulls, params)
        if path == f"repos/{REPO}/actions/runs":
            assert params["head_sha"] in HEADS.values()
            return {"workflow_runs": self._page(self.workflow_runs, params)}
        if path == f"repos/{REPO}/commits":
            assert params == {"sha": "main", "per_page": 5}, params
            return [{"sha": sha} for sha, _, _ in self.history]
        heads = [(sha, self.head_runs, self.head_statuses) for sha in HEADS.values()]
        peers = [(peer_sha(n), runs, statuses) for n, _, runs, statuses in self.peers]
        for ref, runs, statuses in heads + self.history + peers:
            if path == f"repos/{REPO}/commits/{ref}/check-runs":
                return {"check_runs": self._page(runs, params)}
            if path == f"repos/{REPO}/commits/{ref}/status":
                return {"statuses": self._page(statuses, params)}
        if path.endswith("/annotations"):
            return self._page(
                self.annotations.get(int(path.split("/")[-2]), []), params
            )
        raise AssertionError(path)


def peer_sha(number):
    return f"{number:040x}"


def report(fake, **options):
    return ci_triage.triage([f"{REPO}#7"], fake, **options)["reports"][0]


class WorkflowAttentionTests(unittest.TestCase):
    def test_workflows_are_reported_when_they_create_no_checks(self):
        fake = FakeGitHub(
            workflow_runs=[
                workflow("Build", "startup_failure", 71, event="pull_request_target"),
                workflow("Lint", "action_required", 72, pull_requests=[{"number": 7}]),
                workflow(
                    "Other fork", "startup_failure", 73, head_repository={"id": 10}
                ),
                workflow(
                    "Another PR", "startup_failure", 74, pull_requests=[{"number": 8}]
                ),
                workflow("Push to fork", "failure", 75, event="push"),
                workflow("Different commit", "startup_failure", 76, head_sha=BASE_SHA),
                workflow("Another branch", "action_required", 77, head_branch="other"),
            ]
        )
        result = report(fake)
        self.assertEqual(result["failing"], [])
        self.assertCountEqual(
            result["workflow_attention"],
            [
                {
                    "name": "Build",
                    "conclusion": "startup_failure",
                    "url": f"https://github.com/{REPO}/actions/runs/71",
                },
                {
                    "name": "Lint",
                    "conclusion": "action_required",
                    "url": f"https://github.com/{REPO}/actions/runs/72",
                },
            ],
        )

    def test_newer_run_replaces_older_workflow_attention(self):
        fake = FakeGitHub(
            workflow_runs=[
                workflow("Build", "startup_failure", 71, workflow_id=5),
                workflow("Build", "success", 72, workflow_id=5),
                workflow("Lint", "action_required", 73, workflow_id=6),
                workflow("Lint", None, 74, workflow_id=6, status="in_progress"),
            ]
        )
        self.assertEqual(report(fake)["workflow_attention"], [])

    def test_newer_attempt_replaces_older_result_for_same_run(self):
        fake = FakeGitHub(
            workflow_runs=[
                workflow("Lint", "startup_failure", 71, run_attempt=1),
                workflow("Lint", None, 71, run_attempt=2, status="in_progress"),
            ]
        )
        self.assertEqual(report(fake)["workflow_attention"], [])

    def test_shared_head_does_not_claim_unassociated_runs(self):
        fake = FakeGitHub(
            workflow_runs=[
                workflow("Ambiguous", "startup_failure", 71),
                workflow(
                    "Explicit", "action_required", 72, pull_requests=[{"number": 7}]
                ),
                workflow("Explicit", "success", 73, workflow_id=72),
            ],
            head_pulls=[{"number": 7, "head": PR_HEAD}, {"number": 8, "head": PR_HEAD}],
        )
        result = report(fake)
        self.assertEqual(
            [run["name"] for run in result["workflow_attention"]], ["Explicit"]
        )
        self.assertTrue(any("shared PR head" in item for item in result["warnings"]))

    def test_unlinked_workflow_created_before_pr_is_ignored(self):
        fake = FakeGitHub(
            workflow_runs=[
                workflow(
                    "Lint", "startup_failure", 71, created_at="2026-11-30T12:00:00Z"
                ),
            ]
        )
        self.assertEqual(report(fake)["workflow_attention"], [])

    def test_newer_attempt_inherits_explicit_pr_association(self):
        fake = FakeGitHub(
            workflow_runs=[
                workflow(
                    "Lint",
                    "startup_failure",
                    71,
                    run_attempt=1,
                    pull_requests=[{"number": 7}],
                ),
                workflow("Lint", None, 71, run_attempt=2, status="in_progress"),
            ],
            head_pulls=[{"number": 7, "head": PR_HEAD}, {"number": 8, "head": PR_HEAD}],
        )
        self.assertEqual(report(fake)["workflow_attention"], [])

    def test_workflow_lookup_error_keeps_check_results(self):
        fake = FakeGitHub(head_runs=[run("lint")])

        def fetch(path, params):
            if path.endswith("/actions/runs"):
                raise GitHubError("GitHub refused the request.")
            return fake(path, params)

        result = report(fetch)
        self.assertEqual(len(result["failing"]), 1)
        self.assertEqual(result["workflow_attention"], [])
        self.assertTrue(
            any("Could not read workflow runs" in item for item in result["warnings"])
        )


class ReferenceTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(ci_triage.parse_pr_reference("o/r#7"), ("o/r", 7))
        self.assertEqual(
            ci_triage.parse_pr_reference("https://github.com/o/r.js/pull/12/"),
            ("o/r.js", 12),
        )

    def test_invalid(self):
        for bad in (
            "o/r",
            "o/r#0",
            "o/r#-1",
            "o/r#x",
            "http://github.com/o/r/pull/1",
            "https://gitlab.com/o/r/pull/1",
            "https://github.com/o/r/issues/1",
            "../r#1",
            "o/r#1 extra",
            "",
            None,
            5,
        ):
            with self.assertRaises(ValueError, msg=bad):
                ci_triage.parse_pr_reference(bad)


class HunkTests(unittest.TestCase):
    def test_multiple_hunks_deletions_context_and_marker(self):
        self.assertEqual(ci_triage.added_lines(PATCH), {2, 22, 23})

    def test_new_file(self):
        self.assertEqual(
            ci_triage.added_lines("@@ -0,0 +1,3 @@\n+a\n+b\n+c"), {1, 2, 3}
        )

    def test_hunk_without_counts(self):
        self.assertEqual(ci_triage.added_lines("@@ -1 +1 @@\n-a\n+b"), {1})

    def test_marker_after_deletion_does_not_advance(self):
        self.assertEqual(
            ci_triage.added_lines(
                "@@ -1,2 +1,2 @@\n-a\n\\ No newline at end of file\n+b\n c"
            ),
            {1},
        )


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
        fake = FakeGitHub(
            head_runs=[run("lint")],
            base_runs=[run("lint")],
            annotations={1: [note("a.py", 2)]},
        )
        item = self.one(fake)
        self.assertEqual(item["verdict"], "added_lines")
        self.assertEqual(
            item["examples"], [{"path": "a.py", "line": 2, "message": "m"}]
        )

    def test_also_fails_on_base(self):
        fake = FakeGitHub(head_runs=[run("test", "timed_out")], base_runs=[run("test")])
        item = self.one(fake)
        self.assertEqual(
            (
                item["verdict"],
                item["base_conclusion"],
                item["base_match"],
                item["base_commit"],
            ),
            ("also_fails_on_base", "failure", "exact", BASE_SHA),
        )

    def test_unchanged_lines_only(self):
        fake = FakeGitHub(
            head_runs=[run("lint")],
            base_runs=[run("lint", "success")],
            annotations={
                1: [
                    note("a.py", 3, level="warning"),
                    note("elsewhere.py", 1, level="warning"),
                    note(".github", 900),
                    note("a.py", 2, level="notice"),
                ]
            },
        )
        item = self.one(fake)
        self.assertEqual(item["verdict"], "unchanged_lines_only")
        self.assertEqual(
            item["annotations"],
            {
                "added": 0,
                "unchanged": 1,
                "outside": 1,
                "unknown": 0,
                "generic": 1,
                "notice": 1,
            },
        )

    def test_failure_level_on_unchanged_lines_falls_through(self):
        fake = FakeGitHub(
            head_runs=[run("test")],
            base_runs=[run("test", "success")],
            annotations={1: [note("a.py", 3)]},
        )
        self.assertEqual(self.one(fake)["verdict"], "only_on_pr")
        self.assertEqual(
            self.one(
                FakeGitHub(head_runs=[run("test")], annotations={1: [note("a.py", 3)]})
            )["verdict"],
            "no_baseline",
        )

    def test_only_outside_warnings_is_not_unchanged(self):
        fake = FakeGitHub(
            head_runs=[run("lint")],
            annotations={1: [note("elsewhere.py", 1, level="warning")]},
        )
        self.assertEqual(self.one(fake)["verdict"], "no_baseline")

    def test_generic_and_notice_are_never_evidence(self):
        fake = FakeGitHub(
            head_runs=[run("t")],
            base_runs=[run("t", "success")],
            annotations={1: [note(".github", 5), note("a.py", 2, level="notice")]},
        )
        item = self.one(fake)
        self.assertEqual(item["verdict"], "only_on_pr")
        self.assertEqual(item["examples"], [])

    def test_unknown_annotation_blocks_unchanged(self):
        fake = FakeGitHub(
            files=[{"filename": "big.py"}],
            head_runs=[run("lint")],
            annotations={1: [note("big.py", 3)]},
        )
        self.assertEqual(self.one(fake)["verdict"], "no_baseline")

    def test_only_on_pr(self):
        fake = FakeGitHub(head_runs=[run("test")], base_runs=[run("test", "success")])
        self.assertEqual(self.one(fake)["verdict"], "only_on_pr")

    def test_no_baseline(self):
        fake = FakeGitHub(
            head_runs=[run("test")], base_runs=[run("test", None, status="in_progress")]
        )
        item = self.one(fake)
        self.assertEqual(
            (item["verdict"], item["base_conclusion"], item["base_match"]),
            ("no_baseline", None, None),
        )

    def test_statuses(self):
        fake = FakeGitHub(
            head_statuses=[
                {"context": "ci/a", "state": "failure", "target_url": "u"},
                {"context": "ci/b", "state": "error"},
                {"context": "ci/c", "state": "error"},
                {"context": "ci/ok", "state": "success"},
            ],
            base_statuses=[
                {"context": "ci/a", "state": "error"},
                {"context": "ci/b", "state": "success"},
            ],
        )
        verdicts = {item["name"]: item["verdict"] for item in report(fake)["failing"]}
        self.assertEqual(
            verdicts,
            {"ci/a": "also_fails_on_base", "ci/b": "only_on_pr", "ci/c": "no_baseline"},
        )

    def test_workflow_fails_on_base(self):
        fake = FakeGitHub(head_runs=[run("CI / lint")], base_runs=[run("CI / build")])
        item = self.one(fake)
        self.assertEqual(
            (item["verdict"], item["base_match"]),
            ("workflow_fails_on_base", "workflow"),
        )

    def test_workflow_pass_is_no_baseline(self):
        fake = FakeGitHub(
            head_runs=[run("CI / lint")], base_runs=[run("CI / build", "success")]
        )
        self.assertEqual(self.one(fake)["verdict"], "no_baseline")

    def test_workflow_match_needs_separator(self):
        fake = FakeGitHub(head_runs=[run("lint")], base_runs=[run("lint-other")])
        self.assertEqual(self.one(fake)["base_match"], None)

    def test_pending_and_summary_and_shape(self):
        fake = FakeGitHub(
            head_runs=[
                run("t", id_=1),
                run("p", None, id_=2, status="queued"),
                run("ok", "success", id_=3),
            ]
        )
        result = report(fake)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["base"], {"ref": "main", "sha": BASE_SHA})
        self.assertEqual(result["summary"]["no_baseline"], 1)
        self.assertEqual(sum(result["summary"].values()), 1)
        self.assertNotIn("warnings", result)

    def test_pending_counts_commit_statuses(self):
        commit_statuses = [
            {"context": f"ci/circleci: {job}", "state": state}
            for job, state in (
                ("correctness-linux-py312", "pending"),
                ("correctness-linux-py39", "pending"),
                ("correctness-windows-py312", "pending"),
                ("timing-linux-py312", "pending"),
                ("lint-black", "success"),
            )
        ]
        result = report(FakeGitHub(head_statuses=commit_statuses))
        self.assertEqual(result["pending"], 4)
        self.assertEqual(result["failing"], [])

        fake = FakeGitHub(
            head_runs=[run(commit_statuses[0]["context"], None, status="queued")],
            head_statuses=[
                *commit_statuses,
                {"context": commit_statuses[0]["context"].upper(), "state": "pending"},
            ],
        )
        self.assertEqual(report(fake)["pending"], 5)


class TruncationTests(unittest.TestCase):
    def check(self, slug, level, count):
        fake = FakeGitHub(
            head_runs=[run("lint", slug=slug)],
            annotations={1: [note("a.py", 3, level=level) for _ in range(count)]},
        )
        return report(fake)["failing"][0]

    def test_flag(self):
        self.assertTrue(
            self.check("github-actions", "warning", 10)["possibly_truncated"]
        )
        self.assertTrue(
            self.check("github-actions", "failure", 10)["possibly_truncated"]
        )
        self.assertFalse(
            self.check("github-actions", "failure", 9)["possibly_truncated"]
        )
        self.assertFalse(self.check("other-app", "failure", 12)["possibly_truncated"])

    def test_truncation_blocks_unchanged_verdict(self):
        self.assertEqual(
            self.check("github-actions", "warning", 10)["verdict"], "no_baseline"
        )
        self.assertEqual(
            self.check("github-actions", "warning", 9)["verdict"],
            "unchanged_lines_only",
        )
        self.assertEqual(
            self.check("other-app", "warning", 10)["verdict"], "unchanged_lines_only"
        )


class BaseLookupTests(unittest.TestCase):
    def one(self, fake):
        return report(fake)["failing"][0]

    def test_matrix_variant(self):
        fake = FakeGitHub(
            head_runs=[run("CI / ubuntu-latest (gcc)")],
            base_runs=[run("CI / ubuntu-latest")],
        )
        item = self.one(fake)
        self.assertEqual(
            (item["base_match"], item["verdict"]),
            ("matrix_variant", "also_fails_on_base"),
        )

    def test_matrix_variant_with_groups_on_both_sides_and_failure_wins(self):
        fake = FakeGitHub(
            head_runs=[run("T / os (a)")],
            base_runs=[run("T / os (b)", "success", id_=5), run("T / os (c)", id_=6)],
        )
        item = self.one(fake)
        self.assertEqual(
            (item["base_match"], item["base_conclusion"]), ("matrix_variant", "failure")
        )

    def test_exact_preferred_over_variant(self):
        fake = FakeGitHub(
            head_runs=[run("T (x)")],
            base_runs=[run("T (y)", id_=5), run("T (x)", "success", id_=6)],
        )
        item = self.one(fake)
        self.assertEqual((item["base_match"], item["verdict"]), ("exact", "only_on_pr"))

    def test_another_or_unknown_r_version_is_not_equivalent(self):
        check = "R-CMD-check / ubuntu-latest"
        cases = (
            # PR check, base check
            (f"{check} (devel)", f"{check} (release)"),
            (f"{check} (oldrel-1)", f"{check} (oldrel-2)"),
            (f"{check} (release)", check),
            (check, f"{check} (devel)"),
            ("ubuntu-latest (devel)", "ubuntu-latest (release)"),
            ("check (linux, r-devel)", "check (linux, r-release)"),
            ("check (R-release, gcc)", "check (R-devel, gcc)"),
        )
        verdicts = {"failure": "workflow_fails_on_base", "success": "no_baseline"}
        for name, base_name in cases:
            for conclusion, verdict in verdicts.items():
                with self.subTest(name=name, base=base_name, conclusion=conclusion):
                    fake = FakeGitHub(
                        head_runs=[run(name)], base_runs=[run(base_name, conclusion)]
                    )
                    item = self.one(fake)
                    self.assertEqual(
                        (item["base_match"], item["base_conclusion"], item["verdict"]),
                        ("workflow", conclusion, verdict),
                    )

    def test_suffix_without_another_r_version_is_a_matrix_variant(self):
        for name, base_name in (
            ("check (ubuntu-latest, devel)", "check (windows-latest, devel)"),
            ("build (release)", "build (debug)"),
            ("test (3.13)", "test"),
        ):
            with self.subTest(name=name, base=base_name):
                fake = FakeGitHub(
                    head_runs=[run(name)], base_runs=[run(base_name, "success")]
                )
                item = self.one(fake)
                self.assertEqual(
                    (item["base_match"], item["verdict"]),
                    ("matrix_variant", "only_on_pr"),
                )

    def test_workflow_fallback_comes_from_the_newest_commit(self):
        name = "R-CMD-check / ubuntu-latest (release)"
        unsuffixed = run("R-CMD-check / ubuntu-latest", "success", id_=5)
        windows = run("R-CMD-check / windows-latest", id_=6)
        exact = ("e" * 40, [run(name)], [])
        for newest, older, conclusion in (
            ([unsuffixed, windows], [], "failure"),
            ([windows], [unsuffixed], "failure"),
            ([unsuffixed], [windows], "success"),
        ):
            with self.subTest(newest=newest):
                history = [(BASE_SHA, newest, []), (OLDER_SHA, older, [])]
                item = self.one(FakeGitHub(head_runs=[run(name)], history=history))
                self.assertEqual(
                    (item["base_match"], item["base_commit"], item["base_conclusion"]),
                    ("workflow", BASE_SHA, conclusion),
                )
                history.append(exact)
                item = self.one(FakeGitHub(head_runs=[run(name)], history=history))
                self.assertEqual(
                    (item["base_match"], item["base_commit"]), ("exact", "e" * 40)
                )

    def test_walks_back_to_older_commit(self):
        older = "c" * 40
        fake = FakeGitHub(
            head_runs=[run("t")],
            history=[(BASE_SHA, [], []), (older, [run("t", "success")], [])],
        )
        item = self.one(fake)
        self.assertEqual((item["base_commit"], item["verdict"]), (older, "only_on_pr"))
        self.assertEqual(report(fake)["base"]["sha"], BASE_SHA)

    def test_cancelled_neutral_and_skipped_runs_do_not_establish_a_passing_baseline(
        self,
    ):
        for conclusion in ("cancelled", "neutral", "skipped"):
            with self.subTest(conclusion=conclusion):
                fake = FakeGitHub(
                    head_runs=[run("t")], base_runs=[run("t", conclusion)]
                )
                item = self.one(fake)
                self.assertEqual(
                    (item["base_match"], item["verdict"]), (None, "no_baseline")
                )

    def test_older_success_is_still_considered_after_a_cancelled_base_run(self):
        older = "c" * 40
        fake = FakeGitHub(
            head_runs=[run("t")],
            history=[
                (BASE_SHA, [run("t", "cancelled")], []),
                (older, [run("t", "success")], []),
            ],
        )
        item = self.one(fake)
        self.assertEqual((item["base_commit"], item["verdict"]), (older, "only_on_pr"))

    def test_stops_when_resolved(self):
        fake = FakeGitHub(
            head_runs=[run("t")],
            history=[(BASE_SHA, [run("t")], []), ("c" * 40, [run("t", "success")], [])],
        )
        report(fake)
        self.assertFalse(any("c" * 40 in path for path, _ in fake.calls))

    def test_workflow_match_is_replaced_by_older_exact(self):
        older = "c" * 40
        fake = FakeGitHub(
            head_runs=[run("CI / lint")],
            history=[
                (BASE_SHA, [run("CI / build")], []),
                (older, [run("CI / lint", "success")], []),
            ],
        )
        item = self.one(fake)
        self.assertEqual(
            (item["base_match"], item["base_commit"], item["verdict"]),
            ("exact", older, "only_on_pr"),
        )

    def test_only_five_commits(self):
        fake = FakeGitHub(head_runs=[run("t")])
        report(fake)
        self.assertIn(
            (f"repos/{REPO}/commits", {"sha": "main", "per_page": 5}), fake.calls
        )

    def test_status_walks_commits(self):
        older = "c" * 40
        fake = FakeGitHub(
            head_statuses=[{"context": "ci", "state": "failure"}],
            history=[
                (BASE_SHA, [], [{"context": "ci", "state": "pending"}]),
                (older, [], [{"context": "ci", "state": "error"}]),
            ],
        )
        item = self.one(fake)
        self.assertEqual(
            (item["base_match"], item["base_commit"], item["verdict"]),
            ("exact", older, "also_fails_on_base"),
        )


class StaleRunTests(unittest.TestCase):
    BEFORE, FAILED, AFTER = (f"2026-12-{day}T12:00:00Z" for day in ("08", "09", "16"))

    def verdict(self, *base_runs, name="pkgdown", failed=FAILED, **github):
        fake = FakeGitHub(
            head_runs=[run(name, at=failed)], base_runs=base_runs, **github
        )
        return report(fake)["failing"][0]["verdict"]

    def test_later_base_success_marks_the_failure_as_stale(self):
        for passed, verdict in (
            (self.AFTER, "stale_pr_run"),
            (self.FAILED, "only_on_pr"),
            (self.BEFORE, "only_on_pr"),
            (None, "only_on_pr"),
            ("2026-12-16", "only_on_pr"),
        ):
            with self.subTest(passed=passed):
                base = run("pkgdown", "success", at=passed)
                self.assertEqual(self.verdict(base), verdict)
        base = run("pkgdown", "success", at=self.AFTER)
        self.assertEqual(self.verdict(base, failed=None), "only_on_pr")

    def test_times_are_reported(self):
        fake = FakeGitHub(
            head_runs=[run("pkgdown", at=self.FAILED)],
            base_runs=[run("pkgdown", "success", at=self.AFTER)],
        )
        item = report(fake)["failing"][0]
        self.assertEqual(
            (item["completed_at"], item["base_completed_at"]), (self.FAILED, self.AFTER)
        )
        self.assertEqual(report(fake)["summary"]["stale_pr_run"], 1)

    def test_latest_base_success_counts(self):
        self.assertEqual(
            self.verdict(
                run("pkgdown", "success", id_=5, at=self.BEFORE),
                run("pkgdown", "success", id_=6, at=self.AFTER),
            ),
            "stale_pr_run",
        )

    def test_evidence_about_the_failure_outranks_a_later_base_success(self):
        base = run("pkgdown", "success", at=self.AFTER)
        added = {1: [note("a.py", 2)]}
        self.assertEqual(self.verdict(base, annotations=added), "added_lines")
        unchanged = {1: [note("a.py", 3, level="warning")]}
        self.assertEqual(
            self.verdict(base, annotations=unchanged), "unchanged_lines_only"
        )

    def test_later_base_failure_is_not_stale(self):
        base = run("pkgdown", at=self.AFTER)
        self.assertEqual(self.verdict(base), "also_fails_on_base")

    def test_latest_base_failure_is_reported(self):
        fake = FakeGitHub(
            head_runs=[run("pkgdown", at=self.FAILED)],
            base_runs=[
                run("pkgdown", id_=5, at=self.BEFORE),
                run("pkgdown", "timed_out", id_=6, at=self.AFTER),
                run("pkgdown", "success", id_=7, at=self.AFTER),
            ],
        )
        item = report(fake)["failing"][0]
        self.assertEqual(
            (item["base_conclusion"], item["base_completed_at"]),
            ("timed_out", self.AFTER),
        )

    def test_base_success_must_belong_to_the_same_check(self):
        name = "R-CMD-check / ubuntu-latest (devel)"
        for base_name, verdict in (
            ("R-CMD-check / ubuntu-latest", "no_baseline"),
            ("R-CMD-check / ubuntu-latest (release)", "no_baseline"),
            ("R-CMD-check / windows-latest", "no_baseline"),
        ):
            with self.subTest(base=base_name):
                base = run(base_name, "success", at=self.AFTER)
                self.assertEqual(self.verdict(base, name=name), verdict)

    def test_commit_statuses_use_their_update_time(self):
        fake = FakeGitHub(
            head_statuses=[
                {"context": "ci", "state": "error", "updated_at": self.FAILED}
            ],
            base_statuses=[
                {"context": "ci", "state": "success", "updated_at": self.AFTER}
            ],
        )
        item = report(fake)["failing"][0]
        self.assertEqual((item["kind"], item["verdict"]), ("status", "stale_pr_run"))


class PeerTests(unittest.TestCase):
    NOW = "2026-12-16T12:00:00Z"

    def peer(self, number, conclusion="failure", author="other", at=NOW, name="lint"):
        return number, author, [run(name, conclusion, at=at)], []

    def github(self, *peers, name="lint", **responses):
        return FakeGitHub(head_runs=[run(name, at=self.NOW)], peers=peers, **responses)

    def one(self, fake, peer_prs=5):
        return report(fake, peer_prs=peer_prs)["failing"][0]

    def test_verdict_needs_two_failing_peers_and_a_majority(self):
        failed, passed = [12, 11], [10, 9]
        for conclusions, peers, verdict in (
            (
                ["failure", "timed_out", "success"],
                {"failing": failed, "passing": [10]},
                "fails_on_peer_prs",
            ),
            (
                ["failure", "failure", "success", "success"],
                {"failing": failed, "passing": passed},
                "no_baseline",
            ),
            (
                ["failure", "timed_out", "skipped", "neutral"],
                {"failing": failed, "passing": []},
                "fails_on_peer_prs",
            ),
            (
                ["cancelled", "failure"],
                {"failing": [11], "passing": []},
                "no_baseline",
            ),
            ([], {"failing": [], "passing": []}, "no_baseline"),
        ):
            with self.subTest(conclusions=conclusions):
                item = self.one(
                    self.github(
                        *(self.peer(12 - i, c) for i, c in enumerate(conclusions))
                    )
                )
                self.assertEqual((item["peers"], item["verdict"]), (peers, verdict))

    def test_only_the_latest_pull_requests_by_other_authors_count(self):
        fake = self.github(
            self.peer(14, "success", author=None),
            self.peer(13, "success", author="me"),
            self.peer(12),
            self.peer(11, "success", author="me"),
            self.peer(10),
            self.peer(9, "success"),
        )
        item = self.one(fake, peer_prs=2)
        self.assertEqual(item["peers"], {"failing": [12, 10], "passing": []})
        for number in (14, 13, 11, 9):
            self.assertFalse(any(peer_sha(number) in path for path, _ in fake.calls))

    def test_pull_request_with_the_same_head_is_not_compared(self):
        fake = self.github(self.peer(12), self.peer(11))

        def fetch(path, params):
            data = fake(path, params)
            if "sort" in params:
                data[0]["head"]["sha"] = HEAD
            return data

        item = self.one(fetch)
        self.assertEqual(item["peers"], {"failing": [11], "passing": []})

    def test_failure_wins_when_a_peer_has_several_results(self):
        runs = [
            run("lint", "success", id_=5, at=self.NOW),
            run("lint", id_=6, at=self.NOW),
        ]
        item = self.one(self.github((12, "other", runs, [])))
        self.assertEqual(item["peers"], {"failing": [12], "passing": []})

    def test_results_more_than_90_days_apart_are_not_compared(self):
        for at, failing in (
            ("2026-09-17T12:00:00Z", [12]),
            ("2026-09-17T11:59:59Z", []),
            ("2027-03-16T12:00:00Z", [12]),
            ("2027-03-16T12:00:01Z", []),
            (None, []),
        ):
            with self.subTest(at=at):
                item = self.one(self.github(self.peer(12, at=at)))
                self.assertEqual(item["peers"]["failing"], failing)

    def test_peers_are_read_only_on_request_and_without_an_equivalent_base_result(self):
        for responses, peer_prs in (
            ({}, 0),
            ({"base_runs": [run("lint", "success")]}, 5),
            ({"base_runs": [run("lint")]}, 5),
        ):
            with self.subTest(responses=responses, peer_prs=peer_prs):
                fake = self.github(self.peer(12), **responses)
                self.assertNotIn("peers", self.one(fake, peer_prs))
                self.assertFalse(any("sort" in params for _, params in fake.calls))

    def test_peers_outrank_a_workflow_match(self):
        name = "R-CMD-check / ubuntu-latest (release)"
        for conclusion, without_peers in (
            ("failure", "workflow_fails_on_base"),
            ("success", "no_baseline"),
        ):
            with self.subTest(base=conclusion):
                peers = [self.peer(number, name=name) for number in (12, 11)]
                base = run("R-CMD-check / ubuntu-latest", conclusion)
                fake = self.github(*peers, name=name, base_runs=[base])
                self.assertEqual(self.one(fake, 0)["verdict"], without_peers)
                self.assertEqual(self.one(fake)["verdict"], "fails_on_peer_prs")

    def test_commit_statuses_are_compared_with_peer_statuses(self):
        status = {"context": "ci", "state": "error", "updated_at": self.NOW}
        peers = [(number, "other", [], [status]) for number in (12, 11)]
        item = self.one(FakeGitHub(head_statuses=[status], peers=peers))
        self.assertEqual(
            (item["kind"], item["peers"]["failing"], item["verdict"]),
            ("status", [12, 11], "fails_on_peer_prs"),
        )

    def test_github_error_only_drops_the_comparison(self):
        status = {"context": "ci", "state": "error", "updated_at": self.NOW}
        fake = self.github(self.peer(12), head_statuses=[status])

        def fetch(path, params):
            if peer_sha(12) in path:
                raise GitHubError("GitHub refused the request.")
            return fake(path, params)

        result = report(fetch, peer_prs=5)
        self.assertEqual(result["failing"][0]["verdict"], "no_baseline")
        self.assertNotIn("peers", result["failing"][0])
        self.assertEqual(
            result["warnings"],
            ["Could not compare with other pull requests: GitHub refused the request."],
        )

    def test_search_for_peers_is_bounded(self):
        own = [(n, "me", [], []) for n in range(999, 999 - 100 * 4, -1)]
        fake = self.github(*own)
        result = report(fake, peer_prs=5)
        pages = [params["page"] for _, params in fake.calls if "sort" in params]
        self.assertEqual(pages, [1, 2, 3])
        self.assertEqual(len(result["warnings"]), 1)
        fake = self.github(self.peer(1000), *own)
        result = report(fake, peer_prs=1)
        pages = [params["page"] for _, params in fake.calls if "sort" in params]
        self.assertEqual(pages, [1])
        self.assertNotIn("warnings", result)

    def test_number_of_peers_is_validated(self):
        for value in (-1, 21, True, "5"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                report(self.github(), peer_prs=value)


class PaginationTests(unittest.TestCase):
    def test_stops_at_short_page(self):
        files = [{"filename": f"f{i}", "patch": "@@ -1 +1 @@\n+x"} for i in range(150)]
        fake = FakeGitHub(files=files)
        report(fake)
        pages = [
            params["page"] for path, params in fake.calls if path.endswith("/files")
        ]
        self.assertEqual(pages, [1, 2])
        self.assertTrue(
            all(
                params["per_page"] == 100
                for path, params in fake.calls
                if path.endswith("/files")
            )
        )

    def test_page_cap_adds_warning(self):
        files = [
            {"filename": f"f{i}", "patch": "@@ -1 +1 @@\n+x"} for i in range(100 * 31)
        ]
        fake = FakeGitHub(files=files)
        result = report(fake)
        pages = [
            params["page"] for path, params in fake.calls if path.endswith("/files")
        ]
        self.assertEqual(max(pages), ci_triage.FILE_PAGES)
        self.assertEqual(len(pages), ci_triage.FILE_PAGES)
        self.assertEqual(len(result["warnings"]), 1)

    def test_check_run_requests(self):
        fake = FakeGitHub(head_runs=[run("t")])
        report(fake)
        self.assertIn(
            (
                f"repos/{REPO}/commits/{HEAD}/check-runs",
                {"filter": "latest", "per_page": 100, "page": 1},
            ),
            fake.calls,
        )
        self.assertIn(
            (
                f"repos/{REPO}/commits/{BASE_SHA}/check-runs",
                {"filter": "latest", "per_page": 100, "page": 1},
            ),
            fake.calls,
        )


class BatchTests(unittest.TestCase):
    def test_prs_of_one_repository_share_base_responses(self):
        status = {"context": "ci", "state": "failure"}
        fake = FakeGitHub(
            head_runs=[run("t")],
            head_statuses=[status],
            history=[(BASE_SHA, [], []), (OLDER_SHA, [run("t")], [status])],
        )
        references = [f"{REPO}#7", f"{REPO}#8"]
        batch = ci_triage.triage(references, fake)["reports"]
        requested = [path for path, _ in fake.calls]
        self.assertEqual(requested.count(f"repos/{REPO}/commits"), 1)
        for sha in (BASE_SHA, OLDER_SHA):
            for kind in ("check-runs", "status"):
                path = f"repos/{REPO}/commits/{sha}/{kind}"
                self.assertEqual(requested.count(path), 1, path)
        single = [ci_triage.triage([ref], fake)["reports"][0] for ref in references]
        self.assertEqual(batch, single)

    def test_prs_of_one_repository_share_peer_responses(self):
        fake = FakeGitHub(
            head_runs=[run("lint")], peers=[(12, "other", [run("lint")], [])]
        )
        ci_triage.triage([f"{REPO}#7", f"{REPO}#8"], fake, peer_prs=5)
        requested = [path for path, _ in fake.calls]
        self.assertEqual(requested.count(f"repos/{REPO}/pulls"), 1)
        path = f"repos/{REPO}/commits/{peer_sha(12)}/check-runs"
        self.assertEqual(requested.count(path), 1)

    def test_failed_base_response_is_requested_again(self):
        good = FakeGitHub(head_runs=[run("t")], base_runs=[run("t")])
        errors = [GitHubError("A GitHub request timed out.")]

        def fetch(path, params):
            if path == f"repos/{REPO}/commits" and errors:
                raise errors.pop()
            return good(path, params)

        first, second = ci_triage.triage([f"{REPO}#7", f"{REPO}#8"], fetch)["reports"]
        self.assertEqual(first["error"], "A GitHub request timed out.")
        self.assertEqual(second["failing"][0]["verdict"], "also_fails_on_base")


class SanitizeTests(unittest.TestCase):
    def test_strips_escapes_and_caps(self):
        text = ci_triage.sanitize("\x1b[31mred\x1b[0m\x07 bell\x00\nline\u202e")
        self.assertEqual(text, "red bell line")
        self.assertEqual(len(ci_triage.sanitize("x" * 500)), 200)

    def test_example_message_is_sanitized(self):
        fake = FakeGitHub(
            head_runs=[run("lint")],
            annotations={
                1: [note("a.py", 2, message="\x1b[1mbad\x1b[0m\r\n" + "y" * 300)]
            },
        )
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

                def fetch(path, params, fields=fields):
                    return fields if path == "repos/x/y/pulls/1" else good(path, params)

                result = ci_triage.triage(["x/y#1", f"{REPO}#7"], fetch)
                self.assertIn("unexpected pull request", result["reports"][0]["error"])
                self.assertEqual(len(result["reports"][1]["failing"]), 1)

    def test_gh_missing(self):
        with (
            patch("oss_sweep.ci_triage.subprocess.run", side_effect=FileNotFoundError),
            self.assertRaises(GitHubError) as context,
        ):
            ci_triage.gh_fetch("repos/o/r", {})
        self.assertIn("gh auth login", str(context.exception))


class CliTests(unittest.TestCase):
    def test_readable_workflow_attention(self):
        fake = FakeGitHub(
            workflow_runs=[
                workflow("Build", "startup_failure", 71),
                workflow("Lint", "action_required", 72),
            ]
        )
        out = io.StringIO()
        with patch("oss_sweep.ci_triage.gh_fetch", fake), redirect_stdout(out):
            self.assertEqual(main(["ci-triage", f"{REPO}#7"]), 0)
        self.assertIn("Workflow startup failure | Build", out.getvalue())
        self.assertIn("Workflow requires action | Lint", out.getvalue())
        self.assertNotIn("No failing checks.", out.getvalue())

    def test_json_output(self):
        fake = FakeGitHub(
            head_runs=[run("lint")],
            base_runs=[run("lint")],
            annotations={1: [note("a.py", 2)]},
        )
        out = io.StringIO()
        with patch("oss_sweep.ci_triage.gh_fetch", fake), redirect_stdout(out):
            code = main(["--json", "ci-triage", f"https://github.com/{REPO}/pull/7"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["status"], "ci_triage")
        item = data["reports"][0]["failing"][0]
        self.assertEqual(
            set(item),
            {
                "name",
                "kind",
                "conclusion",
                "url",
                "base_conclusion",
                "annotations",
                "possibly_truncated",
                "examples",
                "verdict",
                "base_match",
                "base_commit",
                "completed_at",
                "base_completed_at",
            },
        )
        self.assertEqual(
            item["annotations"],
            {
                "added": 1,
                "unchanged": 0,
                "outside": 0,
                "unknown": 0,
                "generic": 0,
                "notice": 0,
            },
        )
        self.assertEqual(data["reports"][0]["summary"]["added_lines"], 1)

    def test_readable_output(self):
        fake = FakeGitHub(head_runs=[run("test")], base_runs=[run("test")])
        out = io.StringIO()
        with patch("oss_sweep.ci_triage.gh_fetch", fake), redirect_stdout(out):
            self.assertEqual(main(["ci-triage", f"{REPO}#7"]), 0)
        self.assertIn("also_fails_on_base | test | base: failure", out.getvalue())
        self.assertIn("compare details before dismissing", out.getvalue())
        for verdict in ci_triage.VERDICTS:
            self.assertIn(f"{verdict} = ", out.getvalue())

    def test_readable_output_shows_why_a_failure_is_stale(self):
        failed, passed = "2026-12-09T12:00:00Z", "2026-12-16T12:00:00Z"
        fake = FakeGitHub(
            head_runs=[run("pkgdown", at=failed)],
            base_runs=[run("pkgdown", "success", at=passed)],
        )
        out = io.StringIO()
        with patch("oss_sweep.ci_triage.gh_fetch", fake), redirect_stdout(out):
            self.assertEqual(main(["ci-triage", f"{REPO}#7"]), 0)
        self.assertIn(
            f"stale_pr_run | pkgdown | base: success (exact @{BASE_SHA[:7]})"
            f" | failed {failed}, base passed {passed}",
            out.getvalue(),
        )

    def test_peer_comparison_option(self):
        now = "2026-12-16T12:00:00Z"
        fake = FakeGitHub(
            head_runs=[run("lint", at=now), run("old", id_=2, at=now)],
            peers=[
                (12, "other", [run("lint", at=now)], []),
                (11, "other", [run("lint", "success", at=now)], []),
                (10, "other", [run("lint", at=now)], []),
            ],
        )
        command = ["ci-triage", "--peer-prs", "3", f"{REPO}#7"]
        out = io.StringIO()
        with patch("oss_sweep.ci_triage.gh_fetch", fake), redirect_stdout(out):
            self.assertEqual(main(command), 0)
        self.assertRegex(
            out.getvalue(),
            r"fails_on_peer_prs \| lint .* peers: 2 of 3 fail \(failing #12, #10; passing #11\)",
        )
        self.assertRegex(
            out.getvalue(), r"no_baseline \| old .* peers: no recent result"
        )
        err = io.StringIO()
        with patch("sys.stderr", err):
            self.assertEqual(main(["ci-triage", "--peer-prs", "21", f"{REPO}#7"]), 2)
        self.assertIn("--peer-prs must be between 0 and 20", err.getvalue())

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
