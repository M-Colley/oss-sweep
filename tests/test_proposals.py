import json
import unittest

from oss_sweep.proposals import MAX_PROPOSAL_BYTES, check_diff, parse_proposal


def task(content="one\ntwo\nthree\n", path="sample.py"):
    return {"files": [{"path": path, "content": content}]}


def edit(body=" one\n-two\n+changed\n three\n", header="@@ -1,3 +1,3 @@\n"):
    return "diff --git a/sample.py b/sample.py\nindex 1234567..abcdef0 100644\n--- a/sample.py\n+++ b/sample.py\n" + header + body


class ProposalTests(unittest.TestCase):
    def test_parser_keeps_only_proposal_fields(self):
        data = {"summary": "A proposed change", "unified_diff": "", "validation_commands": ["echo review only"],
                "risks": [], "tests": "passed", "validated": True, "execution": {"shell": "anything"}}
        result = parse_proposal("```json\n" + json.dumps(data) + "\n```")
        self.assertEqual(set(result), {"summary", "unified_diff", "validation_commands", "risks"})
        self.assertEqual(result["validation_commands"], ["echo review only"])

    def test_parser_rejects_missing_wrong_and_oversize_fields(self):
        good = {"summary": "Proposed", "unified_diff": "", "validation_commands": [], "risks": []}
        for key, value in [("summary", " "), ("summary", None), ("unified_diff", []),
                           ("validation_commands", "pytest"), ("risks", [False])]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                parse_proposal(json.dumps({**good, key: value}))
        for text in ["[]", "{}", "before " + json.dumps(good), "```json\n{}", "x" * (MAX_PROPOSAL_BYTES + 1)]:
            with self.subTest(text=text[:30]), self.assertRaises(ValueError):
                parse_proposal(text)

    def test_exact_edit_and_no_patch(self):
        result = check_diff(task(), edit())
        self.assertEqual(result["status"], "matches_snapshot")
        self.assertEqual(result["files"], ["sample.py"])
        self.assertIn("No patch applied", result["detail"])
        self.assertEqual(check_diff(task(), " \n")["status"], "no_patch")
        self.assertEqual(check_diff(task("one\nOTHER\nthree\n"), edit())["status"], "invalid")

    def test_addition_and_deletion(self):
        addition = "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+one\n+two\n"
        deletion = "diff --git a/sample.py b/sample.py\ndeleted file mode 100644\n--- a/sample.py\n+++ /dev/null\n@@ -1,3 +0,0 @@\n-one\n-two\n-three\n"
        for diff in [addition, deletion, addition + deletion]:
            self.assertEqual(check_diff(task(), diff)["status"], "matches_snapshot")
        self.assertEqual(check_diff(task(path="new.py"), addition)["status"], "invalid")
        self.assertEqual(check_diff(task(), deletion.replace("-three\n", ""))["status"], "invalid")

    def test_unknown_unsafe_and_case_colliding_paths(self):
        for path in ["unknown.py", "../escape.py", "/absolute.py", ".git/config", "Sample.py", "C:/escape.py"]:
            with self.subTest(path=path):
                self.assertEqual(check_diff(task(), edit().replace("sample.py", path))["status"], "invalid")
        snapshot = {"files": task()["files"] + task(path="SAMPLE.py")["files"]}
        self.assertEqual(check_diff(snapshot, edit())["status"], "invalid")
        self.assertEqual(check_diff(task(), edit() + edit())["status"], "invalid")

    def test_new_path_cannot_collide_with_existing_file_or_directory_case(self):
        diff = "diff --git a/pkg/new.py b/pkg/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/pkg/new.py\n@@ -0,0 +1 @@\n+one\n"
        for path in ["pkg", "Pkg/existing.py"]:
            self.assertEqual(check_diff(task(path=path), diff)["status"], "invalid")

    def test_malformed_counts_positions_and_unsupported_formats(self):
        cases = [edit(header="@@ -1,2 +1,3 @@\n"), edit(header="@@ -2,3 +1,3 @@\n"),
                 edit(header="@@ -0,3 +1,3 @@\n"), edit(header="@@ -1,3 +0,3 @@\n"),
                 edit().replace("100644", "100755"), edit().replace("index 1234567..abcdef0 100644\n", "old mode 100644\nnew mode 100755\n"),
                 "GIT binary patch\nanything\n", edit() + "trailing prose\n", edit(body="-one\n+changed\n", header="@@ -1,1 +1,1 @@\n") + "\\ No newline at end of file\nextra\n"]
        for diff in cases:
            with self.subTest(diff=diff[:100]):
                self.assertEqual(check_diff(task(), diff)["status"], "invalid")

    def test_multiple_hunks_use_new_positions(self):
        diff = edit("-one\n+first\n+inserted\n@@ -3 +4 @@\n-three\n+last\n", "@@ -1 +1,2 @@\n")
        self.assertEqual(check_diff(task(), diff)["status"], "matches_snapshot")
        self.assertEqual(check_diff(task(), diff.replace("@@ -3 +4 @@", "@@ -3 +3 @@"))["status"], "invalid")

    def test_newline_markers_and_line_endings_match_exactly(self):
        diff = edit("-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n", "@@ -1 +1 @@\n")
        self.assertEqual(check_diff(task("old"), diff)["status"], "matches_snapshot")
        self.assertEqual(check_diff(task("old\n"), diff)["status"], "invalid")
        self.assertEqual(check_diff(task("one\r\ntwo\r\nthree\r\n"), edit())["status"], "invalid")
        self.assertEqual(check_diff(task(), "x" * (MAX_PROPOSAL_BYTES + 1))["status"], "invalid")


if __name__ == "__main__":
    unittest.main()
