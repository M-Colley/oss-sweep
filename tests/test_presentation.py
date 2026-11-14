import unittest

from oss_sweep.presentation import render


class PresentationTests(unittest.TestCase):
    def test_repository_registry_events_show_groups_changes_and_paths(self):
        listed = render({"status": "repos_list", "groups": {"small-libs": ["owner/first", "owner/second"]},
                         "count": 2, "registry": "repositories.json"})
        for value in ("Saved repositories: 2", "small-libs", "owner/first", "owner/second", "repositories.json"):
            self.assertIn(value, listed)
        empty = render({"status": "repos_list", "groups": {}, "count": 0, "registry": "repositories.json"})
        self.assertIn("No repositories saved", empty)
        self.assertIn("repos add --help", empty)
        for action in ("add", "import"):
            changed = render({"status": "repos_updated", "action": action, "group": "small-libs", "added": ["owner/first"],
                              "already_present": ["owner/second"], "repositories": ["owner/first", "owner/second"], "registry": "repositories.json"})
            for value in ("Repository group updated", "Added (1)", "Already present (1)", "owner/first", "owner/second"):
                self.assertIn(value, changed)
            self.assertNotIn("repository candidate", changed)
        removed = render({"status": "repos_updated", "action": "remove", "group": "small-libs", "removed": ["owner/first"],
                          "missing": ["owner/absent"], "repositories": ["owner/second"], "registry": "repositories.json"})
        self.assertIn("Removed (1): owner/first", removed)
        self.assertIn("Not present (1): owner/absent", removed)
        self.assertIn("Repositories in this group: 1", removed)

    def test_discovery_reports_saved_group_and_count(self):
        text = render({"repositories": [{"repository": "owner/library", "language": "Python", "stars": 5}],
                       "saved_group": "my-libraries", "saved_count": 1})
        self.assertIn("Saved 1 repository candidate(s) to group my-libraries", text)

    def test_campaign_preview_shows_repositories_manifests_and_no_inference(self):
        task = {"task_id": "a" * 24, "repository": "owner/library", "kind": "python-wheel", "target": "3.15",
                "task": "planned.json", "files": [{"path": "pyproject.toml", "content": "PRIVATE SOURCE"}],
                "hints": ["Build and test the wheel before claiming compatibility."]}
        text = render({"status": "campaign_prepared", "tasks": [task], "failures": [], "dry_run": True,
                       "queued": True, "using_default_limits": True, "next_command": "python -m oss_sweep campaign --help"})
        self.assertTrue(text.startswith("Zero model calls"))
        for value in ("Maintenance campaign preview", "Selected repositories: 1", "owner/library", "3.15", "pyproject.toml",
                      "were not saved or queued", "default source limits", "Planned output", "campaign --help"):
            self.assertIn(value, text)
        self.assertNotIn("PRIVATE SOURCE", text)
        self.assertNotIn("Queue: queued", text)

    def test_saved_campaign_requires_per_task_queue_marker_to_claim_queue_entry(self):
        task = {"task_id": "a" * 24, "repository": "owner/library", "kind": "python-wheel",
                "target": "3.15", "task": "task.json", "files": ["pyproject.toml", "requirements.txt"]}
        for queued_flag in (False, True):
            text = render({"status": "campaign_prepared", "tasks": [task], "dry_run": False, "queued": queued_flag,
                           "next_command": "python -m oss_sweep export-task task.json"})
            self.assertIn("Saved 1 local task(s); not added to the worker queue", text)
            self.assertIn("Task file: task.json", text)
            self.assertNotIn("Queue: queued", text)
        queued_task = {**task, "queue": {"id": "a" * 24, "status": "queued", "already_present": True}}
        queued = render({"status": "campaign_prepared", "tasks": [queued_task], "dry_run": False,
                         "queued": True, "next_command": "python -m oss_sweep worker --dry-run"})
        self.assertIn("1 queue entry/entries returned", queued)
        self.assertIn("Queue: queued", queued)
        self.assertIn("already present", queued)
        self.assertTrue(queued.endswith("Next: python -m oss_sweep worker --dry-run"))

    def test_upgrade_metadata_and_failures_remain_unverified_and_actionable(self):
        text = render({"status": "upgrade_prepared", "dry_run": False, "queued": False,
                       "tasks": [{"task_id": "a" * 24, "repository": "owner/library", "kind": "dependency-upgrade",
                                  "task": "task.json", "files": ["pyproject.toml"], "dependency_count": 4,
                                  "registry_checks": [{"package": "example", "latest_version": "2.0", "status": "metadata_only"}],
                                  "unverified_count": 3}],
                       "failures": [{"repository": "owner/failed", "error": "Manifest exceeds the configured source limit"}],
                       "next_command": "python -m oss_sweep upgrade-libs --help"})
        for value in ("Zero model calls", "Dependency upgrade prepared locally", "Declared dependencies: 4",
                      "Registry metadata checks: 1", "example: latest 2.0", "Unverified dependency entries: 3",
                      "owner/failed", "configured source limit", "Resolve each reported error", "tests remain unverified"):
            self.assertIn(value, text)
        self.assertNotIn("tests passed", text)
        self.assertTrue(text.endswith("Next: python -m oss_sweep upgrade-libs --help"))

    def test_new_repository_and_campaign_lists_stop_after_twenty(self):
        repositories = [f"owner/pkg{index:02}" for index in range(25)]
        listed = render({"status": "repos_list", "groups": {"first": repositories[:15], "second": repositories[15:]}, "count": 25})
        self.assertIn("owner/pkg19", listed)
        self.assertNotIn("owner/pkg20", listed)
        self.assertIn("5 more group entries; use --json", listed)
        updated = render({"status": "repos_updated", "group": "all", "repositories": repositories})
        self.assertNotIn("owner/pkg20", updated)
        self.assertIn("5 more repositories", updated)
        tasks = [{"task_id": f"{index:024x}", "repository": repository, "files": ["pyproject.toml"]}
                 for index, repository in enumerate(repositories)]
        campaign = render({"status": "campaign_prepared", "tasks": tasks, "dry_run": True})
        self.assertIn("owner/pkg19", campaign)
        self.assertNotIn("owner/pkg20", campaign)
        self.assertIn("5 more tasks; use --json", campaign)

    def test_first_run_and_synthetic_demo_have_concrete_next_steps(self):
        initialized = render({"status": "initialized", "config": "C:/work/oss-sweep.toml"})
        for value in ("C:/work/oss-sweep.toml", "python -m oss_sweep demo", "python -m oss_sweep doctor"):
            self.assertIn(value, initialized)
        demo = render({"status": "demo_ready", "task": "example task.json", "result": "result.json"})
        for value in ("Synthetic", "Zero model calls", "example task.json", "import-result", "--result"):
            self.assertIn(value, demo)

    def test_dry_run_shows_estimate_fit_and_no_inference(self):
        text = render({"status": "dry_run", "provider": "ollama", "model": "local-model", "would_fit_budget": False,
                       "reservation_estimate": {"tokens": 12345, "microusd": 1234, "jobs": 1}})
        for value in ("Zero model calls", "12,345", "$0.001234", "budget: no", "local-model"):
            self.assertIn(value, text)
        self.assertNotIn("microusd", text)

    def test_task_output_is_readable_and_does_not_dump_source(self):
        text = render({"status": "task_prepared", "repository": "owner/repo", "task": "task.json", "target": "3.15",
                       "files": [{"path": "lib.py", "content": "DO NOT PRINT SOURCE"}], "omitted_count": 2})
        for value in ("owner/repo", "3.15", "lib.py", "partial", 'review "task.json" --dry-run'):
            self.assertIn(value, text)
        self.assertNotIn("DO NOT PRINT SOURCE", text)
        exported = render({"status": "task_exported", "prompt": "prompt.txt"})
        self.assertIn("prompt.txt", exported)
        self.assertIn("untracked", exported)

    def test_proposal_usage_and_validation_are_not_overstated(self):
        text = render({"status": "proposal_saved", "report": "report.json", "diff": "proposed.diff",
                       "diff_check": {"status": "matches_snapshot"},
                       "usage": {"tracked": True, "total_tokens": 1500, "microusd": 120000}})
        for value in ("report.json", "proposed.diff", "bounded snapshot", "have not run", "1,500", "$0.12"):
            self.assertIn(value, text)
        failed = render({"status": "provider_error", "report": "report.json", "error": "Connection refused",
                         "usage": {"tracked": True, "accounting": "full_reservation_charged_usage_unknown"}})
        for value in ("Connection refused", "conservatively", "doctor", "report.json"):
            self.assertIn(value, failed)
        invalid = render({"status": "invalid_result", "report": "report.json", "diff_check": {"status": "invalid", "detail": "Old text mismatch"}})
        self.assertIn("Old text mismatch", invalid)
        self.assertIn("Next:", invalid)

    def test_saved_proposals_show_bounded_summary_and_risks_for_review(self):
        text = render({"status": "proposal_saved", "report": "report.json", "diff": "proposed.diff",
                       "summary": "Fix fractional averages", "risks": ["First risk", "Second risk", "Third risk", "Fourth risk"],
                       "diff_check": {"status": "matches_snapshot"}})
        self.assertIn("Summary: Fix fractional averages", text)
        self.assertIn("Risk: Third risk", text)
        self.assertNotIn("Fourth risk", text)
        self.assertIn("Inspect the saved report and proposed diff", text)
        self.assertNotIn("import-result --help", text)
        worker = render({"status": "worker_finished", "processed": 1, "results": [{"id": "a" * 24, "status": "completed", "summary": "Proposed a regression fix"}]})
        self.assertIn("Summary: Proposed a regression fix", worker)

    def test_repository_rows_and_coverage_are_readable_and_bounded(self):
        text = render({"query": "language:Python", "incomplete_results": True, "coverage": "Bounded search.",
                       "repositories": [{"repository": "small/project", "language": "Python", "stars": 12, "description": "x" * 200}]})
        for value in ("1. small/project", "Python", "12 stars", "Bounded search", "incomplete"):
            self.assertIn(value, text)
        self.assertNotIn("x" * 81, text)

    def test_budget_uses_usd_and_preserves_small_amounts(self):
        amounts = {"tokens": 1500, "microusd": 1, "jobs": 2}
        text = render({"period_start": "2026-11-09T00:00:00+00:00", "period_end": "2026-11-16T00:00:00+00:00",
                       "caps": amounts, "used": amounts, "reserved": amounts, "remaining": amounts})
        for value in ("Monday", "2026-11-09", "Used", "Reserved", "Remaining", "1,500", "$0.000001", "Jobs"):
            self.assertIn(value, text)
        self.assertNotIn("microusd", text)

    def test_setup_errors_and_diagnostics_offer_commands(self):
        self.assertIn("python -m oss_sweep init", render({"status": "error", "error": "Config file not found"}))
        self.assertIn("python -m oss_sweep budget", render({"status": "error", "error": "Weekly budget exceeded: tokens"}))
        text = render({"status": "diagnostics", "ready": False, "checks": [{"name": "Provider", "status": "needs_setup",
                       "message": "Choose a model", "next_command": "python -m oss_sweep init"}]})
        for value in ("Provider", "Choose a model", "Ready for model calls: no", "python -m oss_sweep init"):
            self.assertIn(value, text)

    def test_actual_diagnostic_contract_shows_actions_and_first_failure(self):
        text = render({"status": "setup_needed", "ready_for_inference": False, "checks": [
            {"name": "configuration", "status": "ok", "message": "Configuration valid"},
            {"name": "ollama_model", "status": "error", "message": "Model missing", "next_step": "Run: ollama pull selected-model"},
            {"name": "provider", "status": "warning", "message": "Review settings", "next_step": "Run: python -m oss_sweep configure --help"}]})
        self.assertIn("Ready for model calls: no", text)
        self.assertIn("ollama pull selected-model", text)
        self.assertIn("configure --help", text)
        self.assertTrue(text.endswith("Next: ollama pull selected-model"))
        missing = render({"status": "setup_needed", "ready_for_inference": False, "checks": [
            {"name": "configuration", "status": "error", "message": "No worker configuration was found.", "next_step": "Run: python -m oss_sweep init"}]})
        self.assertTrue(missing.endswith("Next: python -m oss_sweep init"))
        self.assertNotIn("oss_sweep demo", missing)
        ready = render({"status": "ready", "ready_for_inference": True, "checks": [{"name": "model", "status": "ok", "message": "Installed"}]})
        self.assertIn("Ready for model calls: yes", ready)
        self.assertTrue(ready.endswith("Next: python -m oss_sweep prepare --help"))

    def test_configure_and_complete_demo_show_useful_next_steps(self):
        configured = render({"status": "configured", "config": "oss-sweep.toml", "provider": "ollama", "model": "chosen-model"})
        for value in ("Configuration updated", "oss-sweep.toml", "chosen-model", "No inference", "python -m oss_sweep doctor"):
            self.assertIn(value, configured)
        demo = render({"status": "demo_ready", "task": "task.json", "result": "result.json", "report": "report.json", "diff": "proposed.diff",
                       "diff_check": {"status": "matches_snapshot"}})
        for value in ("report.json", "proposed.diff", "synthetic snapshot", "Zero model calls", "does not validate a real repository"):
            self.assertIn(value, demo)
        self.assertNotIn("import-result", demo)

    def test_worker_preview_shows_aggregate_budget_before_task_list(self):
        text = render({"status": "worker_preview", "tasks": [{"id": "a" * 24, "repository": "small/project"}],
                       "totals": {"tokens": 15432, "microusd": 123456, "jobs": 1}, "would_fit_budget": False,
                       "counts": {"queued": 1, "running": 0, "failed": 0}, "calls_made": 0})
        for value in ("Worker preview", "Aggregate reservation", "15,432", "$0.123456", "1 job", "budget: no", "Zero model calls", "a" * 24, "small/project"):
            self.assertIn(value, text)
        self.assertNotIn("running 0", text)
        self.assertNotIn("failed 0", text)

    def test_queue_ids_and_empty_queue_commands_are_actionable(self):
        identity = "0123456789abcdef01234567"
        queued = render({"status": "queue_list", "tasks": [{"id": identity, "repository": "small/project", "status": "queued"}],
                         "counts": {"queued": 1, "completed": 0, "failed": 0}})
        self.assertIn(identity, queued)
        self.assertIn("small/project", queued)
        self.assertNotIn("completed 0", queued)
        self.assertNotIn("failed 0", queued)
        for event in ({"status": "queue_list", "tasks": [], "counts": {"queued": 0}, "next_command": "python -m oss_sweep worker --dry-run"},
                      {"status": "worker_preview", "tasks": [], "totals": {"tokens": 0, "microusd": 0, "jobs": 0}, "would_fit_budget": True, "next_command": "python -m oss_sweep worker"}):
            text = render(event)
            self.assertTrue(text.endswith("Next: python -m oss_sweep prepare --help"))
            self.assertNotIn("Next: python -m oss_sweep worker", text)
        worker = render({"status": "worker_finished", "processed": 0, "results": [], "counts": {"queued": 0}})
        self.assertNotIn("python -m oss_sweep tasks", worker)
        self.assertIn("python -m oss_sweep queue", worker)

    def test_queue_worker_and_unknown_events_do_not_dump_raw_json(self):
        for event in ({"status": "queued", "repository": "owner/repo"},
                      {"status": "queue_list", "tasks": [{"repository": "owner/repo", "status": "queued"}]},
                      {"status": "worker_finished", "processed": 2, "stop_reason": "budget_exceeded", "counts": {"queued": 2}, "results": [{"id": "owner/repo", "report": "report.json"}]},
                      {"status": "new_event", "details": {"message": "owner/repo"}}):
            text = render(event)
            self.assertIn("owner/repo", text)
            self.assertNotIn('{"', text)
        queued = render({"status": "enqueued", "tasks": [{"id": "abc", "status": "queued", "already_present": True}], "next_command": "python -m oss_sweep worker --max-tasks 1"})
        self.assertIn("already present", queued)
        self.assertIn("worker --max-tasks 1", queued)

    def test_sensitive_fields_are_hidden_recursively_and_controls_removed(self):
        event = {"status": "unknown", "message": "normal \x1b[31mtext\x1b[0m\x00\u202e",
                 "secret": "private-value", "token": "bearer-value", "nested": {"api_key": "api-value", "accessToken": "access-value",
                 "details": [{"refresh_token": "refresh-value", "safe": "fine"}]}}
        text = render(event)
        for value in ("private-value", "bearer-value", "api-value", "access-value", "refresh-value", "api_key", "accessToken", "\x1b", "\x00", "\u202e"):
            self.assertNotIn(value, text)
        self.assertIn("normal text", text)
        self.assertIn("fine", text)
        repeated = render({"status": "error", "error": "Do not print private-value", "api_key": "private-value"})
        self.assertNotIn("private-value", repeated)


if __name__ == "__main__":
    unittest.main()
