#!/usr/bin/env python3
"""Synthetic fixtures only: no Rekor, GitHub or registry requests."""
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("monitor", ROOT / "scripts/rekor_digest_check.py")
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)
SAN = "https://github.com/ConductorOne/github-workflows/.github/workflows/release.yaml@refs/tags/v4"
DIGEST = "a" * 64
NOW = 1700000000


def workflow_errors(workflow):
    errors = []
    if workflow["permissions"] != {"contents": "read", "actions": "read"}:
        errors.append("unexpected permissions")
    job = workflow["jobs"]["monitor"]
    if job["if"] != "github.ref == 'refs/heads/main'":
        errors.append("must run only on main")
    for step in job["steps"]:
        action = step.get("uses", "")
        if action and not action.startswith("./") and not re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40}", action):
            errors.append("mutable action")
    env = job["env"]
    if env["GOTOOLCHAIN"] != "local" or env["GOFLAGS"] != "-mod=readonly" or env["GOSUMDB"] != "sum.golang.org":
        errors.append("unprotected tool installation")
    if env["MONITOR_VERSION"] != "v0.0.0-20261019132539-47017b2379cb":
        errors.append("mutable monitor")
    restore = next(step for step in job["steps"] if step.get("id") == "restore")
    required_selection = ("actions/artifacts?name=rekor-monitor-state&per_page=100",
                          ".expired == false", '.workflow_run.head_branch == "main"',
                          "sort_by(.created_at)", ".workflow_run.id", "--paginate", "--slurp",
                          "actions/workflows/rekor-monitor.yaml", ".workflow_id")
    if "gh run list" in restore["run"] or any(part not in restore["run"] for part in required_selection):
        errors.append("state must come from the newest valid artifact of this main-branch workflow")
    state_check = next((step for step in job["steps"] if step.get("id") == "state"), None)
    upload = next(step for step in job["steps"] if (step.get("with") or {}).get("name") == "rekor-monitor-state")
    if state_check is None or state_check.get("if") != "always()":
        errors.append("state completeness must be checked even after failure")
    if upload.get("if") != "always() && steps.state.outputs.state_complete == 'true'":
        errors.append("incomplete state must not be uploaded")
    steps = job["steps"]
    preflight = next((step for step in steps if step.get("name") == "Check committed Fulcio trust against TUF"), None)
    scan = next(step for step in steps if step.get("name") == "Verify checkpoint and scan identities")
    if (preflight is None or "if" in preflight or "fulcio-preflight" not in preflight.get("run", "")
            or steps.index(preflight) >= min(steps.index(scan), steps.index(restore))):
        errors.append("Fulcio preflight must run unconditionally before scan/checkpoint writes")
    return errors


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.entry = {"uuid": "fixture", "index": 42, "kind": "hashedrekord", "digest": DIGEST,
                      "integrated_time": NOW, "identity": {
                          "subjectAlternativeName": SAN, "issuer": monitor.ISSUER,
                          "sourceRepositoryURI": "https://github.com/ConductorOne/example",
                          "sourceRepositoryRef": "refs/tags/v1.2.3", "sourceRepositoryDigest": "c" * 40,
                          "sourceRepositoryVisibilityAtSigning": "public",
                          "runInvocationURI": "https://github.com/ConductorOne/example/actions/runs/123/attempts/1"}}
        self.run = {"repository": {"full_name": "ConductorOne/example"}, "head_sha": "c" * 40,
                    "status": "completed", "run_started_at": "2023-11-14T22:00:00Z",
                    "updated_at": "2023-11-14T22:20:00Z",
                    "referenced_workflows": [{"path": SAN.removeprefix("https://github.com/").replace("@refs/tags/v4", "@v4"), "ref": "refs/tags/v4"}]}
        self.manifest = {"org": "ConductorOne", "name": "example", "semver": "v1.2.3",
                         "assets": {"archive": {"sha256": DIGEST}}, "images": {}}
        self.index = {"semvers": {"v1.2.3": {"manifest": monitor.DIST + "/releases/ConductorOne/example/v1.2.3/manifest.json"}}}
        self.catalog = {"catalogs": {"ConductorOne/example": {"hidden": False}}}

    def get(self, url):
        if url.startswith(monitor.GITHUB):
            return json.dumps(self.run).encode()
        if url == monitor.DIST + "/index.json":
            return json.dumps(self.catalog).encode()
        if url.endswith("/example/index.json"):
            return json.dumps(self.index).encode()
        if url.endswith("/v1.2.3/manifest.json"):
            return json.dumps(self.manifest).encode()
        raise AssertionError("unexpected network boundary: " + url)

    def evaluate(self, entry=None, state=None, now=NOW):
        return monitor.evaluate(entry or self.entry, state if state is not None else {}, now, self.get)

    def test_match_and_replay_are_separate_verdicts(self):
        row = self.evaluate()
        self.assertEqual((row["status"], row["run_identity_match"], row["artifact_authorized"]),
                         ("MATCHED", "MATCH", "AUTHORIZED"))
        entry = dict(self.entry, digest="b" * 64)
        state = {"first_seen": {"fixture": NOW - monitor.WINDOW}}
        row = self.evaluate(entry, state)
        self.assertEqual((row["status"], row["run_identity_match"], row["artifact_authorized"]),
                         ("ANOMALY", "MATCH", "UNRECORDED"))

    def test_missing_run_and_unpinned_workflow_are_anomalies(self):
        def missing(url):
            if url.startswith(monitor.GITHUB):
                raise HTTPError(url, 404, "missing", {}, None)
            return self.get(url)
        row = monitor.evaluate(self.entry, {}, NOW, missing)
        self.assertEqual(row["status"], "ANOMALY")
        private = copy.deepcopy(self.entry)
        private["identity"]["sourceRepositoryVisibilityAtSigning"] = "private"
        self.assertEqual(monitor.evaluate(private, {}, NOW, missing)["status"], "UNKNOWN")
        entry = copy.deepcopy(self.entry)
        entry["identity"]["subjectAlternativeName"] = SAN.replace("refs/tags/v4", "refs/heads/untrusted")
        self.assertEqual(self.evaluate(entry)["status"], "ANOMALY")
        self.run["referenced_workflows"] = []
        self.assertEqual(self.evaluate()["status"], "ANOMALY")

    def test_unknown_run_still_checks_artifact_authorization(self):
        for missing in ("runInvocationURI", "sourceRepositoryDigest"):
            entry = copy.deepcopy(self.entry)
            entry["identity"].pop(missing)
            with self.subTest(missing=missing):
                row = self.evaluate(entry)
                self.assertEqual((row["status"], row["run_identity_match"], row["artifact_authorized"]),
                                 ("UNKNOWN", "UNKNOWN", "AUTHORIZED"))
                entry["digest"] = "b" * 64
                state = {}
                self.assertEqual(self.evaluate(entry, state)["status"], "PENDING")
                row = self.evaluate(entry, state, NOW + monitor.WINDOW)
                self.assertEqual((row["status"], row["run_identity_match"], row["artifact_authorized"]),
                                 ("ANOMALY", "UNKNOWN", "UNRECORDED"))

    def test_unknown_run_preserves_image_budget(self):
        entry = copy.deepcopy(self.entry)
        entry["identity"].pop("runInvocationURI")
        entry["digest"] = "b" * 64
        self.manifest["images"] = {
            "public": {"uri": "public.ecr.aws/example/image@sha256:" + DIGEST, "isIndex": True}}
        state = {"first_seen": {"fixture": NOW - monitor.WINDOW, "other": NOW - monitor.WINDOW}}
        self.assertEqual(self.evaluate(entry, state)["status"], "UNKNOWN")
        self.assertEqual(self.evaluate(entry, state)["status"], "UNKNOWN")
        row = self.evaluate(dict(entry, uuid="other", digest="d" * 64), state)
        self.assertEqual((row["status"], row["run_identity_match"], row["artifact_authorized"]),
                         ("ANOMALY", "UNKNOWN", "UNRECORDED"))

    def test_unreadable_private_run_does_not_hide_artifact_anomaly(self):
        entry = copy.deepcopy(self.entry)
        entry["identity"]["sourceRepositoryVisibilityAtSigning"] = "private"
        entry["digest"] = "b" * 64
        def missing_run(url):
            if url.startswith(monitor.GITHUB):
                raise HTTPError(url, 404, "missing", {}, None)
            return self.get(url)
        code, row, state = self.adapter_lookup(missing_run, monitor.WINDOW, entry)
        self.assertEqual((code, row["status"], row["run_identity_match"], row["artifact_authorized"]),
                         (1, "ANOMALY", "UNKNOWN", "UNRECORDED"))
        self.assertEqual(state["pending"], [])

    def test_inflight_and_unrecorded_digest_have_bounded_pending_window(self):
        self.run["status"] = "in_progress"
        state = {}
        self.assertEqual(self.evaluate(state=state)["status"], "PENDING")
        self.assertEqual(self.evaluate(state=state, now=NOW + monitor.WINDOW)["status"], "ANOMALY")
        self.run["status"] = "completed"
        self.assertEqual(self.evaluate(state=state, now=NOW + monitor.WINDOW)["status"], "MATCHED")
        self.manifest["assets"] = {}
        state = {}
        self.assertEqual(self.evaluate(state=state)["status"], "PENDING")
        self.manifest["assets"] = {"archive": {"sha256": DIGEST}}
        self.assertEqual(self.evaluate(state=state, now=NOW + 3600)["status"], "MATCHED")

    def test_opaque_image_budget_is_per_release_and_unique_hash(self):
        self.manifest["images"] = {
            "public": {"uri": "public.ecr.aws/example/image@sha256:" + DIGEST, "isIndex": True},
            "lambda": {"uri": "123.dkr.ecr.us-west-2.amazonaws.com/image@sha256:" + DIGEST, "isIndex": True}}
        state = {"first_seen": {"one": NOW - monitor.WINDOW, "two": NOW - monitor.WINDOW}}
        one = dict(self.entry, uuid="one", digest="b" * 64)
        two = dict(self.entry, uuid="two", digest="d" * 64)
        self.assertEqual(self.evaluate(one, state)["status"], "UNKNOWN")
        self.assertEqual(self.evaluate(one, state)["status"], "UNKNOWN", "duplicate must not consume another slot")
        self.assertEqual(self.evaluate(two, state)["status"], "ANOMALY")
        self.assertEqual(len(state["unmatched_hashes"]["ConductorOne/example@v1.2.3"]), 2)

    def test_no_invented_joins_or_payload_digest_aliases(self):
        for kind in ("dsse", "intoto"):
            row = self.evaluate(dict(self.entry, kind=kind))
            self.assertEqual((row["status"], row["artifact_authorized"]), ("UNKNOWN", "UNKNOWN"))
        self.catalog["catalogs"] = {}
        self.assertEqual(self.evaluate()["status"], "UNKNOWN")
        self.setUp()
        original = self.get
        def hidden(url):
            if url.endswith("/example/index.json"):
                raise HTTPError(url, 403, "hidden", {}, None)
            return original(url)
        self.assertEqual(monitor.evaluate(self.entry, {}, NOW, hidden)["status"], "UNKNOWN")
        entry = copy.deepcopy(self.entry)
        entry["identity"].pop("runInvocationURI")
        self.assertEqual(self.evaluate(entry)["status"], "UNKNOWN")
        row = self.evaluate(dict(self.entry, error="UNAUTHENTICATED-SAN"))
        self.assertEqual((row["status"], row["run_identity_match"]), ("INFORMATIONAL", "UNKNOWN"))
        self.assertEqual(self.evaluate(dict(self.entry, error="invalid inclusion proof"))["status"], "MONITOR-ERROR")

    def test_manifest_bytes_and_archive_hashes_are_authorized_not_image_digests(self):
        release, status, _ = monitor.release_data(self.entry["identity"], self.get)
        self.assertEqual(status, "READY")
        raw = json.dumps(self.manifest).encode()
        self.assertIn(monitor.hashlib.sha256(raw).hexdigest(), release["digests"])
        self.assertIn(DIGEST, release["digests"])

    def test_repeated_old_checkpoint_and_new_note_signature(self):
        checkpoint = "origin\\n10\\nroot\\n\\n— signer signature"
        state, stale = monitor.checkpoint_progress(checkpoint, {}, NOW)
        self.assertFalse(stale)
        _, stale = monitor.checkpoint_progress(checkpoint.replace("signature", "new-signature"), state, NOW + 7201)
        self.assertTrue(stale)
        _, stale = monitor.checkpoint_progress(checkpoint.replace("10", "11"), state, NOW + 7201)
        self.assertFalse(stale)
        with self.assertRaises(ValueError):
            monitor.checkpoint_progress(checkpoint, state, NOW - 1)

    def test_adapter_preserves_pending_across_actual_helper_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            state = directory / "state"
            state.mkdir()
            (state / "checkpoint.txt").write_text("origin\\n10\\nroot\\n")
            (state / "diagnostics.log").write_text("Certificate chain for log entry (UUID: fixture) could not be verified\n")
            observations = state / "identities.jsonl"
            observations.write_text(json.dumps({"UUID": "fixture", "Index": 42}) + "\n")
            helper = directory / "helper"
            helper.write_text("#!/usr/bin/env python3\nimport json,sys\nfor line in sys.stdin:\n print(" + repr(json.dumps(self.entry)) + ")\n")
            helper.chmod(0o755)
            argv = ["monitor", "--state-dir", str(state), "--identities", str(observations),
                    "--entry-helper", str(helper), "--bootstrap"]
            self.run["status"] = "in_progress"
            with patch.object(sys, "argv", argv), patch.object(monitor, "fetch", self.get), patch.object(monitor.time, "time", return_value=NOW), redirect_stdout(io.StringIO()):
                self.assertEqual(monitor.main(), 0)
            saved = json.loads((state / "reconciliation.json").read_text())
            self.assertEqual(saved["pending"][0]["UUID"], "fixture")
            self.assertEqual(observations.read_text(), "")
            self.run["status"] = "completed"
            with patch.object(sys, "argv", argv[:-1]), patch.object(monitor, "fetch", self.get), patch.object(monitor.time, "time", return_value=NOW+3600), redirect_stdout(io.StringIO()):
                self.assertEqual(monitor.main(), 0)
            self.assertEqual(json.loads((state / "report.json").read_text())["entries"][0]["status"], "MATCHED")
            self.assertEqual(json.loads((state / "reconciliation.json").read_text())["pending"], [])
            diagnostic = json.loads((state / "report.json").read_text())["unauthenticated_san_diagnostics"]
            self.assertEqual((diagnostic["label"], diagnostic["status"], diagnostic["count"]), ("UNAUTHENTICATED-SAN", "INFORMATIONAL", 1))
            # Failure after scan must retain the raw observation for the next run.
            observations.write_text(json.dumps({"UUID": "fixture", "Index": 42}) + "\n")
            helper.write_text("#!/bin/sh\nexit 1\n")
            with patch.object(sys, "argv", argv[:-1]), self.assertRaises(subprocess.CalledProcessError):
                monitor.main()
            self.assertIn("fixture", observations.read_text())

    def adapter_lookup(self, get, age=0, entry=None):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            (directory / "checkpoint.txt").write_text("origin\\n10\\nroot\\n")
            (directory / "reconciliation.json").write_text(json.dumps({"first_seen": {"fixture": NOW - age}}))
            observations = directory / "identities.jsonl"
            observations.write_text(json.dumps({"UUID": "fixture", "Index": 42}) + "\n")
            helper = directory / "helper"
            helper.write_text("#!/usr/bin/env python3\nprint(" + repr(json.dumps(entry or self.entry)) + ")\n")
            helper.chmod(0o755)
            argv = ["monitor", "--state-dir", str(directory), "--identities", str(observations),
                    "--entry-helper", str(helper)]
            with patch.object(sys, "argv", argv), patch.object(monitor, "fetch", get), patch.object(monitor.time, "time", return_value=NOW), redirect_stdout(io.StringIO()):
                code = monitor.main()
            return code, json.loads((directory / "report.json").read_text())["entries"][0], json.loads((directory / "reconciliation.json").read_text())

    def test_http_lookup_failures_expire_with_reason_and_failure_exit(self):
        for boundary in ("run", "release"):
            for status in ((403, 429, 500, 503, 401, 302) if boundary == "run" else (404, 429, 500, 503, 401, 302)):
                def unavailable(url):
                    if (boundary == "run") == url.startswith(monitor.GITHUB):
                        raise HTTPError(url, status, "fixture unavailable", {}, None)
                    return self.get(url)
                for age in (0, monitor.WINDOW - 1, monitor.WINDOW, monitor.WINDOW + 1):
                    with self.subTest(boundary=boundary, status=status, age=age):
                        code, row, state = self.adapter_lookup(unavailable, age)
                        expired = age >= monitor.WINDOW
                        self.assertEqual(code, 1 if expired else 0)
                        self.assertEqual(row["status"], "ANOMALY" if expired else "UNKNOWN")
                        if boundary == "run":
                            self.assertEqual(row["artifact_authorized"], "AUTHORIZED")
                        self.assertEqual(row["reason"], f"{boundary} lookup unavailable ({status})")
                        self.assertEqual(bool(state["pending"]), not expired)
                        if not expired:
                            self.assertEqual(state["first_seen"]["fixture"], NOW - age)

    def test_permanent_unknowns_do_not_expire_or_consume_image_budget(self):
        def forbidden_release(url):
            if url.startswith(monitor.DIST):
                raise HTTPError(url, 403, "hidden", {}, None)
            return self.get(url)
        def missing_run(url):
            if url.startswith(monitor.GITHUB):
                raise HTTPError(url, 404, "missing", {}, None)
            return self.get(url)
        private = copy.deepcopy(self.entry)
        private["identity"]["sourceRepositoryVisibilityAtSigning"] = "private"
        for get, entry, reason in ((forbidden_release, self.entry, "release catalog not readable (403)"),
                                   (missing_run, private, "run not readable for source not public at signing (404)")):
            code, row, state = self.adapter_lookup(get, monitor.WINDOW + 1, entry)
            self.assertEqual((code, row["status"], row["reason"]), (0, "UNKNOWN", reason))
            self.assertNotIn("unmatched_hashes", state)
        self.catalog["catalogs"]["ConductorOne/example"]["hidden"] = True
        code, row, _ = self.adapter_lookup(self.get, monitor.WINDOW + 1)
        self.assertEqual((code, row["status"]), (0, "UNKNOWN"))
        code, row, _ = self.adapter_lookup(missing_run)
        self.assertEqual((code, row["status"]), (1, "ANOMALY"))

    def test_malformed_lookup_response_fails_process_at_any_age(self):
        """A malformed lookup response (KeyError/ValueError) must fail the process, not become UNKNOWN."""
        for error_type in ("KeyError", "ValueError"):
            for age in (0, monitor.WINDOW + 1):
                with self.subTest(error_type=error_type, age=age):
                    with tempfile.TemporaryDirectory() as directory:
                        directory = Path(directory)
                        (directory / "checkpoint.txt").write_text("origin\n10\nroot\n")
                        (directory / "reconciliation.json").write_text(json.dumps({"first_seen": {"fixture": NOW - age}}))
                        observations = directory / "identities.jsonl"
                        observations.write_text(json.dumps({"UUID": "fixture", "Index": 42}) + "\n")
                        helper = directory / "helper"
                        helper.write_text("#!/usr/bin/env python3\nprint(" + repr(json.dumps(self.entry)) + ")\n")
                        helper.chmod(0o755)
                        # Run the monitor as a subprocess with a fetch that raises the malformed-response error.
                        runner = directory / "run.py"
                        runner.write_text(
                            "import sys, json\n"
                            "sys.path.insert(0, " + repr(str(ROOT / "scripts")) + ")\n"
                            "import rekor_digest_check as monitor\n"
                            "def broken(url):\n"
                            "    raise " + error_type + "(" + repr("fixture malformed") + ")\n"
                            "monitor.fetch = broken\n"
                            "monitor.time.time = lambda: " + repr(NOW) + "\n"
                            "sys.argv = ['monitor', '--state-dir', " + repr(str(directory)) + ", '--identities', " + repr(str(observations)) + ", '--entry-helper', " + repr(str(helper)) + "]\n"
                            "monitor.main()\n"
                        )
                        result = subprocess.run(["python3", str(runner)], capture_output=True, text=True)
                        self.assertNotEqual(result.returncode, 0, f"{error_type} at age={age} must fail the process")
                        self.assertIn(error_type, result.stderr)

    def test_lookup_exceptions_still_emit_unknown_rows_and_network_fails(self):
        for error in (URLError("fixture offline"), KeyError("fixture missing field"), ValueError("fixture malformed JSON")):
            def broken(url):
                raise error
            if isinstance(error, URLError):
                code, row, state = self.adapter_lookup(broken)
                self.assertEqual(code, 1)
                self.assertEqual(row["status"], "UNKNOWN")
                self.assertIn(str(error), row["reason"])
                self.assertEqual(state["pending"][0]["UUID"], "fixture")
            else:
                with self.assertRaises(type(error)):
                    self.adapter_lookup(broken)

    def test_fulcio_preflight_runs_with_zero_observations_and_propagates_failure(self):
        workflow = json.loads(subprocess.check_output(["yq", ".", str(ROOT / ".github/workflows/rekor-monitor.yaml")], text=True))
        self.assertEqual(workflow_errors(workflow), [])
        steps = workflow["jobs"]["monitor"]["steps"]
        preflight = next(step for step in steps if step.get("name") == "Check committed Fulcio trust against TUF")
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code), tempfile.TemporaryDirectory() as directory:
                directory = Path(directory)
                (directory / "identities.jsonl").touch()
                helper = directory / "rekor-entry"
                helper.write_text(f'#!/bin/sh\n[ "$1" = fulcio-preflight ] || exit 99\ntouch preflight-called\nexit {exit_code}\n')
                helper.chmod(0o755)
                result = subprocess.run(["bash", "-c", preflight["run"]], cwd=directory,
                                        env=dict(os.environ, RUNNER_TEMP=str(directory)), capture_output=True)
                self.assertEqual(result.returncode, exit_code)
                self.assertTrue((directory / "preflight-called").exists())
                self.assertFalse((directory / "checkpoint.txt").exists())
        for mutation in ("conditional", "after scan", "missing"):
            changed = copy.deepcopy(workflow)
            changed_steps = changed["jobs"]["monitor"]["steps"]
            item = next(step for step in changed_steps if step.get("name") == preflight["name"])
            if mutation == "conditional":
                item["if"] = "hashFiles('monitor-state/identities.jsonl') != ''"
            else:
                changed_steps.remove(item)
                if mutation == "after scan":
                    changed_steps.append(item)
            self.assertTrue(workflow_errors(changed))

    def test_network_boundary_does_not_forward_credentials_or_follow_redirects(self):
        requests = []
        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                self_test.assertEqual(timeout, 30)
                return io.BytesIO(b"{}")
        self_test = self
        with patch.object(monitor, "build_opener", return_value=Opener()), patch.dict(os.environ, GH_TOKEN="fixture-token"):
            monitor.fetch(monitor.GITHUB + "/repos/ConductorOne/example/actions/runs/123")
            monitor.fetch(monitor.DIST + "/index.json")
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer fixture-token")
        self.assertIsNone(requests[1].get_header("Authorization"))
        self.assertIsNone(monitor.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.test/"))
        for url in ("http://api.github.com/", "https://api.github.com.evil/"):
            with self.assertRaises(ValueError):
                monitor.fetch(url)

    def test_workflow_pins_identity_config_and_negative_controls(self):
        workflow = json.loads(subprocess.check_output(["yq", ".", str(ROOT / ".github/workflows/rekor-monitor.yaml")], text=True))
        self.assertEqual(workflow_errors(workflow), [])
        self.assertIn("schedule", workflow["on"])
        for field, value in (("GOSUMDB", "off"), ("MONITOR_VERSION", "latest")):
            changed = copy.deepcopy(workflow)
            changed["jobs"]["monitor"]["env"][field] = value
            self.assertTrue(workflow_errors(changed))
        changed = copy.deepcopy(workflow)
        changed["jobs"]["monitor"]["steps"][0]["uses"] = "actions/checkout@v5"
        self.assertTrue(workflow_errors(changed))
        config = json.loads(subprocess.check_output(["yq", ".", str(ROOT / "tools/rekor-monitor.yaml")], text=True))
        for identity in monitor.PINNED:
            matches = [item for item in config["monitoredValues"]["certIdentities"] if re.fullmatch(item["certSubject"], identity)]
            self.assertEqual(len(matches), 1)
            self.assertTrue(re.fullmatch(matches[0]["issuers"][0], monitor.ISSUER))
            self.assertFalse(re.fullmatch(matches[0]["certSubject"], identity.replace("github.com/", "github.com.evil/")))
        self.assertEqual(config["caRootsFile"], "tools/rekor-fulcio-roots.pem")
        self.assertEqual(config["caIntermediatesFile"], "tools/rekor-fulcio-intermediates.pem")
        restore = next(step for step in workflow["jobs"]["monitor"]["steps"] if step.get("id") == "restore")
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            fake = directory / "gh"
            fake.write_text("#!/bin/sh\nexit 0\n")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=f"{directory}:{os.environ['PATH']}", GITHUB_REPOSITORY="ConductorOne/github-workflows", GITHUB_OUTPUT=str(directory/"output"))
            for bootstrap, expected in (("false", 1), ("true", 0)):
                result = subprocess.run(["bash", "-c", restore["run"]], cwd=directory, env=dict(env, BOOTSTRAP=bootstrap), capture_output=True)
                self.assertEqual(result.returncode, expected)

    def test_restore_survives_artifactless_runs_and_selects_only_valid_state(self):
        workflow = json.loads(subprocess.check_output(["yq", ".", str(ROOT / ".github/workflows/rekor-monitor.yaml")], text=True))
        index = next(index for index, step in enumerate(workflow["jobs"]["monitor"]["steps"])
                     if step.get("id") == "restore")
        restore = workflow["jobs"]["monitor"]["steps"][index]["run"]
        def artifact(run, hour, branch="main", expired=False):
            return {"name": "rekor-monitor-state", "expired": expired,
                    "created_at": f"2026-10-22T{hour}:00:00Z",
                    "workflow_run": {"id": run, "head_branch": branch}}
        fixture = {"pages": [{"artifacts": [artifact(101, "10"), artifact(102, "12", expired=True),
                                             artifact(103, "13", branch="feature"), artifact(104, "14")]},
                             {"artifacts": [artifact(105, "11")]}],
                   "runs": {str(run): {"workflow_id": 999 if run == 104 else 100,
                                       "has_artifact": run not in (102, 900, 901)}
                            for run in (101, 102, 103, 104, 105, 900, 901)},
                   "latest_completed": 900}
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            fake = directory / "gh"
            fake.write_text("""#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
fixture = json.loads(os.environ["RESTORE_FIXTURE"])
args = sys.argv[1:]
if args[0] == "api":
    if "--slurp" in args and "--jq" in args:
        sys.exit("gh does not support combining slurp and jq")
    endpoint = next(arg for arg in args if arg.startswith("repos/"))
    if "/actions/artifacts?" in endpoint:
        payload = fixture["pages"] if "--slurp" in args else fixture["pages"][0]
    elif endpoint.endswith("/actions/workflows/rekor-monitor.yaml"):
        payload = {"id": 100}
    elif "/actions/runs/" in endpoint:
        payload = fixture["runs"][endpoint.rsplit("/", 1)[1]]
    else:
        sys.exit("unexpected API boundary")
    if "--jq" in args:
        subprocess.run(["jq", "-r", args[args.index("--jq") + 1]],
                       input=json.dumps(payload), text=True, check=True)
    else:
        print(json.dumps(payload))
elif args[:2] == ["run", "list"]:
    print(fixture["latest_completed"])
elif args[:2] == ["run", "download"]:
    run = args[2]
    with open("downloads", "a") as output:
        output.write(run + "\\n")
    if fixture["runs"][run].get("download_error"):
        sys.exit("simulated transient download failure")
    if not fixture["runs"][run]["has_artifact"]:
        sys.exit("run has no usable state artifact")
    destination = pathlib.Path(args[args.index("--dir") + 1])
    destination.mkdir(exist_ok=True)
    if not fixture["runs"][run].get("missing_checkpoint"):
        (destination / "checkpoint.txt").write_text("verified-checkpoint")
    if not fixture["runs"][run].get("missing_reconciliation"):
        (destination / "reconciliation.json").write_text("{}")
    if fixture["runs"][run].get("missing_checkpoint") or fixture["runs"][run].get("missing_reconciliation"):
        (destination / "incomplete-only.txt").write_text("must not reach monitor-state")
else:
    sys.exit("unexpected CLI boundary")
""")
            fake.chmod(0o755)
            def execute(script, data, label, bootstrap=False):
                case = directory / label
                case.mkdir()
                environment = dict(os.environ, PATH=f"{directory}:{os.environ['PATH']}",
                                   GITHUB_REPOSITORY="ConductorOne/github-workflows",
                                   GITHUB_OUTPUT=str(case / "output"), RESTORE_FIXTURE=json.dumps(data),
                                   BOOTSTRAP=str(bootstrap).lower())
                result = subprocess.run(["bash", "-c", script], cwd=case, env=environment,
                                        capture_output=True, text=True)
                downloads = (case / "downloads").read_text().splitlines() if (case / "downloads").exists() else []
                return result, downloads
            for latest in (900, 901): # Cancelled and early-failed runs have no state artifact.
                fixture["latest_completed"] = latest
                result, downloads = execute(restore, fixture, f"latest-{latest}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(downloads, ["105"])
            for missing in ("missing_checkpoint", "missing_reconciliation"):
                incomplete = copy.deepcopy(fixture)
                incomplete["pages"][0]["artifacts"].append(artifact(106, "15"))
                incomplete["runs"]["106"] = {"workflow_id": 100, "has_artifact": True, missing: True}
                result, downloads = execute(restore, incomplete, missing)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(downloads, ["106", "105"])
                self.assertIn("::warning::skipping incomplete state artifact from run 106", result.stderr)
                self.assertFalse((directory / missing / "monitor-state/incomplete-only.txt").exists())
                self.assertEqual(list((directory / missing).glob(".rekor-state.*")), [])
            failed_download = copy.deepcopy(fixture)
            failed_download["pages"][0]["artifacts"].append(artifact(106, "15"))
            failed_download["runs"]["106"] = {"workflow_id": 100, "has_artifact": True, "download_error": True}
            for bootstrap in (False, True):
                label = f"download-error-{bootstrap}"
                result, downloads = execute(restore, failed_download, label, bootstrap)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(downloads, ["106"])
                self.assertIn("::error::download failed for run 106", result.stderr)
                case = directory / label
                self.assertEqual(list(case.glob(".rekor-state.*")), [])
                check = next(step for step in workflow["jobs"]["monitor"]["steps"] if step.get("id") == "state")
                output = case / "state-output"
                subprocess.run(["bash", "-c", check["run"]], cwd=case,
                               env=dict(os.environ, GITHUB_OUTPUT=str(output)), check=True)
                self.assertFalse(output.exists(), "failed downloads must not produce upload-ready state")
            old_selection = '''set -euo pipefail
mkdir -p monitor-state
run_id="$(gh run list --repo "$GITHUB_REPOSITORY" --workflow rekor-monitor.yaml --branch main --status completed --limit 1 --json databaseId --jq '.[0].databaseId // empty')"
gh run download "$run_id" --repo "$GITHUB_REPOSITORY" --name rekor-monitor-state --dir monitor-state
'''
            result, downloads = execute(old_selection, fixture, "old-selection")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(downloads, ["901"])
            empty = copy.deepcopy(fixture)
            empty["pages"] = [{"artifacts": []}]
            for bootstrap in (False, True):
                result, downloads = execute(restore, empty, f"empty-{bootstrap}", bootstrap)
                self.assertEqual(result.returncode, 0 if bootstrap else 1)
                self.assertEqual(downloads, [])
            for predicate in (".expired == false", '.workflow_run.head_branch == "main"'):
                changed = copy.deepcopy(workflow)
                changed["jobs"]["monitor"]["steps"][index]["run"] = restore.replace(predicate, "true")
                self.assertTrue(workflow_errors(changed))
            changed = copy.deepcopy(workflow)
            changed["jobs"]["monitor"]["steps"][index]["run"] = old_selection
            self.assertTrue(workflow_errors(changed))

    def test_upload_requires_both_nonempty_state_files(self):
        workflow = json.loads(subprocess.check_output(["yq", ".", str(ROOT / ".github/workflows/rekor-monitor.yaml")], text=True))
        steps = workflow["jobs"]["monitor"]["steps"]
        check = next(step for step in steps if step.get("id") == "state")
        cases = ({}, {"checkpoint.txt": "checkpoint"}, {"reconciliation.json": "{}"},
                 {"checkpoint.txt": "checkpoint", "reconciliation.json": ""},
                 {"checkpoint.txt": "", "reconciliation.json": "{}"},
                 {"checkpoint.txt": "checkpoint", "reconciliation.json": "{}"})
        for files in cases:
            with self.subTest(files=files), tempfile.TemporaryDirectory() as directory:
                directory = Path(directory)
                state = directory / "monitor-state"
                state.mkdir()
                for name, value in files.items():
                    (state / name).write_text(value)
                output = directory / "output"
                subprocess.run(["bash", "-c", check["run"]], cwd=directory,
                               env=dict(os.environ, GITHUB_OUTPUT=str(output)), check=True)
                complete = "state_complete=true" in output.read_text() if output.exists() else False
                self.assertEqual(complete, bool(files.get("checkpoint.txt") and files.get("reconciliation.json")))
        changed = copy.deepcopy(workflow)
        upload = next(step for step in changed["jobs"]["monitor"]["steps"]
                      if (step.get("with") or {}).get("name") == "rekor-monitor-state")
        upload["if"] = "always()"
        self.assertTrue(workflow_errors(changed))


if __name__ == "__main__":
    unittest.main()
