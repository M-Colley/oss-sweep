# Verify one patch in clean processes

Run this command on a disposable test host. Keep the publication coordinator separate. The operator reads both revisions, test fixtures and commands before enabling `--trusted`. Provision a clean Python environment with the required dependencies. Remove credentials, private mounts and network access. Set CPU, memory, process and disk limits on the host. Destroy the environment after testing.

The runner executes real project code. Fresh processes isolate state between checks. They still have the permissions of the test account. The host must provide containment. Keep provider tokens and GitHub credentials off it. Install OSS Sweep from a trusted source outside the test checkout. Start in an empty directory outside that checkout.

## Write the recipe

Use the same UTF-8 JSON file on Linux and Windows. This example tests a function that returned 1 for the mean of 1 and 2. A new test named `test_average.py` arrives with the patch.

```json
{
  "regression": ["python", "-m", "unittest", "test_average"],
  "suite": ["python", "-m", "unittest", "discover"],
  "before_exit": 1,
  "failure": "AssertionError: 1 != 1.5",
  "fixtures": ["test_average.py"],
  "timeout": 60
}
```

Set `failure` to an exact line of diagnostic output from the regression. Choose a symptom that identifies the defect. Setup errors, skipped work and generic test summaries provide insufficient evidence. The runner requires the specified failure code and matching diagnostic line on the base, then exit zero with the diagnostic absent on the patched regression and suite. Inspect the logs for skipped tests and unrelated failures.

For performance work set `"mode": "performance"` and omit `failure` and `before_exit`. The correctness check and full suite must exit zero on both revisions. Collect paired measurements separately using [the performance procedure](PERFORMANCE.md).

The runner accepts Python argument lists starting with `python -m MODULE` or `python SCRIPT.py`. It substitutes its own Python interpreter and launches each command directly. Use relative paths. Provide up to 25 explicit head fixtures for the base regression only. Supported paths include files under `test/`, `tests/` or `fixtures/`, names beginning with `test_` and files ending in `_test.py`. Keep application code out of fixtures. Omit `fixtures` for an existing test that already exercises the issue.

## Execute and review

```sh
python -m oss_sweep.clean_run --checkout CHECKOUT --base BASE_SHA --head HEAD_SHA --recipe recipe.json --output receipt.json --trusted
```

Supply full lowercase commit IDs from the review packet. Choose a new output name outside the checkout. The command reads committed Git blobs. It ignores uncommitted changes, working tree filters and archive substitutions. Each command gets a fresh source directory, home directory, temporary directory and Python process. The test environment contains a minimal path and runtime settings. The command forwards no chat history, model configuration, user site packages or credential variables to tests. It installs no dependencies.

The limits are 20,000 regular files and 128 MiB per revision, a 128 KiB reviewed patch, a 16 KiB recipe and 2 MiB of retained output per stage. The command rejects symlinks, submodules and nonportable paths. Each test command has 60 seconds by default. Choose an integer from 1 through 900 seconds. Time and output limits use process monitoring. The host must enforce hard limits and contain any detached descendants.

A successful command writes `receipt.json` and one combined stdout and stderr log per stage, such as `receipt.json.before.log`. Failure leaves available diagnostic logs without a passing receipt. Inspect logs locally before sharing anything. Use a fresh destination for each retry.

For each required platform copy the receipt’s `run` fields into the corresponding evidence run. Add the reviewed artifact reference in `artifact` and embed the complete receipt object in `clean_receipt`. Keep the original logs and compare their SHA-256 values with `logs_sha256`. Repeat testing after a change to the commits, fixtures or recipe. The [publication coordinator](PUBLICATION.md) checks consistency against the patch and evidence. The operator verifies provenance, observed results and the trustworthiness of the host. Receipts carry no digital signature.
