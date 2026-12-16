#!/usr/bin/env python3
"""Exercise per-file bundle producers, manifest generators, uploads and validation.

cosign/AWS/curl are fixtures; Go generators and workflow shell steps are real.
The separate test-per-file-bundles-real.sh covers real cosign cryptography.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/release.yaml"
BASE = "https://dist.conductorone.com/releases/ConductorOne/example/v1.2.3"


def query(expression: str, path: Path = WORKFLOW) -> object:
    return json.loads(subprocess.check_output(["yq", expression, str(path)], text=True))


def step(name: str) -> dict:
    return query('.jobs."publish-release-manifest".steps[] | select(.name == ' + json.dumps(name) + ')')


def run(command: list[str], *, cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True)
    assert result.returncode == 0, (command, result.stdout, result.stderr)
    return result.stdout


def test_workflow_ref_gate() -> None:
    jobs = query(".jobs")
    job = jobs["determine-workflows-ref"]
    gate = next(item for item in job["steps"] if item.get("name") == "Validate release workflow ref")
    assert "if" not in gate and not gate.get("continue-on-error")
    assert gate["env"] == {
        "EXPECTED_REPOSITORY": "${{ github.repository }}",
        "EXPECTED_WORKFLOW_REF": "${{ job.workflow_ref }}",
    }
    workflow = "ConductorOne/github-workflows/.github/workflows/release.yaml@"
    refs = ["refs/tags/v4", "refs/tags/v5", "refs/heads/test.branch",
            "refs/heads/test+branch", "0123456789012345678901234567890123456789"]
    invalid = ["", workflow + ".*", workflow + "short-sha",
               workflow + "refs/heads/with space", workflow + "refs/heads/with\nnewline",
               "OtherOrg/github-workflows/.github/workflows/release.yaml@refs/tags/v4",
               "ConductorOne/github-workflows/.github/workflows/other.yaml@refs/tags/v4"]
    repositories = ["ConductorOne/example", "ConductorOne/baton-runner",
                    "ConductorOne/baton-github-test", "OtherOrg/baton-github-test",
                    "ConductorOne/baton-github-test-lookalike"]
    for repository in repositories:
        for expected_ref in [workflow + ref for ref in refs] + invalid:
            result = subprocess.run(["bash", "-e", "-c", gate["run"]], cwd=ROOT,
                env={**os.environ, "EXPECTED_REPOSITORY": repository,
                     "EXPECTED_WORKFLOW_REF": expected_ref}, text=True, capture_output=True)
            allowed = expected_ref == workflow + "refs/tags/v4" or (
                repository == "ConductorOne/baton-github-test"
                and expected_ref in [workflow + ref for ref in refs])
            assert (result.returncode == 0) == allowed, (repository, expected_ref, result.stdout, result.stderr)

    def depends_on_gate(name: str) -> bool:
        needs = jobs[name].get("needs", [])
        if isinstance(needs, str):
            needs = [needs]
        return "determine-workflows-ref" in needs or any(depends_on_gate(need) for need in needs)

    for name in ["goreleaser-binaries", "goreleaser-windows", "goreleaser-docker",
                 "publish-release-manifest", "record-registry-api"]:
        assert depends_on_gate(name), name
        assert "always()" not in jobs[name].get("if", ""), name
    print("pre-publish workflow-ref gate: 60 caller/ref cases and publishing dependencies passed")


def main() -> None:
    test_workflow_ref_gate()
    with tempfile.TemporaryDirectory(prefix="per-file-bundles-") as temporary:
        work = Path(temporary)
        workflows = work / "_workflows"
        workflows.mkdir()
        for name in ("scripts", "cmd", "pb", "go.mod", "go.sum"):
            (workflows / name).symlink_to(ROOT / name, target_is_directory=(ROOT / name).is_dir())
        output = workflows / "_output"
        verified = work / "verified"
        dist = verified / "binaries"
        windows_dist = verified / "windows"
        dist.mkdir(parents=True)
        windows_dist.mkdir()
        uploaded = work / "uploaded"
        uploaded.mkdir()
        bin_dir = work / "bin"
        bin_dir.mkdir()
        inputs = {"tag": "v1.2.3", "release_storage_name": "", "go_main_package": "", "brew_tap": "homebrew-baton",
                  "go_source_hygiene": False, "go_vulnerability_scan": False, "verify_module_version": False,
                  "lambda": False, "docker": False, "dockerfile_template": "", "docker_extra_files": "",
                  "msi": True, "msi_wxs_path": "", "windows_pre_build_script": "", "brew": False, "macos": True}
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
               "FIXTURE_UPLOADS": str(uploaded), "FIXTURE_COSIGN_LOG": str(work / "cosign.jsonl"),
               "S3_BUCKET": "fixture", "S3_DIRECTORY": "releases/ConductorOne/example/v1.2.3",
               "REPO_NAME": "example", "REPO_OWNER": "ConductorOne", "RELEASE_TAG": "v1.2.3",
               "GITHUB_OUTPUT": str(work / "outputs"), "VERIFIED_ROOT": str(verified),
               "RELEASE_INPUTS": json.dumps(inputs), "VERIFIED_COMMIT": "a" * 40, "WORKFLOW_COMMIT": "b" * 40,
               "GITHUB_REPOSITORY": "ConductorOne/example", "GITHUB_REF": "refs/tags/v1.2.3",
               "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2", "MSI_ENABLED": "true",
               "PUBLIC_IMAGE": "true", "LAMBDA_IMAGE": "true", "CDN_BASE_URL": "https://dist.conductorone.com",
               "RELEASED_AT": "2026-12-14T18:00:00Z"}
        (bin_dir / "cosign").write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["FIXTURE_COSIGN_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0].startswith("verify"):
    assert args[args.index("--certificate-github-workflow-repository") + 1] == "ConductorOne/example"
    subject = args[args.index("--certificate-github-workflow-repository") - 1]
    if args[0] == "verify-attestation":
        assert subject == "public.ecr.aws/conductorone/example@sha256:" + "c" * 64
    else:
        assert pathlib.Path(subject).is_file()
else:
    options = {}
    for i, arg in enumerate(args):
        if arg.startswith("--"):
            key, sep, value = arg.partition("=")
            options[key] = value if sep else (args[i+1] if i+1 < len(args) else "")
    if args[0] == "sign-blob" and "--output-signature" not in options:
        assert "--new-bundle-format" in options
        assert options["--bundle"].endswith(".sigstore.json")
    for key in ("--bundle", "--output-signature", "--output-certificate"):
        if key in options:
            pathlib.Path(options[key]).write_text("{}\\n")
''')
        (bin_dir / "aws").write_text('''#!/usr/bin/env python3
import os, pathlib, shutil, sys
args = sys.argv[1:]
if args[:2] == ["s3api", "head-object"]:
    sys.exit(255)
assert args[:2] == ["s3api", "put-object"]
source = pathlib.Path(args[args.index("--body") + 1])
assert source.is_file(), source
key = args[args.index("--key") + 1]
target = pathlib.Path(os.environ["FIXTURE_UPLOADS"]) / key
target.parent.mkdir(parents=True, exist_ok=True)
assert not target.exists(), key
shutil.copyfile(source, target)
''')
        (bin_dir / "curl").write_text('''#!/usr/bin/env python3
import os, pathlib, shutil, sys
args = sys.argv[1:]
url = next(arg for arg in args if arg.startswith("https://"))
source = pathlib.Path(os.environ["FIXTURE_UPLOADS"]) / url.removeprefix("https://dist.conductorone.com/")
if not source.is_file():
    sys.exit(22)
if "-o" in args:
    shutil.copyfile(source, args[args.index("-o") + 1])
''')
        for executable in bin_dir.iterdir():
            executable.chmod(0o755)


        files = ["example-v1.2.3-linux-amd64.tar.gz", "example-v1.2.3-linux-arm64.tar.gz",
                 "example-v1.2.3-darwin-amd64.zip", "example-v1.2.3-darwin-arm64.zip",
                 "example-v1.2.3-windows-amd64.zip", "example_v1.2.3_windows_amd64.msi"]
        for name in files:
            artifact_dir = windows_dist if "windows" in name else dist
            (artifact_dir / name).write_bytes(b"release fixture\n")
            (artifact_dir / (name + ".sbom.json")).write_text(json.dumps({"spdxVersion": "SPDX-2.3", "name": name}))
        run(["bash", str(ROOT / "scripts/sign-release-files.sh")], cwd=workflows, env=env)
        for name in files:
            artifact_dir = windows_dist if "windows" in name else dist
            for suffix in (".sigstore.json", ".provenance.sigstore.json", ".sbom.sigstore.json"):
                assert (artifact_dir / (name + suffix)).is_file()
        image_dir = output / "images"
        image_dir.mkdir()
        public_digest, lambda_digest = "sha256:" + "c" * 64, "sha256:" + "d" * 64
        (image_dir / "public.digest").write_text(public_digest)
        (image_dir / "lambda.digest").write_text(lambda_digest)
        (image_dir / "example_1.2.3_digests.txt").write_text(public_digest + "  public.ecr.aws/conductorone/example:1.2.3\n")
        (image_dir / "example_1.2.3_lambda_digests.txt").write_text(lambda_digest + "  168442440833.dkr.ecr.us-west-2.amazonaws.com/example:1.2.3-arm64\n")
        run(["bash", str(ROOT / "scripts/finalize-release.sh")], cwd=workflows, env=env)
        checksums = "example_1.2.3_checksums.txt"
        actual = (output / checksums).read_text().splitlines()
        assert len(actual) == 6
        for name in files:
            artifact_dir = windows_dist if "windows" in name else dist
            assert f"{hashlib.sha256((artifact_dir / name).read_bytes()).hexdigest()}  {name}" in actual
        calls = [json.loads(line) for line in (work / "cosign.jsonl").read_text().splitlines()]
        assert len(calls) == 21  # three per archive/installer, checksums signature+provenance, manifest
        for args in calls:
            assert args.count("--fulcio-auth-flow=token") == 1
            assert args.count("--oidc-provider=github-actions") == 1
        # Check declared URLs against the actual uploaded bytes, not just a list
        # of glob patterns. Checksums originate in the final output directory.
        final = json.loads((output / "manifest.json").read_text())
        assert final["images"]["ecrPublic"]["digest"] == public_digest
        assert final["images"]["lambda-arm64"]["digest"] == lambda_digest
        assert final["images"]["lambda-arm64"]["uri"] == "168442440833.dkr.ecr.us-west-2.amazonaws.com/example@" + lambda_digest
        def check_urls(value: object) -> None:
            if isinstance(value, dict):
                for key, child in value.items():
                    if key in ("href", "signatureHref", "certificateHref", "signatureBundleHref", "bundleHref") and child:
                        assert (uploaded / child.removeprefix("https://dist.conductorone.com/")).is_file(), child
                    else:
                        check_urls(child)
            elif isinstance(value, list):
                for child in value:
                    check_urls(child)
        check_urls(final)
        release_files = list((uploaded / env["S3_DIRECTORY"]).iterdir())
        assert {path.name for path in release_files if path.suffix in (".sig", ".cert")} == {"manifest.json.sig", "manifest.json.cert"}
        assert (uploaded / env["S3_DIRECTORY"] / checksums).read_bytes() == (output / checksums).read_bytes()
        run(["bash", str(ROOT / "scripts/validate-release-artifacts.sh"), "ConductorOne/example", "v1.2.3"], cwd=work,
            env={**env, "EXPECTED_REPOSITORY": "ConductorOne/example", "COSIGN_VERIFY_ATTEMPTS": "1"})
        verification = query('.jobs."verify-release".steps[] | select(.name == "Validate release artifacts")')
        assert verification["env"]["EXPECTED_REPOSITORY"] == "${{ github.repository }}"
        assert verification["env"]["EXPECTED_WORKFLOW_REF"] == "${{ job.workflow_ref }}"
    print("per-file bundle generation, manifest, upload and validation fixture passed")


if __name__ == "__main__":
    main()
