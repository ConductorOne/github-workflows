#!/usr/bin/env python3
"""Lint action custody and test its boundaries (PyYAML is supplied by yq).

This checks pin/comment form, not release age or comment truth. Download review
is deliberately bounded to run scalars, not commands reached through scripts.
An exception hashes the entire parsed run scalar, so edits require fresh review;
adding a checksum-looking string never automatically approves a download.
"""
import hashlib
import os
from pathlib import Path
import re
import tempfile
import unittest

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

ROOT = Path(__file__).resolve().parent.parent
SELF_ACTION = "ConductorOne/github-workflows/actions/get-baton@v4"
SELF_SITES = {
    (f"actions/{action}/action.yaml", ("runs", "steps", 0, "uses"))
    for action in ("account-provisioning", "account-status-lifecycle-test", "sync-test")
}
PIN = re.compile(r"[^/\s@]+/[^/\s@]+(?:/[^\s@]+)*@[0-9a-fA-F]{40}\Z")
COMMENT = re.compile(r"\s+# v[0-9]+\.[0-9]+\.[0-9]+(?::.*|\s.*)?\Z")
DOWNLOAD = re.compile(
    r"(?<![\w-])(?:curl|wget)(?:\.exe)?\b|"
    r"(?<![\w-])Invoke-WebRequest\b|"
    r"(?<![\w-])gh(?:\.exe)?\b[^\n;&|]*\brelease\b[^\n;&|]*\bdownload\b", re.IGNORECASE
)
# Non-installing API read only: captures the existing release's prerelease flag.
# Reviewed command: determine-workflows-ref / Capture GitHub Release pre-release setting.
# Each entry must record whether it is an API read or a verified tool download.
# Regression's signed release download authenticates the archive digest, issuer,
# workflow identity, source repository and version tag with cosign before unpacking
# or use (REGR-1.17). It accepts no unverified tool bytes.
REVIEWED_DOWNLOADS = {
    (".github/workflows/release.yaml", "determine-workflows-ref", "github-release"):
        "23d288bdcc91f357678c0a1855a438cafeb28ae5c12899bed0abe8a49738b074",
    (".github/workflows/regression.yaml", "verify", "verifier"):
        "6bcf1d1f4a3f3d07d969d5a01cf48be5e6338111500b43bf79b710e265dd98a1",
}


def fields(node):
    if not isinstance(node, MappingNode):
        return {}
    return {key.value: value for key, value in node.value if isinstance(key, ScalarNode)}


def workflow_files(root):
    candidates = {path for path in (root / ".github/workflows").glob("*")
                  if path.suffix in (".yaml", ".yml")}
    for directory, directories, filenames in os.walk(root):
        directories[:] = [name for name in directories if name not in (".git", "node_modules")]
        candidates.update(Path(directory) / name for name in filenames
                          if name in ("action.yml", "action.yaml"))
    return sorted(candidates)


