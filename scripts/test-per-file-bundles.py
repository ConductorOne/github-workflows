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
        output = work / "_workflows/_output"
        output.mkdir(parents=True)
        (work / "_workflows/scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        caller = work / "_caller"
        caller.mkdir()
        dist = work / "dist"
        dist.mkdir()
        uploaded = work / "uploaded"
        uploaded.mkdir()
        windows_dist = work / "windows-dist"
        windows_dist.mkdir()
        bin_dir = work / "bin"
        bin_dir.mkdir()
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
               "FIXTURE_UPLOADS": str(uploaded), "FIXTURE_COSIGN_LOG": str(work / "cosign.jsonl"),
               "BUCKET": "fixture", "DIRECTORY": "releases/ConductorOne/example/v1.2.3",
               "REPO_NAME": "example", "VERSION": "v1.2.3", "GITHUB_OUTPUT": str(work / "outputs")}
        (bin_dir / "cosign").write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["FIXTURE_COSIGN_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0].startswith("verify"):
    assert args[args.index("--certificate-github-workflow-repository") + 1] == "ConductorOne/example"
    assert pathlib.Path(args[args.index("--certificate-github-workflow-repository") - 1]).is_file()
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

        files = ["example-v1.2.3-linux-amd64.tar.gz", "example-v1.2.3-darwin-arm64.zip",
                 "example-v1.2.3-windows-amd64.zip", "example_v1.2.3_windows_amd64.msi"]
        for name in files:
            artifact_dir = windows_dist if "windows" in name else dist
            (artifact_dir / name).write_bytes(b"release fixture\n")
            for suffix in (".provenance.sigstore.json", ".sbom.sigstore.json"):
                (artifact_dir / (name + suffix)).write_text("{}\n")

        # Execute each configured sign-blob command, with the same per-artifact
        # environment expansion used by GoReleaser. Its output registration must
        # name the bundle, not a nonexistent default .sig file.
        for template, names in (("binaries", files[:2]), ("windows", files[2:])):
            artifact_dir = dist if template == "binaries" else windows_dist
            text = (ROOT / f"templates/.goreleaser-{template}-template.yaml.tmpl").read_text()
            values = {"REPO_NAME": "example", "GO_MAIN_PACKAGE": "./cmd/example", "BREW_TAP": "homebrew-baton",
                      "GITHUB_RELEASE_PRERELEASE": "false", "WXS_PATH": "app.wxs", "WINDOWS_BEFORE_HOOKS_BLOCK": ""}
            text = re.sub(r"\$\{(\w+)\}", lambda match: values[match[1]], text)
            rendered = work / f"{template}.yaml"
            rendered.write_text(text)
            signs = query(".signs", rendered)
            assert len(signs) == (1 if template == "binaries" else 2)
            for name in names:
                config = signs[-1] if name.endswith(".msi") else signs[0]
                assert "certificate" not in config
                assert config["signature"] == "{{ .Env.artifact }}.sigstore.json"
                replacements = {"{{ .Env.artifact }}": str(artifact_dir / name),
                                "{{ .Env.signature }}": str(artifact_dir / (name + ".sigstore.json"))}
                args = [replacements.get(arg, arg) for arg in config["args"]]
                args = [arg.replace("{{ .Env.signature }}", replacements["{{ .Env.signature }}"]) for arg in args]
                run([config["cmd"], *args], cwd=caller, env=env)
                assert (artifact_dir / (name + ".sigstore.json")).is_file()

        checksums = "example_1.2.3_checksums.txt"
        hashes = "".join(f"{hashlib.sha256((dist / name).read_bytes()).hexdigest()}  {name}\n" for name in files[:2])
        (dist / checksums).write_text(hashes)
        manifest = json.loads(run(["go", "run", "./cmd/generate-manifest", "-asset-dir", str(dist),
            "-repo-name", "example", "-org-name", "ConductorOne", "-tag", "v1.2.3", "-base-url", BASE], cwd=ROOT, env=env))
        windows = json.loads(run(["go", "run", "./cmd/generate-windows-manifest", "-dist-dir", str(windows_dist),
            "-cdn-base-url", "https://dist.conductorone.com", "-s3-directory", env["DIRECTORY"]], cwd=ROOT, env=env))
        assert set(windows) == {"windows-amd64", "windows-amd64-msi"}
        manifest["assets"].update(windows)
        assert len(manifest["assets"]) == 5
        for asset in manifest["assets"].values():
            assert asset["signatureHref"] == asset["href"] + ".sigstore.json"
            assert not asset.get("certificateHref")
        env.update(BINARIES_CHECKSUMS=hashes, WINDOWS_MANIFEST=json.dumps(windows))

        def run_step(name: str) -> None:
            script = step(name)["run"]
            replacements = {"github.repository": "ConductorOne/example", "github.run_id": "123",
                "needs.determine-workflows-ref.outputs.ref": "fixture-workflow-sha",
                "env.S3_BUCKET": env["BUCKET"], "env.CDN_BASE_URL": "https://dist.conductorone.com",
                "needs.goreleaser-binaries.outputs.s3_directory": env["DIRECTORY"]}
            script = re.sub(r"\$\{\{\s*(.*?)\s*\}\}", lambda match: replacements[match[1]], script)
            run(["bash", "-c", script], cwd=output, env=env)

        (output / "manifest.json").write_text(json.dumps(manifest))
        run_step("Create unified checksums file")
        run_step("Update manifest checksums hash")
        run_step("Sign final manifest.json")
        for artifact_dir in (dist, windows_dist):
            run(["bash", str(ROOT / "scripts/upload-release-artifacts.sh"), "--bucket", "fixture",
                 "--directory", env["DIRECTORY"], "--base-dir", str(artifact_dir)], cwd=work, env=env)
        run_step("Upload checksums to S3")
        run_step("Upload manifest.json to S3")

        # Check declared URLs against the actual uploaded bytes, not just a list
        # of glob patterns. Checksums originate in the final output directory.
        final = json.loads((output / "manifest.json").read_text())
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
        release_files = list((uploaded / env["DIRECTORY"]).iterdir())
        assert {path.name for path in release_files if path.suffix in (".sig", ".cert")} == {"manifest.json.sig", "manifest.json.cert"}
        assert (uploaded / env["DIRECTORY"] / checksums).read_bytes() == (output / checksums).read_bytes()
        run(["bash", str(ROOT / "scripts/validate-release-artifacts.sh"), "ConductorOne/example", "v1.2.3"], cwd=work,
            env={**env, "EXPECTED_REPOSITORY": "ConductorOne/example", "COSIGN_VERIFY_ATTEMPTS": "1"})
        verification = query('.jobs."verify-release".steps[] | select(.name == "Validate release artifacts")')
        assert verification["env"]["EXPECTED_REPOSITORY"] == "${{ github.repository }}"
        assert verification["env"]["EXPECTED_WORKFLOW_REF"] == "${{ job.workflow_ref }}"
    print("per-file bundle generation, manifest, upload and validation fixture passed")


if __name__ == "__main__":
    main()
