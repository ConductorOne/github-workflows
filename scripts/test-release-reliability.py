#!/usr/bin/env python3
"""Single-call hook and registry-token diagnostics, with no signing credentials."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
IDENTITY_ACTION = "::error::the identity-token service returned an invalid response; re-run failed jobs after a few minutes; do not re-run all jobs\n"
CHAINS = (
    "getting key from Fulcio: reading id token: fetching ambient OIDC credentials: invalid character 'u' looking for beginning of value",
    "getting key from Fulcio: fetching ambient OIDC credentials: invalid character 'u' looking for beginning of value",
    "getting key from Fulcio: retrieving cert: error obtaining token: expired_token",
    "getting key from Fulcio: retrieving cert: go-jose/go-jose: compact JWS format must have three parts",
)


class ReliabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.caller = self.root / "_caller"
        self.caller.mkdir()
        self.scripts = self.root / "_workflows/scripts"
        self.scripts.mkdir(parents=True)
        for name in ("run-once.sh", "cosign-errors.sh"):
            shutil.copyfile(ROOT / "scripts" / name, self.scripts / name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("cosign", "gon", "unknown"):
            stub = self.bin / name
            stub.write_text('''#!/usr/bin/env bash
printf 'call\\n' >> "$CALLS"
printf '%s\\0' "$@" > "$ARGS"
printf '%s' "$STDOUT"
printf '%s' "$STDERR" >&2
exit "$STATUS"
''', newline="\n")
            stub.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                        CALLS=str(self.root / "calls"), ARGS=str(self.root / "args"),
                        STDOUT="stdout\nwithout trailing newline", STDERR="stderr\n", STATUS="17")

    def invoke(self, args: list[str]) -> subprocess.CompletedProcess:
        (self.root / "calls").unlink(missing_ok=True)
        # Resolve like Go's exec.LookPath; Windows CreateProcess otherwise finds
        # System32's WSL bash before consulting the supplied PATH.
        executable = shutil.which(args[0], path=self.env["PATH"])
        self.assertIsNotNone(executable)
        result = subprocess.run([executable, *args[1:]], cwd=self.caller, env=self.env, capture_output=True)
        self.assertTrue((self.root / "calls").exists(),
                        f"hook did not reach stub (exit {result.returncode}, bash={shutil.which('bash')}): {result.stdout!r} {result.stderr!r}")
        self.assertEqual((self.root / "calls").read_text(), "call\n")
        self.assertEqual(result.returncode, int(self.env["STATUS"]))
        self.assertEqual(result.stdout, self.env["STDOUT"].encode())
        return result

    def test_deprecated_root_template_unchanged(self) -> None:
        # v1/v2 fetch only this file, without the v4 helper scripts checkout.
        self.assertEqual(
            hashlib.sha256((ROOT / ".goreleaser-template.yaml").read_bytes()).hexdigest(),
            "e2e26e0316c080c91104d5b14e6751cb672f37f8ef8996d66bfe459aa604c776",
        )

    def test_run_once_output_status_and_diagnostics(self) -> None:
        for command in ("sign-blob", "sign", "attest", "attest-blob"):
            for chain in CHAINS:
                prefix = {"sign-blob": "signing artifact: getting Fulcio signer: ",
                          "sign": "signing [artifact]: signing digest: getting Fulcio signer: ",
                          "attest": "signing artifact: getting Fulcio signer: "}.get(command, "getting Fulcio signer: ")
                for status in (0, 17):
                    with self.subTest(command=command, chain=chain, status=status):
                        self.env.update(STATUS=str(status), STDERR=f"noise\nError: {prefix}{chain}\n")
                        args = ["cosign", command, "--yes", "artifact", "--bundle=with space", "", "*literal*"]
                        result = self.invoke(["bash", "../_workflows/scripts/run-once.sh", *args])
                        self.assertEqual((self.root / "args").read_bytes(), b"\0".join(a.encode() for a in args[1:]) + b"\0")
                        expected = self.env["STDERR"] + (IDENTITY_ACTION if status else "")
                        self.assertEqual(result.stderr, expected.encode())
        for message, action in (
            ("A timestamp was expected but was not found.", "Apple's timestamp service did not respond; re-run failed jobs after a few minutes"),
            ("codesign failed", "fix the build or the Apple signing setup"),
        ):
            for stream in ("STDOUT", "STDERR"):
                for status in (0, 23):
                    self.env.update(STATUS=str(status), STDOUT="out", STDERR="err")
                    self.env[stream] = message
                    result = self.invoke(["bash", "../_workflows/scripts/run-once.sh", "gon", "config with spaces.json"])
                    self.assertEqual(result.stderr, (self.env["STDERR"] + (f"\n::error::{action}\n" if status else "")).encode())
        self.env.update(STATUS="9", STDERR=f"Error: unrelated: {CHAINS[0]}\n")
        result = self.invoke(["bash", "../_workflows/scripts/run-once.sh", "cosign", "attest", "artifact"])
        self.assertEqual(result.stderr, self.env["STDERR"].encode())
        result = self.invoke(["bash", "../_workflows/scripts/run-once.sh", "unknown", "a", ""])
        self.assertEqual(result.stderr, self.env["STDERR"].encode())

    def test_rendered_hooks_from_caller(self) -> None:
        module = runpy.run_path(ROOT / "scripts/test-release-config-templates.py")
        values = dict(REPO_NAME="fixture", GO_MAIN_PACKAGE="./", WXS_PATH="app.wxs", BREW_TAP="homebrew-baton",
                      DIST_DIR="dist", DOCKERFILE_PATH="Dockerfile", DOCKERFILE_LAMBDA_PATH="Dockerfile.lambda",
                      PUBLIC_ECR_PUBLISH_TAG="candidate", EXTRA_FILES_BLOCK="", WINDOWS_BEFORE_HOOKS_BLOCK="",
                      GITHUB_RELEASE_PRERELEASE="false")
        counts = {}
        for name, path in module["TEMPLATES"].items():
            rendered = module["render"](path, values)
            for key, value in {"artifact": "artifact with spaces", "signature": "artifact with spaces.sigstore.json", "digest": "sha256:abc"}.items():
                rendered = rendered.replace("{{ .Env." + key + " }}", value)
            # Archive SBOM commands have their own dist-cwd execution tests.
            # This contract covers the signing hooks, not every custom command.
            rendered = rendered.split("\nsboms:\n", 1)[0]
            hooks = []
            for match in re.finditer(r"^    cmd: ([^\n]+)\n(?:(?!^    cmd:|^  - id:).)*?^    args:\n((?:      - [^\n]+\n)+)", rendered, re.M | re.S):
                hooks.append([match[1], *[json.loads(line[8:]) for line in match[2].splitlines()]])
            hooks.extend(shlex.split(match[1]) for match in re.finditer(r"^        - (bash .*run-once.sh gon .+)$", rendered, re.M))
            counts[name] = len(hooks)
            for args in hooks:
                with self.subTest(template=name, args=args):
                    self.env.update(STATUS="0", STDERR="", STDOUT="signed")
                    result = self.invoke(args)
                    self.assertEqual(result.stderr, b"")
                    # The wrapper must not consume/reorder any tool arguments.
                    self.assertEqual((self.root / "args").read_bytes(), b"\0".join(arg.encode() for arg in args[3:]) + b"\0")
                    if args[2] == "cosign":
                        self.assertIn("--fulcio-auth-flow=token", args)
                        self.assertIn("--oidc-provider=github-actions", args)
        self.assertEqual(counts, {"binaries": 2, "linux": 0, "windows": 0, "oci": 0, "lambda": 0})

    def test_workflow_options_timeouts_and_registry_failure(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yaml").read_text()
        # Join continuation lines before finding each actual signing invocation.
        signer = "\n".join((ROOT / "scripts" / name).read_text() for name in (
            "sign-release-files.sh", "push-release-image.sh", "finalize-release.sh"))
        lines = signer.replace("\\\n", " ").splitlines()
        calls = [line for line in lines if re.search(r"run-once\.sh cosign (sign-blob|sign|attest-blob|attest) ", line)]
        self.assertEqual(len(calls), 8)
        for call in calls:
            self.assertEqual(call.count("--fulcio-auth-flow=token"), 1)
            self.assertEqual(call.count("--oidc-provider=github-actions"), 1)
        installs = re.findall(r"- name: Install locked release tools\n(.*?)(?=\n      - name:)", workflow, re.S)
        self.assertEqual(len(installs), 6)
        self.assertTrue(all("timeout-minutes: 15" in step for step in installs))
        script = workflow.split("- name: Get GitHub OIDC token for registry API", 1)[1].split("script: |\n", 1)[1].split("\n      - name:", 1)[0]
        script = "\n".join(line[12:] for line in script.splitlines())
        harness = '''
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const calls = [];
const failure = new Error('fixture token failure');
const core = {
  getIDToken: async (audience) => { calls.push(['get', audience]); if (input.fail) throw failure; return 'fixture'; },
  error: (message) => calls.push(['error', message]),
  setSecret: (value) => calls.push(['secret', value]),
  setOutput: (key, value) => calls.push(['output', key, value]),
};
(async () => {
  let caught = false;
  try { await new (Object.getPrototypeOf(async function(){}).constructor)('core', input.script)(core); }
  catch (error) { if (error !== failure) throw error; caught = true; }
  console.log(JSON.stringify({calls, caught}));
})();
'''
        for fail in (False, True):
            result = subprocess.run(["node", "-e", harness], input=json.dumps(dict(script=script, fail=fail)), text=True, capture_output=True, check=True)
            actual = json.loads(result.stdout)
            self.assertEqual(actual["caught"], fail)
            expected = [["get", "connector-registry"]]
            expected += [["error", IDENTITY_ACTION.removeprefix("::error::").strip()]] if fail else [["secret", "fixture"], ["output", "token", "fixture"]]
            self.assertEqual(actual["calls"], expected)


if __name__ == "__main__":
    unittest.main()
