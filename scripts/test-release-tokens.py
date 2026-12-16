#!/usr/bin/env python3
"""Check least-privilege token wiring without release credentials or network."""
import copy
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent.parent


def load_yaml(path):
    return json.loads(subprocess.check_output(["yq", ".", str(ROOT / path)], text=True))


def token_errors(workflow):
    errors = []
    if workflow["permissions"] != {}:
        errors.append("workflow-wide permissions must remain empty")
    residuals = []
    if "secrets.RELENG_GITHUB_TOKEN" in json.dumps(workflow.get("env", {})):
        errors.append("workflow: legacy token must remain step-scoped")
    for name, job in workflow["jobs"].items():
        expected = "write" if name == "publish-release-manifest" else "read"
        if job["permissions"].get("contents") != expected:
            errors.append(f"{name}: unexpected contents permission")
        if "secrets.RELENG_GITHUB_TOKEN" in json.dumps(job.get("env", {})):
            errors.append(f"{name}: legacy token must remain step-scoped")
        for step in job.get("steps", []):
            if "secrets.RELENG_GITHUB_TOKEN" in json.dumps(step):
                residuals.append((name, step["name"]))
            if step.get("run", "").startswith("goreleaser release "):
                if "GITHUB_TOKEN" in step.get("env", {}):
                    errors.append(f"{name}: GoReleaser must not receive a token")
            if "gh api" in step.get("run", ""):
                if step.get("env", {}).get("GH_TOKEN") != "${{ github.token }}":
                    errors.append(f"{name}: metadata reads must use the job token")
    if residuals != [("validate-inputs", "Validate Homebrew token when brew enabled"),
                     ("publish-release-manifest", "Publish Homebrew formula")]:
        errors.append("only presence validation and the deferred tap step may reference the legacy token")
    return errors


class ReleaseTokenTest(unittest.TestCase):
    def setUp(self):
        self.workflow = load_yaml(".github/workflows/release.yaml")

    def test_release_job_permissions_and_tokens(self):
        self.assertEqual(token_errors(self.workflow), [])
        release_steps = [step for job in self.workflow["jobs"].values() for step in job.get("steps", [])
                         if step.get("run", "").startswith("goreleaser release ")]
        self.assertEqual(len(release_steps), 3)
        tap = next(step for step in self.workflow["jobs"]["publish-release-manifest"]["steps"]
                   if step["name"] == "Publish Homebrew formula")
        self.assertEqual(tap["if"], "inputs.brew == true")
        self.assertEqual(tap["env"]["GITHUB_TOKEN"], "${{ secrets.RELENG_GITHUB_TOKEN }}")

    def test_only_signer_publishes_github_release(self):
        binaries = load_yaml("templates/.goreleaser-binaries-template.yaml.tmpl")
        self.assertNotEqual(binaries["release"].get("disable"), True)
        self.assertEqual(binaries["brews"][0]["skip_upload"], "true")
        signer = self.workflow["jobs"]["publish-release-manifest"]
        self.assertTrue(any(step["name"] == "Publish GitHub release" for step in signer["steps"]))
        for name in ("goreleaser-binaries", "goreleaser-windows"):
            release_step = next(step for step in self.workflow["jobs"][name]["steps"]
                                if step.get("run", "").startswith("goreleaser release "))
            self.assertIn("--skip=publish,sign", release_step["run"])
            self.assertNotIn("GITHUB_TOKEN", release_step.get("env", {}))
        for template in ("windows", "docker-oci", "docker-lambda"):
            config = load_yaml(f"templates/.goreleaser-{template}-template.yaml.tmpl")
            self.assertTrue(config["release"]["disable"])

    def test_read_only_publisher_negative_control(self):
        changed = copy.deepcopy(self.workflow)
        changed["jobs"]["publish-release-manifest"]["permissions"]["contents"] = "read"
        self.assertIn("publish-release-manifest: unexpected contents permission", token_errors(changed))

    def test_no_broader_grants_negative_controls(self):
        for name in self.workflow["jobs"]:
            if name == "publish-release-manifest":
                continue
            changed = copy.deepcopy(self.workflow)
            changed["jobs"][name]["permissions"]["contents"] = "write"
            self.assertTrue(token_errors(changed), name)
        changed = copy.deepcopy(self.workflow)
        changed["permissions"] = {"contents": "write"}
        self.assertTrue(token_errors(changed))

    def test_inherited_legacy_token_negative_controls(self):
        changed = copy.deepcopy(self.workflow)
        changed.setdefault("env", {})["TOKEN"] = "${{ secrets.RELENG_GITHUB_TOKEN }}"
        self.assertIn("workflow: legacy token must remain step-scoped", token_errors(changed))
        for name in self.workflow["jobs"]:
            changed = copy.deepcopy(self.workflow)
            changed["jobs"][name].setdefault("env", {})["TOKEN"] = "${{ secrets.RELENG_GITHUB_TOKEN }}"
            self.assertIn(f"{name}: legacy token must remain step-scoped", token_errors(changed))

    def test_legacy_release_token_negative_control(self):
        for name, job in self.workflow["jobs"].items():
            for index, step in enumerate(job.get("steps", [])):
                if not step.get("run", "").startswith("goreleaser release "):
                    continue
                changed = copy.deepcopy(self.workflow)
                changed["jobs"][name]["steps"][index]["env"]["GITHUB_TOKEN"] = "${{ secrets.RELENG_GITHUB_TOKEN }}"
                self.assertTrue(token_errors(changed), name)


if __name__ == "__main__":
    unittest.main()
