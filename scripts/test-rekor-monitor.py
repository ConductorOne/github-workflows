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
from http.client import HTTPException, IncompleteRead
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
                          ".workflow_run.head_repository_id == .workflow_run.repository_id",
                          "sort_by(.created_at)", ".workflow_run.id", "--paginate", "--slurp",
                          "actions/workflows/rekor-monitor.yaml", ".workflow_id",
                          ".event", ".head_branch", ".head_repository.full_name")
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

    def caller_fixture(self, repository, san):
        entry = copy.deepcopy(self.entry)
        entry["identity"].update(sourceRepositoryURI="https://github.com/" + repository,
                                 runInvocationURI=f"https://github.com/{repository}/actions/runs/123/attempts/1",
                                 subjectAlternativeName=san)
        run = copy.deepcopy(self.run)
        run["repository"]["full_name"] = repository
        workflow, _, ref = san.removeprefix("https://github.com/").rpartition("@")
        run["referenced_workflows"] = [{"path": workflow + "@" + ref, "ref": ref}]
        return entry, run

    def test_authenticated_branch_and_sha_lane_releases_never_alert(self):
        for repository, workflow in (
            ("ConductorOne/baton-github-test", "github-workflows"),
            ("ConductorOne/baton-axiomatic-test", "github-axiomatic-workflows"),
        ):
            for ref in ("refs/heads/test-release", "d" * 40):
                with self.subTest(repository=repository, ref=ref):
                    san = f"https://github.com/ConductorOne/{workflow}/.github/workflows/release.yaml@{ref}"
                    entry, run = self.caller_fixture(repository, san)
                    entry["digest"] = "b" * 64  # Not a production artifact; must not reconcile it.
                    if ref == "d" * 40:
                        del run["referenced_workflows"][0]["ref"]  # Direct SHA calls can omit ref.
                    def get(url):
                        self.assertEqual(url, f"{monitor.GITHUB}/repos/{repository}/actions/runs/123/attempts/1")
                        return json.dumps(run).encode()
                    code, row, state = self.adapter_lookup(get, monitor.WINDOW + 1, entry)
                    self.assertEqual((code, row["status"], row["run_identity_match"], row["artifact_authorized"]),
                                     (0, "LANE", "LANE", "UNKNOWN"))
                    self.assertEqual(state["pending"], [])
                    self.assertEqual(state["first_seen"], {})
                    self.assertNotIn("unmatched_hashes", state)

    def test_lane_exception_requires_own_workflow_and_all_run_evidence(self):
        for repository, workflow in (
            ("ConductorOne/baton-github-test", "github-workflows"),
            ("ConductorOne/baton-axiomatic-test", "github-axiomatic-workflows"),
        ):
            san = f"https://github.com/ConductorOne/{workflow}/.github/workflows/release.yaml@refs/heads/test-release"
            for mutation in ("source-uri", "run-uri", "missing-digest", "repository", "commit",
                             "inflight", "workflow", "ref", "issuer", "signature-time", "other-workflow"):
                with self.subTest(repository=repository, mutation=mutation):
                    entry, run = self.caller_fixture(repository, san)
                    if mutation == "source-uri":
                        entry["identity"]["sourceRepositoryURI"] = "https://github.com/ConductorOne/example"
                    elif mutation == "run-uri":
                        entry["identity"]["runInvocationURI"] = "https://github.com/attacker/spoof/actions/runs/123"
                    elif mutation == "missing-digest":
                        del entry["identity"]["sourceRepositoryDigest"]
                    elif mutation == "repository":
                        run["repository"]["full_name"] = "attacker/spoof"
                    elif mutation == "commit":
                        run["head_sha"] = "e" * 40
                    elif mutation == "inflight":
                        run["status"] = "in_progress"
                    elif mutation == "workflow":
                        run["referenced_workflows"][0]["path"] = "ConductorOne/other/.github/workflows/release.yaml@test-release"
                    elif mutation == "ref":
                        run["referenced_workflows"][0]["ref"] = "refs/heads/different"
                    elif mutation == "issuer":
                        entry["identity"]["issuer"] = "https://untrusted.example"
                    elif mutation == "signature-time":
                        entry["integrated_time"] = NOW - 86400
                    else:
                        other_workflow = "github-axiomatic-workflows" if workflow == "github-workflows" else "github-workflows"
                        entry, run = self.caller_fixture(repository, san.replace(workflow + "/", other_workflow + "/"))
                    def get(url):
                        return json.dumps(run).encode() if url.startswith(monitor.GITHUB) else self.get(url)
                    row = monitor.evaluate(entry, {}, NOW, get)
                    self.assertNotEqual(row["status"], "LANE")
                    self.assertNotEqual(row["run_identity_match"], "LANE")

    def test_non_lane_branch_and_sha_callers_remain_anomalies(self):
        for pinned in monitor.PINNED:
            for ref in ("refs/heads/test-release", "d" * 40):
                with self.subTest(pinned=pinned, ref=ref):
                    san = pinned.rsplit("@", 1)[0] + "@" + ref
                    entry, _ = self.caller_fixture("ConductorOne/example", san)
                    code, row, state = self.adapter_lookup(lambda url: self.fail("unexpected lookup: " + url), entry=entry)
                    self.assertEqual((code, row["status"]), (1, "ANOMALY"))
                    self.assertEqual(state["pending"], [])
        # The lanes do not exempt production-tag calls from production checks.
        entry, run = self.caller_fixture("ConductorOne/baton-github-test", SAN)
        self.assertEqual(monitor.run_identity(entry, lambda url: json.dumps(run).encode())[0], "MATCH")

    def test_lane_nonproduction_tags_and_pull_refs_remain_anomalies(self):
        for repository, workflow in (
            ("ConductorOne/baton-github-test", "github-workflows"),
            ("ConductorOne/baton-axiomatic-test", "github-axiomatic-workflows"),
        ):
            for ref in ("refs/tags/v3", "refs/pull/1/merge"):
                with self.subTest(repository=repository, ref=ref):
                    entry, _ = self.caller_fixture(repository, f"https://github.com/ConductorOne/{workflow}/.github/workflows/release.yaml@{ref}")
                    code, row, state = self.adapter_lookup(lambda url: self.fail("unexpected lookup: " + url), entry=entry)
                    self.assertEqual((code, row["status"]), (1, "ANOMALY"))
                    self.assertEqual(state["pending"], [])

    def test_production_identity_with_unidentifiable_caller_fails_closed(self):
        for pinned in monitor.PINNED:
            for uri in (None, "", "https://github.com/ConductorOne/example/",
                        "https://not-github.example/ConductorOne/example",
                        "ConductorOne/example", "https://github.com/ConductorOne",
                        "https://github.com/ConductorOne/example?ref=main", ["invalid"]):
                with self.subTest(pinned=pinned, uri=uri):
                    entry = copy.deepcopy(self.entry)
                    entry["identity"]["subjectAlternativeName"] = pinned
                    if uri is None:
                        del entry["identity"]["sourceRepositoryURI"]
                    else:
                        entry["identity"]["sourceRepositoryURI"] = uri
                    code, row, state = self.adapter_lookup(lambda url: self.fail("unexpected lookup: " + url), entry=entry)
                    self.assertEqual((code, row["status"]), (1, "ANOMALY"))
                    self.assertIn("unidentifiable caller repository", row["reason"])
                    self.assertEqual(state["pending"], [])

    def test_unverified_lane_candidates_can_still_query_catalogs(self):
        for failure in (403, 500, 404, "wrong-run-uri"):
            with self.subTest(failure=failure):
                entry, _ = self.caller_fixture("ConductorOne/baton-github-test", SAN.replace("refs/tags/v4", "refs/heads/test-release"))
                entry["identity"]["sourceRepositoryVisibilityAtSigning"] = "private"
                if failure == "wrong-run-uri":
                    entry["identity"]["runInvocationURI"] = "https://github.com/attacker/spoof/actions/runs/123"
                lookups = []
                def get(url):
                    lookups.append(url)
                    if url.startswith(monitor.GITHUB):
                        raise HTTPError(url, failure, "fixture unavailable", {}, None)
                    return self.get(url)
                code, row, _ = self.adapter_lookup(get, entry=entry)
                self.assertEqual((code, row["status"]), (0, "UNKNOWN"))
                self.assertEqual(row["run_identity_match"], "UNKNOWN")
                self.assertIn(monitor.DIST + "/index.json", lookups)

    def test_outside_org_callers_are_named_anomalies_even_without_catalogs(self):
        for pinned in monitor.PINNED:
            for ref in (pinned.rsplit("@", 1)[1], "refs/heads/test-release", "d" * 40):
                with self.subTest(pinned=pinned, ref=ref):
                    san = pinned.rsplit("@", 1)[0] + "@" + ref
                    entry, _ = self.caller_fixture("attacker/public-caller", san)
                    code, row, state = self.adapter_lookup(lambda url: self.fail("unexpected lookup: " + url), entry=entry)
                    self.assertEqual((code, row["status"]), (1, "ANOMALY"))
                    self.assertEqual(row["outside_org_caller"], "attacker/public-caller")
                    self.assertEqual(row["repository"], "https://github.com/attacker/public-caller")
                    self.assertIn("attacker/public-caller", row["reason"])
                    self.assertEqual(row["anomaly_class"], "OUTSIDE-ORG" if san in monitor.PINNED else "UNEXPECTED-WORKFLOW-REF")
                    self.assertEqual(state["pending"], [])
        entry, _ = self.caller_fixture("ConductorOne-impersonator/example", SAN)
        self.assertEqual(self.evaluate(entry)["anomaly_class"], "OUTSIDE-ORG")
        entry["identity"]["issuer"] = "https://untrusted.example"
        self.assertNotIn("outside_org_caller", self.evaluate(entry))
        entry["error"] = "UNAUTHENTICATED-SAN"
        self.assertEqual(self.evaluate(entry)["status"], "INFORMATIONAL")

    def test_outside_org_findings_are_deduplicated_per_caller_per_run(self):
        for refs in (("refs/heads/test-release",) * 3,
                     ("d" * 40, "refs/tags/v4", "refs/heads/test-release"),
                     ("refs/tags/v4",) * 3):
            with self.subTest(refs=refs), tempfile.TemporaryDirectory() as directory:
                entries = []
                for index, (repository, ref) in enumerate(zip(
                    ("attacker/one", "ATTACKER/ONE", "attacker/one", "attacker/two"), (*refs, refs[0])
                )):
                    entry, _ = self.caller_fixture(repository, SAN.rsplit("@", 1)[0] + "@" + ref)
                    entry["uuid"] = str(index)
                    entry["index"] = index + 100
                    entries.append(entry)
                lane, _ = self.caller_fixture("ConductorOne/baton-github-test", SAN.replace("refs/tags/v4", "refs/heads/test-release"))
                lane["uuid"] = "lane"
                # Non-joinable lane claims remain UNKNOWN, not exempt LANE.
                del lane["identity"]["runInvocationURI"]
                entries.append(lane)
                directory = Path(directory)
                (directory / "checkpoint.txt").write_text("origin\n10\nroot\n")
                observations = directory / "identities.jsonl"
                observations.write_text("".join(json.dumps({"UUID": entry["uuid"], "Index": entry["index"]}) + "\n" for entry in entries))
                helper = directory / "helper"
                helper.write_text("#!/usr/bin/env python3\nprint(" + repr("\n".join(json.dumps(entry) for entry in entries)) + ")\n")
                helper.chmod(0o755)
                argv = ["monitor", "--state-dir", str(directory), "--identities", str(observations),
                        "--entry-helper", str(helper), "--bootstrap"]
                with patch.object(sys, "argv", argv), patch.object(monitor, "fetch", self.get), patch.object(monitor.time, "time", return_value=NOW), redirect_stdout(io.StringIO()):
                    self.assertEqual(monitor.main(), 1)
                rows = json.loads((directory / "report.json").read_text())["entries"]
                self.assertEqual(len(rows), 3)
                findings = [row for row in rows if "outside_org_caller" in row]
                self.assertEqual(len(findings), 2)
                self.assertEqual({row["outside_org_caller"].lower(): row["entry_count"] for row in findings},
                                 {"attacker/one": 3, "attacker/two": 1})
                self.assertEqual(findings[0]["anomaly_class"], "OUTSIDE-ORG" if "refs/tags/v4" in refs else "UNEXPECTED-WORKFLOW-REF")
                self.assertEqual((findings[0]["uuid"], findings[0]["log_index"], findings[0]["san"]),
                                 ("0", 100, entries[0]["identity"]["subjectAlternativeName"]))
                self.assertEqual(rows[-1]["status"], "UNKNOWN")
                self.assertEqual(json.loads((directory / "reconciliation.json").read_text())["pending"], [])
                self.assertEqual(observations.read_text(), "")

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
            # Exact helper output: attestations have no identity or digest.
            entry = {"uuid": "fixture", "index": 42, "integrated_time": NOW, "kind": kind}
            with patch.object(monitor, "run_identity", side_effect=AssertionError("opaque payload must not join identity")):
                code, row, state = self.adapter_lookup(lambda url: self.fail("opaque payload must not query release data"), entry=entry)
            self.assertEqual((code, row["status"], row["artifact_authorized"], row["run_identity_match"]),
                             (0, "UNKNOWN", "UNKNOWN", "UNKNOWN"))
            self.assertEqual(row["reason"], "opaque or unsupported signed payload; never compare payloadHash to artifact digest")
            self.assertIsNone(row["repository"])
            self.assertIsNone(row["san"])
            self.assertEqual(state["pending"], [])
            self.assertEqual(state["first_seen"], {})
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

    def test_identityless_hashedrekord_is_an_anomaly_not_an_opaque_exemption(self):
        entry = {"uuid": "fixture", "index": 42, "integrated_time": NOW,
                 "kind": "hashedrekord", "digest": DIGEST}
        code, row, state = self.adapter_lookup(lambda url: self.fail("identity-less entry must not query APIs"), entry=entry)
        self.assertEqual((code, row["status"]), (1, "ANOMALY"))
        self.assertEqual(row["reason"], "hashedrekord entry missing authenticated identity")
        self.assertEqual(state["pending"], [])

    def test_opaque_attestation_volume_is_reported_per_run(self):
        entries = [{"uuid": str(index), "index": index, "integrated_time": NOW, "kind": kind}
                   for index, kind in enumerate(("dsse", "intoto", "dsse", "hashedrekord"))]
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            (directory / "checkpoint.txt").write_text("origin\n10\nroot\n")
            observations = directory / "identities.jsonl"
            observations.write_text("".join(json.dumps({"UUID": entry["uuid"], "Index": entry["index"]}) + "\n"
                                            for entry in entries))
            helper = directory / "helper"
            helper.write_text("#!/usr/bin/env python3\nprint(" + repr("\n".join(json.dumps(entry) for entry in entries)) + ")\n")
            helper.chmod(0o755)
            argv = ["monitor", "--state-dir", str(directory), "--identities", str(observations),
                    "--entry-helper", str(helper)]
            for bootstrap, expected_code, expected_count in ((True, 1, 3), (False, 0, 0)):
                output = io.StringIO()
                args = argv + ["--bootstrap"] if bootstrap else argv
                with patch.object(sys, "argv", args), patch.object(monitor, "fetch", side_effect=AssertionError("unexpected lookup")), patch.object(monitor.time, "time", return_value=NOW), redirect_stdout(output):
                    self.assertEqual(monitor.main(), expected_code)
                report = json.loads((directory / "report.json").read_text())
                self.assertEqual(report["opaque_attestation_count"], expected_count)
                self.assertEqual(json.loads(output.getvalue())["opaque_attestation_count"], expected_count)
                self.assertEqual([row["status"] for row in report["entries"]],
                                 ["UNKNOWN", "UNKNOWN", "UNKNOWN", "ANOMALY"] if bootstrap else [])
                self.assertEqual(json.loads((directory / "reconciliation.json").read_text())["pending"], [])
                self.assertEqual(observations.read_text(), "")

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

    def test_monitor_errors_retry_only_within_first_observation_window(self):
        entry = dict(self.entry, error="certificate identity differs from observation")
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            observations = directory / "identities.jsonl"
            observations.write_text(json.dumps({"UUID": "fixture", "Index": 42}) + "\n")
            helper = directory / "helper"
            helper.write_text("#!/usr/bin/env python3\nprint(" + repr(json.dumps(entry)) + ")\n")
            helper.chmod(0o755)
            argv = ["monitor", "--state-dir", str(directory), "--identities", str(observations),
                    "--entry-helper", str(helper)]
            for index, age in enumerate((0, monitor.WINDOW - 1, monitor.WINDOW, monitor.WINDOW + 1)):
                with self.subTest(age=age):
                    (directory / "checkpoint.txt").write_text(f"origin\n{10 + index}\nroot\n")
                    args = argv + ["--bootstrap"] if age == 0 else argv
                    with patch.object(sys, "argv", args), patch.object(monitor.time, "time", return_value=NOW + age), redirect_stdout(io.StringIO()):
                        code = monitor.main()
                    state = json.loads((directory / "reconciliation.json").read_text())
                    rows = json.loads((directory / "report.json").read_text())["entries"]
                    self.assertEqual(code, 0 if age > monitor.WINDOW else 1)
                    self.assertEqual([row["status"] for row in rows],
                                     [] if age > monitor.WINDOW else ["MONITOR-ERROR"])
                    if age < monitor.WINDOW:
                        self.assertEqual(state["first_seen"], {"fixture": NOW})
                        self.assertEqual(state["pending"], [{"UUID": "fixture", "Index": 42}])
                    else:
                        self.assertEqual(state["first_seen"], {})
                        self.assertEqual(state["pending"], [])
                    self.assertEqual(observations.read_text(), "")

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

    def test_malformed_lookup_response_does_not_abort_remaining_entries(self):
        healthy = copy.deepcopy(self.entry)
        healthy["uuid"] = "healthy"
        healthy["identity"]["runInvocationURI"] = self.entry["identity"]["runInvocationURI"].replace("/123/", "/124/")
        for error_type in ("KeyError", "JSONDecodeError", "ValueError", "TimeoutError", "AttributeError", "IncompleteRead"):
            for age in (0, monitor.WINDOW + 1):
                with self.subTest(error_type=error_type, age=age), tempfile.TemporaryDirectory() as directory:
                    directory = Path(directory)
                    (directory / "checkpoint.txt").write_text("origin\n10\nroot\n")
                    (directory / "reconciliation.json").write_text(json.dumps({"first_seen": {"fixture": NOW - age}}))
                    observations = directory / "identities.jsonl"
                    observations.write_text("".join(json.dumps({"UUID": entry["uuid"], "Index": entry["index"]}) + "\n"
                                                    for entry in (self.entry, healthy)))
                    helper = directory / "helper"
                    helper.write_text("#!/usr/bin/env python3\nprint(" + repr(
                        "\n".join(json.dumps(entry) for entry in (self.entry, healthy))) + ")\n")
                    helper.chmod(0o755)
                    def malformed(url):
                        if "/runs/123/" in url:
                            if error_type == "JSONDecodeError":
                                return b"{"
                            if error_type == "TimeoutError":
                                raise TimeoutError("fixture read timeout")
                            if error_type == "IncompleteRead":
                                raise IncompleteRead(b"truncated", 100)
                            run = copy.deepcopy(self.run)
                            if error_type == "KeyError":
                                del run["run_started_at"]
                            elif error_type == "AttributeError":
                                run["run_started_at"] = None
                            else:
                                run["run_started_at"] = "not a timestamp"
                            return json.dumps(run).encode()
                        return self.get(url)
                    argv = ["monitor", "--state-dir", str(directory), "--identities", str(observations),
                            "--entry-helper", str(helper)]
                    with patch.object(sys, "argv", argv), patch.object(monitor, "fetch", malformed), patch.object(monitor.time, "time", return_value=NOW), redirect_stdout(io.StringIO()):
                        self.assertEqual(monitor.main(), 1)
                    rows = json.loads((directory / "report.json").read_text())["entries"]
                    self.assertEqual([row["status"] for row in rows], ["UNKNOWN", "MATCHED"])
                    self.assertIn(error_type, rows[0]["reason"])
                    self.assertEqual(rows[1]["artifact_authorized"], "AUTHORIZED")
                    state = json.loads((directory / "reconciliation.json").read_text())
                    self.assertEqual(state["pending"], [] if age >= monitor.WINDOW else [{"UUID": "fixture", "Index": 42}])
                    self.assertEqual(observations.read_text(), "")

    def test_array_and_null_dist_indexes_emit_unknown_and_persist_reports(self):
        for boundary in ("catalog", "release"):
            for payload in (b"[]", b"null"):
                with self.subTest(boundary=boundary, payload=payload):
                    endpoint = (monitor.DIST + "/index.json" if boundary == "catalog"
                                else monitor.DIST + "/releases/ConductorOne/example/index.json")
                    def malformed(url):
                        return payload if url == endpoint else self.get(url)
                    code, row, state = self.adapter_lookup(malformed)
                    self.assertEqual((code, row["status"]), (1, "UNKNOWN"))
                    self.assertIn("TypeError", row["reason"])
                    self.assertEqual(state["pending"], [{"UUID": "fixture", "Index": 42}])

    def test_malformed_helper_metadata_cannot_raise_from_error_handler(self):
        for mutation in ("missing-index", "null-identity", "list-identity"):
            with self.subTest(mutation=mutation):
                entry = copy.deepcopy(self.entry)
                if mutation == "missing-index":
                    del entry["index"]
                else:
                    entry["identity"] = None if mutation == "null-identity" else ["malformed"]
                code, row, state = self.adapter_lookup(self.get, entry=entry)
                self.assertEqual((code, row["status"]), (1, "UNKNOWN"))
                self.assertIn("KeyError" if mutation == "missing-index" else "AttributeError", row["reason"])
                self.assertEqual(row["log_index"], None if mutation == "missing-index" else 42)
                self.assertEqual(state["pending"], [{"UUID": "fixture", "Index": 42}])

    def test_lookup_exceptions_still_emit_unknown_rows_and_fail(self):
        for boundary in ("run", "release"):
            for error in (URLError("fixture offline"), KeyError("fixture missing field"),
                          ValueError("fixture malformed JSON"), OSError("fixture read error"),
                          TimeoutError("fixture read timeout"), TypeError("fixture null JSON"),
                          AttributeError("fixture null timestamp"), HTTPException("fixture HTTP framing error"),
                          IncompleteRead(b"truncated", 100)):
                for age in (0, monitor.WINDOW - 1, monitor.WINDOW, monitor.WINDOW + 1):
                    with self.subTest(boundary=boundary, error=type(error).__name__, age=age):
                        def broken(url):
                            if (boundary == "run") == url.startswith(monitor.GITHUB):
                                raise error
                            return self.get(url)
                        code, row, state = self.adapter_lookup(broken, age)
                        self.assertEqual(code, 1)
                        self.assertEqual(row["status"], "UNKNOWN")
                        self.assertIn(type(error).__name__, row["reason"])
                        self.assertIn(str(error), row["reason"])
                        self.assertEqual(bool(state["pending"]), age < monitor.WINDOW)
                        if age < monitor.WINDOW:
                            self.assertEqual(state["first_seen"], {"fixture": NOW - age})
                        else:
                            self.assertEqual(state["first_seen"], {})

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
        def artifact(run, hour, branch="main", expired=False, head_repository_id=1):
            return {"name": "rekor-monitor-state", "expired": expired,
                    "created_at": f"2026-10-22T{hour}:00:00Z",
                    "workflow_run": {"id": run, "head_branch": branch,
                                     "repository_id": 1, "head_repository_id": head_repository_id}}
        def run_data(**overrides):
            return {"workflow_id": 100, "event": "schedule", "head_branch": "main",
                    "head_repository": {"full_name": "ConductorOne/github-workflows"},
                    "has_artifact": True, **overrides}
        fixture = {"pages": [{"artifacts": [artifact(101, "10"), artifact(102, "12", expired=True),
                                             artifact(103, "13", branch="feature"), artifact(104, "14")]},
                             {"artifacts": [artifact(105, "11")]}],
                   "runs": {str(run): run_data(workflow_id=999 if run == 104 else 100,
                                               has_artifact=run not in (102, 900, 901))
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
            # A fork PR from a branch named main shares the workflow ID, but must
            # never supply state. Exercise the real jq filter and candidate shell.
            fork = copy.deepcopy(fixture)
            fork["pages"][0]["artifacts"].append(artifact(106, "15", head_repository_id=2))
            fork["runs"]["106"] = run_data(event="pull_request", head_repository={"full_name": "attacker/github-workflows"})
            result, downloads = execute(restore, fork, "fork-main-pr")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(downloads, ["105"])
            # Each independent guard must reject an otherwise acceptable candidate.
            event_guard = '{ [ "$candidate_event" = schedule ] || [ "$candidate_event" = workflow_dispatch ]; }'
            for label, artifact_overrides, run_overrides, guard in (
                ("fork-artifact", {"head_repository_id": 2}, {},
                 ".workflow_run.head_repository_id == .workflow_run.repository_id"),
                ("fork-run", {}, {"head_repository": {"full_name": "attacker/github-workflows"}},
                 '[ "$candidate_repository" = "$GITHUB_REPOSITORY" ]'),
                ("null-head-repository", {}, {"head_repository": None},
                 '[ "$candidate_repository" = "$GITHUB_REPOSITORY" ]'),
                ("case-variant-repository", {}, {"head_repository": {"full_name": "conductorone/github-workflows"}},
                 '[ "$candidate_repository" = "$GITHUB_REPOSITORY" ]'),
                ("pull-request", {}, {"event": "pull_request"}, event_guard),
                ("pull-request-target", {}, {"event": "pull_request_target"}, event_guard),
                ("feature-run", {}, {"head_branch": "feature"}, '[ "$candidate_branch" = main ]'),
            ):
                with self.subTest(label=label):
                    untrusted = copy.deepcopy(fixture)
                    untrusted["pages"][0]["artifacts"].append(artifact(106, "15", **artifact_overrides))
                    untrusted["runs"]["106"] = run_data(**run_overrides)
                    result, downloads = execute(restore, untrusted, label)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(downloads, ["105"])
                    self.assertIn(guard, restore)
                    result, downloads = execute(restore.replace(guard, "true"), untrusted, label + "-unguarded")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(downloads, ["106"], "negative control must expose untrusted state")
            dispatch = copy.deepcopy(fixture)
            dispatch["pages"][0]["artifacts"].append(artifact(106, "15"))
            dispatch["runs"]["106"] = run_data(event="workflow_dispatch")
            result, downloads = execute(restore, dispatch, "trusted-dispatch")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(downloads, ["106"])
            for missing in ("missing_checkpoint", "missing_reconciliation"):
                incomplete = copy.deepcopy(fixture)
                incomplete["pages"][0]["artifacts"].append(artifact(106, "15"))
                incomplete["runs"]["106"] = run_data(**{missing: True})
                result, downloads = execute(restore, incomplete, missing)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(downloads, ["106", "105"])
                self.assertIn("::warning::skipping incomplete state artifact from run 106", result.stderr)
                self.assertFalse((directory / missing / "monitor-state/incomplete-only.txt").exists())
                self.assertEqual(list((directory / missing).glob(".rekor-state.*")), [])
            failed_download = copy.deepcopy(fixture)
            failed_download["pages"][0]["artifacts"].append(artifact(106, "15"))
            failed_download["runs"]["106"] = run_data(download_error=True)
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
            for predicate in (".expired == false", '.workflow_run.head_branch == "main"',
                              ".workflow_run.head_repository_id == .workflow_run.repository_id"):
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
