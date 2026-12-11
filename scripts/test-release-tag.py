#!/usr/bin/env python3
"""Exercise the real validation command with a single-request compare API fixture."""
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/validate-release-tag.sh"
SHA = "a" * 40
CONTEXT = {
    "TAG": "${{ inputs.tag }}",
    "GITHUB_REF_TYPE": "${{ github.ref_type }}",
    "GITHUB_REF_NAME": "${{ github.ref_name }}",
    "GITHUB_EVENT_NAME": "${{ github.event_name }}",
    "GITHUB_SHA": "${{ github.sha }}",
    "GITHUB_REPOSITORY": "${{ github.repository }}",
    "GITHUB_API_URL": "${{ github.api_url }}",
    "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
    "GH_TOKEN": "${{ github.token }}",
}


def workflow(name):
    return json.loads(subprocess.check_output(
        ["yq", ".", str(ROOT / ".github/workflows" / name)], text=True))


def validate_job(document):
    job = document["jobs"]["validate-inputs"]
    assert job["permissions"] == {"contents": "read"}
    steps = job["steps"]
    step = next(s for s in steps if s.get("name") == "Validate release tag")
    assert step == {
        "name": "Validate release tag", "working-directory": "_workflows",
        "shell": "bash", "env": CONTEXT,
        "run": "bash ./scripts/validate-release-tag.sh",
    }
    checkout = steps[0]
    assert checkout["with"] == {
        "path": "_workflows", "repository": "ConductorOne/github-workflows",
        "ref": "${{ job.workflow_sha }}", "persist-credentials": False,
    }
    for before in steps[:steps.index(step)]:
        assert "secrets." not in json.dumps(before)
        assert "create-github-app-token" not in json.dumps(before)
        assert "configure-aws-credentials" not in json.dumps(before)
    if "determine-workflows-ref" in document["jobs"]:
        assert document["jobs"]["determine-workflows-ref"]["needs"] == "validate-inputs"
    return step


class ReleaseTagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.release = workflow("release.yaml")
        cls.command = validate_job(cls.release)["run"]

    def exercise(self, script=SCRIPT):
        # name, environment overrides, compare body, HTTP exit, expected error kind, request count
        cases = [
            ("branch", {"GITHUB_REF_TYPE": "branch"}, {}, 0, "push", 0),
            ("dispatch", {"GITHUB_EVENT_NAME": "workflow_dispatch"}, {}, 0, "push", 0),
            ("foo hardcoded input", {"GITHUB_REF_NAME": "foo", "TAG": "v9.9.9"}, {}, 0, "mismatch", 0),
            ("different input", {"GITHUB_REF_NAME": "v9.9.8"}, {}, 0, "mismatch", 0),
            ("ahead", {}, {"status": "ahead", "ahead_by": 1}, 0, "ancestry", 1),
            ("diverged", {}, {"status": "diverged", "ahead_by": 1}, 0, "ancestry", 1),
            ("metadata hyphen is final", {"TAG": "v1.2.3+build-x", "GITHUB_REF_NAME": "v1.2.3+build-x"}, {"status": "diverged", "ahead_by": 1}, 0, "ancestry", 1),
            ("HTTP failure", {}, {"status": "behind", "ahead_by": 0}, 22, "api", 1),
            ("missing ahead_by", {}, {"status": "behind"}, 0, "api", 1),
            ("string ahead_by", {}, {"status": "behind", "ahead_by": "0"}, 0, "api", 1),
            ("null ahead_by", {}, {"status": "behind", "ahead_by": None}, 0, "api", 1),
            ("boolean ahead_by", {}, {"status": "behind", "ahead_by": False}, 0, "api", 1),
            ("unknown status", {}, {"status": "unknown", "ahead_by": 0}, 0, "api", 1),
            ("missing status", {}, {"ahead_by": 0}, 0, "api", 1),
            ("malformed JSON", {}, "not JSON", 0, "api", 1),
            ("empty body", {}, "", 0, "api", 1),
            ("whitespace body", {}, " \t\n\r ", 0, "api", 1),
            ("multiple JSON values", {}, '{"status":"behind","ahead_by":0}\n{"status":"behind","ahead_by":0}', 0, "api", 1),
            ("request timeout", {}, "", 28, "api", 1),
            ("empty default branch", {"DEFAULT_BRANCH": ""}, {}, 0, "api", 0),
            ("behind", {}, {"status": "behind", "ahead_by": 0}, 0, None, 1),
            ("identical", {}, {"status": "identical", "ahead_by": 0}, 0, None, 1),
            ("trunk", {"DEFAULT_BRANCH": "trunk"}, {"status": "behind", "ahead_by": 0}, 0, None, 1),
            ("encoded branch", {"DEFAULT_BRANCH": "release/main"}, {"status": "behind", "ahead_by": 0}, 0, None, 1),
            ("pre-release diverged", {"TAG": "v1.2.3-rc.1", "GITHUB_REF_NAME": "v1.2.3-rc.1"}, {"status": "diverged", "ahead_by": 1}, 0, None, 0),
            ("pre-release with metadata", {"TAG": "v1.2.3-rc.1+build-x", "GITHUB_REF_NAME": "v1.2.3-rc.1+build-x"}, {}, 22, None, 0),
            ("metadata final", {"TAG": "v1.2.3+build", "GITHUB_REF_NAME": "v1.2.3+build"}, {"status": "behind", "ahead_by": 0}, 0, None, 1),
        ]
        for tag in ("foo", "V1.2.3", "v01.2.3", "v1.02.3", "v1.2.03", "v1.2.3-01", "v1.2.3+"):
            cases.append((tag, {"TAG": tag, "GITHUB_REF_NAME": tag}, {}, 0, "semver", 0))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            binary = root / "bin"
            binary.mkdir()
            curl = binary / "curl"
            curl.write_text('''#!/usr/bin/env bash
printf 'call\\n' >> "$CALLS"
printf '%s\\0' "$@" > "$ARGS"
printf '%s' "$RESPONSE"
exit "$HTTP_STATUS"
''')
            curl.chmod(0o755)
            for name, overrides, body, http, kind, count in cases:
                env = dict(os.environ, PATH=f"{binary}{os.pathsep}{os.environ['PATH']}",
                           TAG="v1.2.3", GITHUB_REF_TYPE="tag", GITHUB_REF_NAME="v1.2.3",
                           GITHUB_EVENT_NAME="push", GITHUB_SHA=SHA,
                           GITHUB_REPOSITORY="example/connector", GITHUB_API_URL="https://api.github.com",
                           DEFAULT_BRANCH="main", GH_TOKEN="fixture-job-token",
                           CALLS=str(root / "calls"), ARGS=str(root / "args"),
                           RESPONSE=body if isinstance(body, str) else json.dumps(body), HTTP_STATUS=str(http))
                env.update(overrides)
                (root / "calls").unlink(missing_ok=True)
                command = self.command if script == SCRIPT else f"bash {script}"
                result = subprocess.run(["bash", "-euo", "pipefail", "-c", command],
                                        cwd=ROOT, env=env, text=True, capture_output=True)
                actual_count = (root / "calls").read_text().count("call\n") if (root / "calls").exists() else 0
                self.assertEqual(actual_count, count, name)
                output = result.stdout + result.stderr
                errors = [line for line in output.splitlines() if line.startswith("::error::")]
                self.assertEqual(result.returncode == 0, kind is None, (name, output))
                self.assertEqual(len(errors), int(kind is not None), (name, output))
                if kind == "push":
                    self.assertEqual(errors[0], f"::error::Releases run only from a pushed tag (got `{env['GITHUB_EVENT_NAME']}` on `{env['GITHUB_REF_TYPE']}` `{env['GITHUB_REF_NAME']}`). Push a new version tag.", name)
                elif kind == "mismatch":
                    self.assertEqual(errors[0], f"::error::Tag input `{env['TAG']}` does not match the pushed tag `{env['GITHUB_REF_NAME']}`.", name)
                elif kind == "ancestry":
                    self.assertEqual(errors[0], f"::error::`{env['TAG']}` is a final version but commit `{SHA}` is not on `{env['DEFAULT_BRANCH']}`. Merge the change and tag the merge commit with the next version. Do not move this tag.", name)
                elif kind == "api":
                    detail = "default branch is empty" if count == 0 else "compare request failed" if http else "invalid compare response"
                    self.assertEqual(errors[0], f"::error::Could not compare `{SHA}` with `{env['DEFAULT_BRANCH']}` (`{detail}`). This is an API error, not a verdict. Re-run the failed job.", name)
                elif kind == "semver":
                    self.assertIn("Tag must be valid semver starting with 'v'", errors[0], name)
                if count:
                    args = (root / "args").read_bytes().decode().rstrip("\0").split("\0")
                    branch = env["DEFAULT_BRANCH"].replace("/", "%2F")
                    self.assertEqual(args[-1], f"https://api.github.com/repos/example/connector/compare/{branch}...{SHA}", name)
                    self.assertIn("Authorization: Bearer fixture-job-token", args, name)
                    self.assertIn("--fail", args, name)
                    self.assertEqual(args[args.index("--connect-timeout") + 1], "10", name)
                    self.assertEqual(args[args.index("--max-time") + 1], "30", name)
                    self.assertNotIn("--retry", args, name)

    def test_validation_matrix(self):
        self.exercise()

    def test_real_curl_http_boundary(self):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            status = 200

            def do_GET(self):
                calls.append((self.path, self.headers.get("Authorization")))
                self.send_response(self.status)
                self.end_headers()
                self.wfile.write(b'{"ahead_by":0,"status":"behind"}')

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for status in (200, 503):
                Handler.status = status
                env = dict(os.environ, TAG="v1.2.3", GITHUB_REF_TYPE="tag", GITHUB_REF_NAME="v1.2.3",
                           GITHUB_EVENT_NAME="push", GITHUB_SHA=SHA, GITHUB_REPOSITORY="example/connector",
                           GITHUB_API_URL=f"http://127.0.0.1:{server.server_port}",
                           DEFAULT_BRANCH="trunk", GH_TOKEN="fixture-job-token")
                result = subprocess.run(["bash", "-euo", "pipefail", "-c", self.command],
                                        cwd=ROOT, env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode == 0, status == 200, result.stdout + result.stderr)
                if status == 503:
                    self.assertIn("This is an API error, not a verdict.", result.stdout)
                    self.assertNotIn("is not on", result.stdout)
            self.assertEqual(calls, [
                (f"/repos/example/connector/compare/trunk...{SHA}", "Bearer fixture-job-token"),
            ] * 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_workflow_and_secret_free_harness(self):
        harness = workflow("test-release-tag.yaml")
        self.assertEqual(set(harness["jobs"]), {"validate-inputs"})
        self.assertEqual(harness["jobs"]["validate-inputs"]["steps"],
                         self.release["jobs"]["validate-inputs"]["steps"][:3])
        self.assertEqual(validate_job(harness), validate_job(self.release))
        self.assertNotIn("secrets", json.dumps(harness))
        self.assertEqual(set(harness["on"]), {"workflow_call", "workflow_dispatch"})
        self.assertEqual(set(harness["on"]["workflow_call"]["inputs"]), {"tag"})
        self.assertEqual(self.release["permissions"], {})

    def test_workflow_contract_catches_mutations(self):
        for mutation in ("permissions", "skip", "default branch", "token", "job", "credential"):
            document = copy.deepcopy(self.release)
            job = document["jobs"]["validate-inputs"]
            step = job["steps"][2]
            if mutation == "permissions":
                job["permissions"]["contents"] = "write"
            elif mutation == "skip":
                step["if"] = "false"
            elif mutation == "default branch":
                step["env"]["DEFAULT_BRANCH"] = "main"
            elif mutation == "token":
                step["env"]["GH_TOKEN"] = "${{ secrets.APP_TOKEN }}"
            elif mutation == "job":
                document["jobs"]["other"] = document["jobs"].pop("validate-inputs")
            else:
                job["steps"].insert(1, {"uses": "actions/create-github-app-token@v2"})
            with self.subTest(mutation=mutation), self.assertRaises((AssertionError, KeyError)):
                validate_job(document)

    def test_behavior_matrix_catches_mutations(self):
        source = SCRIPT.read_text()
        mutations = {
            "ref type": ('"$GITHUB_REF_TYPE" != tag', 'false'),
            "event": ('"$GITHUB_EVENT_NAME" != push', 'false'),
            "ref binding": ('"$GITHUB_REF_NAME" != "$TAG"', 'false'),
            "semver": ('[[ ! "$TAG" =~ $SEMVER_REGEX ]]', 'false'),
            "metadata hyphen": ('"${TAG%%+*}" == *-*', '"$TAG" == *-*'),
            "no pre-release exemption": ('"${TAG%%+*}" == *-*', 'false'),
            "hardcoded main": ('--arg branch "$DEFAULT_BRANCH"', '--arg branch main'),
            "HTTP fail open": ("api_error 'compare request failed'", 'exit 0'),
            "numeric field": ('(.ahead_by | type == "number")', 'true'),
            "known status": ('.status == "diverged"', 'true'),
            "empty branch": ("api_error 'default branch is empty'", 'exit 0'),
            "ancestry": ("jq -e '.ahead_by == 0'", "jq -e '.ahead_by >= 0'"),
            "single response": ('length == 1', 'length >= 0'),
            "connect timeout": ('--connect-timeout 10', '--connect-timeout 11'),
            "request timeout": ('--max-time 30', '--max-time 31'),
        }
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp) / "mutated.sh"
            for name, (before, after) in mutations.items():
                self.assertEqual(source.count(before), 1, name)
                script.write_text(source.replace(before, after))
                with self.subTest(mutation=name), self.assertRaises(AssertionError):
                    self.exercise(script)


if __name__ == "__main__":
    unittest.main()
