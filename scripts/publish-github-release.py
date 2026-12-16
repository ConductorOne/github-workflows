#!/usr/bin/env python3
"""Publish the enabled verified archives and their unsigned GitHub checksums."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile


def main():
    repo, tag = os.environ["GITHUB_REPOSITORY"], os.environ["RELEASE_TAG"]
    dist = Path(os.environ["VERIFIED_BINARIES"])
    names = sorted(path.name for path in dist.iterdir() if path.name.endswith((".zip", ".tar.gz")))
    macos = os.environ["MACOS_ENABLED"]
    if macos not in ("true", "false"):
        raise ValueError("invalid MACOS_ENABLED")
    platforms = [("linux-amd64", "tar.gz"), ("linux-arm64", "tar.gz")]
    if macos == "true":
        platforms += [("darwin-amd64", "zip"), ("darwin-arm64", "zip")]
    expected = sorted(f"{repo.split('/')[1]}-{tag}-{platform}.{extension}" for platform, extension in platforms)
    if names != expected:
        raise ValueError("GitHub release archives differ from enabled inventory")
    with tempfile.TemporaryDirectory() as temporary:
        checksums = Path(temporary) / f"{repo.split('/')[1]}_{tag.removeprefix('v')}_checksums.txt"
        checksums.write_text("".join(f"{hashlib.sha256((dist / name).read_bytes()).hexdigest()}  {name}\n" for name in names))
        result = subprocess.run(["gh", "api", f"repos/{repo}/releases/tags/{tag}"], capture_output=True, text=True)
        if result.returncode:
            if "HTTP 404" not in result.stderr:
                raise RuntimeError(result.stderr)
            args = ["gh", "release", "create", tag, "--repo", repo, "--verify-tag", "--title", tag,
                    "--notes-file", str(dist / "release-notes.md")]
            if os.environ["GITHUB_RELEASE_PRERELEASE"] == "true":
                args.append("--prerelease")
            subprocess.run(args, check=True)
            release = {"assets": []}
        else:
            release = json.loads(result.stdout)
        assets = {item["name"]: item for item in release["assets"]}
        for path in [*(dist / name for name in names), checksums]:
            if path.name in assets:
                asset = assets[path.name]
                existing = subprocess.check_output(["gh", "api", "-H", "Accept: application/octet-stream", f"repos/{repo}/releases/assets/{asset['id']}"])
                if hashlib.sha256(existing).digest() != hashlib.sha256(path.read_bytes()).digest():
                    raise ValueError("different existing GitHub release asset: " + path.name)
            else:
                subprocess.run(["gh", "release", "upload", tag, str(path), "--repo", repo], check=True)


if __name__ == "__main__":
    main()