def lint_file(relative, source):
    errors = []
    lines = source.splitlines()

    def error(node, message):
        errors.append(f"{relative}:{node.start_mark.line + 1}: {message}")

    try:
        document = yaml.compose(source, Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        return [f"{relative}: invalid YAML: {exc}"]

    def walk(node, location=(), ancestors=frozenset()):
        if id(node) in ancestors:
            error(node, "recursive YAML aliases are not supported")
            return
        ancestors = ancestors | {id(node)}
        if isinstance(node, MappingNode):
            values = fields(node)
            for key, value in node.value:
                if not isinstance(key, ScalarNode):
                    continue
                site = location + (key.value,)
                if key.value.lower() == "uses":
                    if not isinstance(value, ScalarNode):
                        error(value, "uses must be a scalar")
                        continue
                    reference = value.value
                    if reference.startswith("./"):
                        continue
                    if reference == SELF_ACTION and (relative, site) in SELF_SITES:
                        continue
                    if not PIN.fullmatch(reference):
                        error(value, "other-repository uses must name a 40-hex commit")
                    # Marks identify the actual scalar, not text that resembles uses
                    # in a comment/run block. Multiline values and aliases elsewhere
                    # cannot borrow a version comment from a different source line.
                    if (key.start_mark.line != value.start_mark.line or
                            value.start_mark.line != value.end_mark.line or
                            not COMMENT.fullmatch(lines[value.end_mark.line][value.end_mark.column:])):
                        error(value, "uses needs a same-line # vN.N.N release comment")
                elif (key.value.lower() == "run" and isinstance(value, ScalarNode) and
                      DOWNLOAD.search(re.sub(r"\\\r?\n", " ", value.value))):
                    job = location[1] if len(location) > 1 and location[0] == "jobs" else "runs"
                    identity = values.get("id", values.get("name"))
                    step = identity.value if isinstance(identity, ScalarNode) else ""
                    digest = hashlib.sha256(value.value.encode()).hexdigest()
                    if REVIEWED_DOWNLOADS.get((relative, job, step)) != digest:
                        error(value, "unreviewed download: check digest before use; review exact file, step and run content")
                walk(value, site, ancestors)
        elif isinstance(node, SequenceNode):
            for index, value in enumerate(node.value):
                walk(value, location + (index,), ancestors)

    walk(document)
    return errors


def lint_tree(root):
    return [error for path in workflow_files(root)
            for error in lint_file(path.relative_to(root).as_posix(), path.read_text())]


class ActionPinTests(unittest.TestCase):
    def check_step(self, step, relative=".github/workflows/fixture.yaml"):
        return lint_file(relative, "jobs:\n  fixture:\n    steps:\n" +
                         "\n".join("      " + line for line in step.splitlines()) + "\n")

    def test_tree(self):
        self.assertEqual(lint_tree(ROOT), [])

    def test_full_pin_comment_subpath_job_and_local(self):
        source = ("jobs:\n  reusable:\n    uses: owner/repo/.github/workflows/build.yaml@" + "a" * 40 +
                  " # v1.2.3\n  local:\n    steps:\n      - uses: ./actions/local\n"
                  "      - uses: owner/repo/sub/action@" + "b" * 40 + " # v2.3.4\n")
        self.assertEqual(lint_file(".github/workflows/fixture.yml", source), [])

    def test_reject_tags_short_pins_and_subpath_tags(self):
        for ref in ("owner/repo@v1", "owner/repo@abc123", "owner/repo/sub/action@main"):
            with self.subTest(ref=ref):
                self.assertTrue(self.check_step("- uses: " + ref + " # v1.2.3"))
        self.assertTrue(lint_file(".github/workflows/job.yml",
                                 "jobs:\n  bad:\n    uses: owner/repo/.github/workflows/x.yml@v1 # v1.2.3\n"))
        self.assertTrue(self.check_step("- Uses: owner/repo@main # v1.2.3"))
        self.assertEqual(self.check_step("- USES: owner/repo@" + "a" * 40 + " # v1.2.3"), [])

    def test_reject_absent_inexact_or_other_line_comment(self):
        for suffix in ("", " # v1", " # owner/repo@v1.2.3", "\n# v1.2.3", " # v1.2.3-rc.1"):
            with self.subTest(suffix=suffix):
                self.assertTrue(self.check_step("- uses: owner/repo@" + "a" * 40 + suffix))

    def test_source_positions_quotes_and_multiline(self):
        errors = self.check_step('- uses: "owner/repo@' + "a" * 40 + '" # v1.2.3')
        self.assertEqual(errors, [])
        errors = self.check_step("- uses: owner/repo@main # v1.2.3")
        self.assertTrue(all(":4:" in error for error in errors))
        self.assertTrue(self.check_step("- uses: >-\n    owner/repo@" + "a" * 40 + " # v1.2.3"))

    def test_only_three_exact_self_sites(self):
        for path, _ in SELF_SITES:
            source = "runs:\n  steps:\n    - name: Download Baton\n      uses: " + SELF_ACTION + "\n"
            self.assertEqual(lint_file(path, source), [])
            self.assertTrue(lint_file("actions/other/action.yaml", source))
            moved = source.replace("    - name: Download Baton", "    - run: echo before\n    - name: Download Baton")
            self.assertTrue(lint_file(path, moved))
            self.assertTrue(lint_file(path, source.replace("@v4", "@v5")))
        self.assertTrue(self.check_step("- uses: " + SELF_ACTION))

    def test_yaml_not_text_matching(self):
        self.assertEqual(self.check_step("- run: |\n    echo 'uses: owner/repo@main'\n# uses: owner/repo@main"), [])
        self.assertTrue(self.check_step("- uses: [owner/repo@main]"))
        self.assertTrue(lint_file(".github/workflows/broken.yaml", "jobs: ["))

    def test_all_covered_download_commands_fail_closed(self):
        for command in ("curl -fsSL https://example.test/tool | sh", "wget https://example.test/tool",
                        "Invoke-WebRequest -Uri https://example.test/tool", "gh release download v1 -R owner/repo",
                        "& curl.exe https://example.test/tool", "GH release download v1",
                        "gh release -R owner/repo download v1",
                        "gh release \\\n  download v1",
                        "gh release \\\n  -R owner/repo download v1"):
            with self.subTest(command=command):
                self.assertTrue(self.check_step("- run: |\n    " + command.replace("\n", "\n    ")))

    def test_download_exception_binds_file_step_and_entire_command(self):
        path = ".github/workflows/release.yaml"
        source = (ROOT / path).read_text()
        self.assertEqual(lint_file(path, source), [])
        self.assertTrue(lint_file(".github/workflows/copied.yaml", source))
        self.assertTrue(lint_file(path, source.replace("id: github-release", "id: copied")))
        self.assertTrue(lint_file(path, source.replace("--max-time 30", "--max-time 31")))
        self.assertTrue(lint_file(path, source.replace('          response="$RUNNER_TEMP/github-release-preflight.json"',
                        '          curl https://example.test/tool | sh\n'
                        '          response="$RUNNER_TEMP/github-release-preflight.json"')))

    def test_regression_download_exception_binds_entire_verification(self):
        path = ".github/workflows/regression.yaml"
        source = (ROOT / path).read_text()
        self.assertEqual(lint_file(path, source), [])
        self.assertTrue(lint_file(".github/workflows/copied.yaml", source))
        for old, new in (
                ("id: verifier", "id: copied"),
                ("cosign verify-blob", "echo verify-blob"),
                ("--max-time 60", "--max-time 61"),
                ("--certificate-identity https://", "--certificate-identity-regexp https://"),
                ("--certificate-github-workflow-repository ConductorOne/baton-regression",
                 "--certificate-github-workflow-repository ConductorOne/other"),
                ('--certificate-github-workflow-ref "refs/tags/$version"',
                 '--certificate-github-workflow-ref "refs/tags/v0.0.1"')):
            with self.subTest(old=old):
                self.assertIn(old, source)
                self.assertTrue(lint_file(path, source.replace(old, new)))

    def test_new_action_manifests_and_both_workflow_extensions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = ("action.yml", "nested/action.yaml", ".github/workflows/test.yml", ".github/workflows/test.yaml")
            for relative in paths:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("runs:\n  steps:\n    - uses: owner/repo@main\n")
            self.assertEqual({p.relative_to(root).as_posix() for p in workflow_files(root)}, set(paths))
            self.assertEqual(len(lint_tree(root)), len(paths) * 2)
            for relative in ("node_modules/package/action.yml", ".git/worktrees/lane/action.yaml",
                             "tools/node_modules/nested/action.yml"):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("runs:\n  steps:\n    - uses: owner/repo@main\n")
            self.assertEqual({p.relative_to(root).as_posix() for p in workflow_files(root)}, set(paths))
            self.assertEqual(len(lint_tree(root)), len(paths) * 2)


if __name__ == "__main__":
    unittest.main()
