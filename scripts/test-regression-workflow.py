#!/usr/bin/env python3
"""Exercise the actual workflow scripts with local download/signature fixtures.

The cosign fixture models digest and certificate-policy rejection, not crypto.
Real released-verifier and fork-PR acceptance remain separate live checks.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://dist.conductorone.com/releases/ConductorOne/baton-regression"
IDENTITY = "https://github.com/ConductorOne/github-workflows/.github/workflows/release.yaml@refs/tags/v4"
ISSUER = "https://token.actions.githubusercontent.com"
VERSION = "v1.2.3"
BINARY = b'''#!/usr/bin/env bash
if [[ "$1" == batch-nilcheck ]]; then
  # Model embedded configs such as brex.yaml's repo_path: ../baton-brex.
  source="../baton-$3/nilcheck-fixture.go"
  if [[ ! -f "$source" ]]; then
    echo '[SKIP] repo not found'
    exit 0
  fi
  realpath "$source" > "$FIXTURE/nilcheck-source"
  if grep -q 'var pointer \\*int' "$source"; then
    echo '[WARN] fixture warning'
  fi
  echo '[CLEAN] fixture clean'
  exit 1
fi
printf '%s\\n' "$@" > "$FIXTURE/verify-args"
echo 'Axiom Coverage: 96.5'
echo 'Branch Coverage: 97.2'
if [[ "${VERDICT:-pass}" == pass ]]; then
  echo 'Verification PASSED'
  exit 0
fi
exit 7
'''


def load_workflow(name):
    return json.loads(subprocess.check_output(
        ["yq", ".", str(ROOT / ".github/workflows" / name)], text=True))


class RegressionWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = load_workflow("regression.yaml")
        cls.steps = cls.workflow["jobs"]["verify"]["steps"]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "tools"
        self.bin.mkdir()
        self.runner = self.root / "runner"
        self.runner.mkdir()
        (self.root / "workspace").mkdir()
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        FIXTURE=str(self.root), RUNNER_TEMP=str(self.runner),
                        GITHUB_OUTPUT=str(self.root / "output"),
                        GITHUB_STEP_SUMMARY=str(self.root / "summary"),
                        GITHUB_WORKSPACE=str(self.root / "workspace"))
        self.pointer = {"channels": {"latest": VERSION}, "url": "https://untrusted.invalid/tool"}
        self.make_archive()
        self.make_tool("curl", '''import json, os, pathlib, shutil, sys
root = pathlib.Path(os.environ["FIXTURE"])
args = sys.argv[1:]
with (root / "downloads").open("a") as log:
    log.write(json.dumps(args) + "\\n")
assert args[0] == "--disable"
for flag, value in (("--connect-timeout", "10"), ("--max-time", "60"),
                    ("--proto", "=https"), ("--proto-redir", "=https")):
    assert args[args.index(flag) + 1] == value
assert "--retry" not in args
url = args[args.index("-o") - 1]
name = url.rsplit("/", 1)[1]
if os.environ.get("FAIL_DOWNLOAD") == name:
    sys.exit(28)
if name == "index.json":
    source = root / "index.json"
else:
    expected = "baton-regression-v1.2.3-linux-amd64.tar.gz"
    assert url == "''' + BASE + '''/v1.2.3/" + name
    assert name in (expected, expected + ".sigstore.json")
    source = root / ("archive" if name == expected else "bundle")
shutil.copyfile(source, args[args.index("-o") + 1])
''')
        self.make_tool("cosign", '''import hashlib, json, os, pathlib, sys
root = pathlib.Path(os.environ["FIXTURE"])
args = sys.argv[1:]
with (root / "signatures").open("a") as log:
    log.write(json.dumps(args) + "\\n")
assert args[0] == "verify-blob"
expected = {
    "--certificate-oidc-issuer": "''' + ISSUER + '''",
    "--certificate-identity": "''' + IDENTITY + '''",
    "--certificate-github-workflow-repository": "ConductorOne/baton-regression",
    "--certificate-github-workflow-ref": "refs/tags/v1.2.3",
}
bundle = json.loads(pathlib.Path(args[args.index("--bundle") + 1]).read_text())
assert set(args[1:-1:2]) == set(expected) | {"--bundle"}
for flag, value in expected.items():
    assert args[args.index(flag) + 1] == value
    if bundle[flag] != value:
        sys.exit(1)
if bundle["digest"] != hashlib.sha256(pathlib.Path(args[-1]).read_bytes()).hexdigest():
    sys.exit(1)
''')

    def make_tool(self, name, source):
        path = self.bin / name
        path.write_text("#!/usr/bin/env python3\n" + source)
        path.chmod(0o755)

    def make_archive(self, shape="regular"):
        path = self.root / "archive"
        with tarfile.open(path, "w:gz") as archive:
            entry = tarfile.TarInfo("baton-regression")
            entry.size = len(BINARY)
            if shape in ("symlink", "hardlink"):
                entry.type = tarfile.SYMTYPE if shape == "symlink" else tarfile.LNKTYPE
                entry.linkname = "../../elsewhere"
                entry.size = 0
            elif shape == "directory":
                entry.type = tarfile.DIRTYPE
                entry.size = 0
            elif shape == "traversal":
                entry.name = "../baton-regression"
            if shape != "empty":
                archive.addfile(entry, io.BytesIO(BINARY) if entry.isreg() else None)
            if shape == "second":
                archive.addfile(tarfile.TarInfo("extra"), io.BytesIO())
        self.bundle = {
            "digest": hashlib.sha256(path.read_bytes()).hexdigest(),
            "--certificate-oidc-issuer": ISSUER,
            "--certificate-identity": IDENTITY,
            "--certificate-github-workflow-repository": "ConductorOne/baton-regression",
            "--certificate-github-workflow-ref": "refs/tags/" + VERSION,
        }

    def step(self, name):
        return next(step for step in self.steps if step.get("id", step["name"]) == name)

    def run_step(self, name, **env):
        return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", self.step(name)["run"]],
                              env=dict(self.env, **env), cwd=env.get("PWD", self.root),
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)

    def install(self):
        (self.root / "index.json").write_text(json.dumps(self.pointer))
        (self.root / "bundle").write_text(json.dumps(self.bundle))
        return self.run_step("verifier")

    def outputs(self):
        path = self.root / "output"
        return dict(line.split("=", 1) for line in path.read_text().splitlines()) if path.exists() else {}

    def calls(self, name):
        path = self.root / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_not_installed(self, result, message):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(message, result.stdout)
        self.assertNotIn("path", self.outputs())
        self.assertFalse(list(self.runner.glob("regression-verifier.*/baton-regression")))
        self.assertFalse((self.root / "verify-args").exists())

    def test_install_and_run_verification_and_nilcheck(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout)
        verifier = Path(self.outputs()["path"])
        self.assertEqual(verifier.read_bytes(), BINARY)
        self.assertEqual(verifier.stat().st_mode & 0o777, 0o500)
        self.assertEqual(self.outputs()["version"], VERSION)
        self.assertIn(VERSION, result.stdout)
        self.assertIn(VERSION, (self.root / "summary").read_text())
        self.assertEqual(len(self.calls("downloads")), 3)
        self.assertEqual(len(self.calls("signatures")), 1)

        prepared = self.run_step("work")
        self.assertEqual(prepared.returncode, 0, prepared.stdout)
        work = Path(self.outputs()["path"])
        self.assertNotEqual(work.parent / work.name, verifier.parent)
        env = dict(PWD=str(work), CONNECTOR="baton-test", MAX_PROBES="13", VERBOSE="true", VERIFIER=str(verifier))
        result = self.run_step("verify", **env)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.outputs()["status"], "pass")
        self.assertEqual(self.outputs()["axiom-coverage"], "96.5")
        self.assertEqual(self.outputs()["branch-coverage"], "97.2")
        self.assertEqual((self.root / "verify-args").read_text().splitlines(), [
            "verify", "--binary", str(work / "bin/baton-test"), "--source",
            str(self.root / "workspace/baton-test"), "--max-probes", "13",
            "--target-coverage", "95", "-v", "test"])
        result = self.run_step("verify", VERDICT="fail", **env)
        self.assertEqual(result.returncode, 7, result.stdout)
        self.assertEqual(self.outputs()["status"], "fail")
        checkout = self.root / "workspace/baton-test"
        checkout.mkdir()
        (checkout / "nilcheck-fixture.go").write_text("package test\nvar pointer *int\n")
        result = self.run_step("nilcheck", **env)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("1 connectors with warnings", result.stdout)
        self.assertTrue((work / "reports/verification.log").is_file())
        self.assertTrue((work / "reports/nilcheck.log").is_file())
        result = self.run_step("Post summary", **dict(env, STATUS="pass", AXIOM_COV="96.5", BRANCH_COV="97.2"))
        self.assertEqual(result.returncode, 0, result.stdout)
        summary = (self.root / "summary").read_text()
        self.assertIn("**Status:** :white_check_mark: PASS", summary)
        self.assertIn("**Axiom Coverage:** 96.5%", summary)
        self.assertIn("- Clean: 1", summary)
        self.assertIn("- Warnings: 1", summary)

    def test_nilcheck_resolves_brex_source_as_checkout_sibling(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout)
        verifier = Path(self.outputs()["path"])
        result = self.run_step("work")
        self.assertEqual(result.returncode, 0, result.stdout)
        work = Path(self.outputs()["path"])
        checkout = self.root / "workspace/baton-brex"
        checkout.mkdir()
        source = checkout / "nilcheck-fixture.go"
        source.write_text("package brex\nvar pointer *int\n")
        result = self.run_step("nilcheck", PWD=str(work), CONNECTOR="baton-brex", VERIFIER=str(verifier))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("1 connectors with warnings", result.stdout)
        self.assertEqual((self.root / "nilcheck-source").read_text().strip(), str(source))
        self.assertNotIn("[SKIP]", (work / "reports/nilcheck.log").read_text())
        self.assertEqual(verifier.parent.parent, self.runner)
        self.assertNotEqual(verifier.parent, work)

        # Reproduce the old temporary-directory layout: relative source lookup
        # skips the connector and cannot produce the expected warning.
        wrong_work = self.runner / "regression-work"
        (wrong_work / "reports").mkdir(parents=True)
        result = self.run_step("nilcheck", PWD=str(wrong_work), CONNECTOR="baton-brex", VERIFIER=str(verifier))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("0 connectors with warnings", result.stdout)
        self.assertIn("[SKIP] repo not found", (wrong_work / "reports/nilcheck.log").read_text())

    def test_altered_archive_fails_signature_before_unpacking(self):
        with (self.root / "archive").open("ab") as target:
            target.write(b"tampered")
        self.assert_not_installed(self.install(), "signature verification failed")
        self.assertEqual(len(self.calls("signatures")), 1)

    def test_certificate_policy_mismatches_fail_before_unpacking(self):
        for flag in ("--certificate-github-workflow-repository", "--certificate-github-workflow-ref",
                     "--certificate-identity", "--certificate-oidc-issuer"):
            with self.subTest(flag=flag):
                previous = self.bundle[flag]
                self.bundle[flag] = "wrong"
                self.assert_not_installed(self.install(), "signature verification failed")
                self.bundle[flag] = previous
        self.assertEqual(len(self.calls("signatures")), 4)  # one attempt per run

    def test_archive_shape_rejected_after_signature(self):
        for shape in ("second", "symlink", "hardlink", "directory", "traversal", "empty"):
            with self.subTest(shape=shape):
                self.make_archive(shape)
                self.assert_not_installed(self.install(), "Verifier archive check failed")
        self.assertEqual(len(self.calls("signatures")), 6)

    def test_invalid_gzip_rejected_after_signature(self):
        (self.root / "archive").write_bytes(b"not a gzip archive")
        self.bundle["digest"] = hashlib.sha256(b"not a gzip archive").hexdigest()
        self.assert_not_installed(self.install(), "Verifier archive check failed")

    def test_nonfinal_or_untrusted_pointer_never_reaches_archive_download(self):
        for version in ("v1.2.3-rc.1", "v1.2.3+build", "1.2.3", "v01.2.3", "v1.02.3", "v1.2.03", "v1.2.3\n", None,
                        "v1.2.3; touch injected", "$(touch injected)"):
            with self.subTest(version=version):
                self.pointer["channels"]["latest"] = version
                result = self.install()
                self.assert_not_installed(result, "Verifier pointer rejected")
                self.assertIn(json.dumps(version), result.stdout)
        self.assertTrue(all(call[call.index("-o") - 1] == BASE + "/index.json"
                            for call in self.calls("downloads")))
        self.assertEqual(self.calls("signatures"), [])
        self.assertFalse((self.root / "injected").exists())

    def test_malformed_pointer_fails_closed(self):
        for pointer in ({}, {"channels": None}, {"channels": []}, []):
            with self.subTest(pointer=pointer):
                self.pointer = pointer
                self.assert_not_installed(self.install(), "Verifier pointer read failed")
        (self.root / "index.json").write_text("not json")
        self.assert_not_installed(self.run_step("verifier"), "Verifier pointer read failed")
        self.assertEqual(self.calls("signatures"), [])

    def test_pointer_outage_and_asset_download_failure_are_distinct(self):
        self.env["FAIL_DOWNLOAD"] = "index.json"
        self.assert_not_installed(self.install(), "Verifier pointer read failed")
        self.assertEqual(len(self.calls("downloads")), 1)
        self.assertEqual(self.calls("signatures"), [])
        for name in ("baton-regression-v1.2.3-linux-amd64.tar.gz",
                     "baton-regression-v1.2.3-linux-amd64.tar.gz.sigstore.json"):
            self.env["FAIL_DOWNLOAD"] = name
            self.assert_not_installed(self.install(), "Verifier download failed")
        self.assertEqual(len(self.calls("downloads")), 6)
        self.assertEqual(self.calls("signatures"), [])

    def test_connector_validation_treats_input_as_data(self):
        for connector, valid in (("baton-okta", True), ("okta", False),
                                 ("baton-../../escape", False), ("$(touch injected)", False)):
            with self.subTest(connector=connector):
                result = self.run_step("Validate connector input", CONNECTOR=connector)
                self.assertEqual(result.returncode == 0, valid, result.stdout)
        self.assertFalse((self.root / "injected").exists())

    def test_workflow_authority_ordering_and_outputs(self):
        job = self.workflow["jobs"]["verify"]
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertNotIn("secrets", self.workflow["on"]["workflow_call"])
        self.assertNotIn("secrets.", json.dumps(job))
        self.assertNotIn("if", job)  # no fork gate
        checkout = self.step("Checkout connector")
        self.assertFalse(checkout["with"]["persist-credentials"])
        self.assertLess(self.steps.index(self.step("verifier")), self.steps.index(checkout))
        self.assertEqual([step["name"] for step in self.steps if "actions/checkout@" in step.get("uses", "")],
                         ["Checkout connector"])
        self.assertEqual(self.step("Set up Go")["with"]["go-version-file"], "${{ inputs.connector }}/go.mod")
        release_jobs = load_workflow("release.yaml")["jobs"].values()
        release_cosign = next(step for job in release_jobs for step in job.get("steps", [])
                              if "sigstore/cosign-installer@" in step.get("uses", ""))
        self.assertEqual(self.step("Install cosign"), release_cosign)
        for step in self.steps:
            self.assertNotIn("${{ inputs.", step.get("run", ""))
        self.assertEqual(self.workflow["on"]["workflow_call"]["outputs"]["verifier-version"]["value"],
                         "${{ jobs.verify.outputs.verifier-version }}")
        verify = load_workflow("verify.yaml")
        self.assertEqual(verify["on"]["workflow_call"]["secrets"], {"RELENG_GITHUB_TOKEN": {"required": False}})
        self.assertNotIn("secrets", verify["jobs"]["regression"])
        self.assertNotIn("secrets.", json.dumps(verify["jobs"]))
        for name in ("lint", "test"):
            self.assertFalse(any("insteadOf" in step.get("run", "") for step in verify["jobs"][name]["steps"]))


if __name__ == "__main__":
    unittest.main()
