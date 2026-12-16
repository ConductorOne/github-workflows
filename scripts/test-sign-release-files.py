#!/usr/bin/env python3
"""Compile the real provenance helper once; signing uses a credential-free stub."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


class SigningTests(unittest.TestCase):
    def test_one_build_supplies_all_predicates_and_archive_signing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copyfile(ROOT / 'go.mod', root / 'go.mod')
            shutil.copytree(ROOT / 'cmd/release-provenance', root / 'cmd/release-provenance')
            (root / 'scripts').mkdir()
            (root / 'scripts/run-once.sh').symlink_to(ROOT / 'scripts/run-once.sh')
            (root / 'scripts/cosign-errors.sh').symlink_to(ROOT / 'scripts/cosign-errors.sh')
            binaries = root / 'verified/binaries'
            binaries.mkdir(parents=True)
            (binaries / 'example-v1.2.3-linux-arm64.tar.gz').write_bytes(b'archive fixture')
            bin_ = root / 'bin'
            bin_.mkdir()
            (bin_ / 'go').write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$GO_CALLS"\nexec "$REAL_GO" "$@"\n')
            (bin_ / 'cosign').write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SIGN_CALLS"\n')
            for path in bin_.iterdir():
                path.chmod(0o755)
            inputs = {key: '' for key in ('tag', 'release_storage_name', 'go_main_package', 'brew_tap',
                      'dockerfile_template', 'docker_extra_files', 'msi_wxs_path', 'windows_pre_build_script')}
            inputs.update({key: False for key in ('go_source_hygiene', 'go_vulnerability_scan',
                           'verify_module_version', 'lambda', 'docker', 'msi', 'brew', 'macos')})
            inputs['tag'] = 'v1.2.3'
            env = {**os.environ, 'REAL_GO': shutil.which('go'), 'PATH': str(bin_) + os.pathsep + os.environ['PATH'],
                   'GO_CALLS': str(root / 'go-calls'), 'SIGN_CALLS': str(root / 'sign-calls'),
                   'VERIFIED_ROOT': str(root / 'verified'), 'RELEASE_INPUTS': json.dumps(inputs),
                   'VERIFIED_COMMIT': 'a' * 40, 'WORKFLOW_COMMIT': 'b' * 40, 'MSI_ENABLED': 'false',
                   'GITHUB_REPOSITORY': 'ConductorOne/example', 'GITHUB_REF': 'refs/tags/v1.2.3',
                   'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1', 'GOTOOLCHAIN': 'local'}
            result = subprocess.run(['bash', str(ROOT / 'scripts/sign-release-files.sh')],
                                    cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / 'go-calls').read_text().splitlines(),
                             ['build -o _output/bin/release-provenance ./cmd/release-provenance'])
            expected_jobs = {'binaries': 'goreleaser-binaries', 'windows': 'goreleaser-windows',
                             'docker': 'goreleaser-docker', 'checksums': 'goreleaser-binaries'}
            for producer, job in expected_jobs.items():
                predicate = json.loads((root / f'_output/predicates/{producer}.json').read_text())
                self.assertEqual(predicate['buildDefinition']['internalParameters']['buildJobs'][0]['id'], job)
            calls = (root / 'sign-calls').read_text().splitlines()
            self.assertEqual(len(calls), 3)
            self.assertTrue(calls[0].startswith('sign-blob '))
            self.assertIn('--predicate _output/predicates/binaries.json --type slsaprovenance1', calls[1])
            self.assertIn('--type https://spdx.dev/Document', calls[2])


if __name__ == '__main__':
    unittest.main()
