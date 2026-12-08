#!/usr/bin/env python3
"""Exercise every release job's role selection without AWS credentials."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


def load_workflow():
    path = ROOT / ".github/workflows/release.yaml"
    try:
        import yaml
    except ImportError:
        return json.loads(subprocess.check_output(["yq", ".", str(path)], text=True))
    return yaml.safe_load(path.read_text())


class ReleaseLaneTests(unittest.TestCase):
    def test_every_publishing_job_selects_only_the_fleet_test_lane(self):
        jobs = load_workflow()["jobs"]
        role_jobs = {name: step for name, job in jobs.items() for step in job["steps"]
                     if step.get("id") == "role-names"}
        self.assertEqual(set(role_jobs), {"goreleaser-binaries", "goreleaser-windows",
                                         "goreleaser-docker", "publish-release-manifest"})
        for repository in ("ConductorOne/baton-github-test", "ConductorOne/baton-github",
                           "OtherOwner/baton-github-test", "ConductorOne/baton-github-test-extra",
                           "ConductorOne/baton-axiomatic-test"):
            owner, name = repository.split("/")
            lane = repository == "ConductorOne/baton-github-test"
            for job_name, step in role_jobs.items():
                with self.subTest(repository=repository, job=job_name):
                    self.assertEqual(step["env"]["REPOSITORY"], "${{ github.repository }}")
                    self.assertEqual(step["env"]["REPO_OWNER"], "${{ github.event.repository.owner.login }}")
                    self.assertEqual(step["env"]["REPO_NAME"], "${{ github.event.repository.name }}")
                    self.assertEqual(step["working-directory"], "_workflows")
                    with tempfile.NamedTemporaryFile() as output:
                        env = dict(os.environ, REPOSITORY=repository, REPO_OWNER=owner,
                                   REPO_NAME=name, GITHUB_OUTPUT=output.name,
                                   GITHUB_REF="refs/tags/v1.2.3")
                        subprocess.run(["bash", "-euo", "pipefail", "-c", step["run"]],
                                       cwd=ROOT, env=env, check=True)
                        actual = dict(line.split("=", 1) for line in Path(output.name).read_text().splitlines())
                    prefix = "GHA-Artifacts-TestLane-" if lane else "GHA-Artifacts-"
                    expected = {"gha_artifacts_role_name": f"{prefix}{owner}-{name}"}
                    if job_name == "goreleaser-docker":
                        prefix = "GitHubActionsECRPushRole-TestLane-" if lane else "GitHubActionsECRPushRole-"
                        expected["ecr_push_role_name"] = prefix + name
                    self.assertEqual(actual, expected)
                    credential_steps = [s for s in jobs[job_name]["steps"]
                                        if "role-to-assume" in s.get("with", {})]
                    self.assertTrue(credential_steps)
                    for credential in credential_steps:
                        self.assertIn("steps.role-names.outputs.", credential["with"]["role-to-assume"])

    def test_a_lane_destination_does_not_make_another_caller_a_lane(self):
        result = subprocess.check_output([
            "bash", str(ROOT / "scripts/derive-iam-role-name.sh"),
            "--repository", "ConductorOne/baton-other", "--prefix", "GHA-Artifacts-",
            "--suffix", "ConductorOne-baton-github-test"], text=True)
        self.assertEqual(result, "iam_role_name=GHA-Artifacts-ConductorOne-baton-github-test\n")

    def test_pull_only_role_is_not_replaced(self):
        steps = load_workflow()["jobs"]["verify-release"]["steps"]
        roles = [step["with"]["role-to-assume"] for step in steps
                 if "role-to-assume" in step.get("with", {})]
        self.assertEqual(roles, ["arn:aws:iam::025044153841:role/GHA-PublicECRPull"])


if __name__ == "__main__":
    unittest.main()
