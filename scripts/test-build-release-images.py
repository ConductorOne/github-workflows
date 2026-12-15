#!/usr/bin/env python3
"""Execute the image builder wrapper, preserving GoReleaser's clean-tree gate."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


class ImageBuildTests(unittest.TestCase):
    def test_both_exports_do_not_dirty_source_and_keep_current_labels(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            caller = root / '_caller'
            caller.mkdir()
            subprocess.run(['git', 'init', '-q', str(caller)], check=True)
            (caller / '.gitignore').write_text('dist/\n')
            # Create a fixture commit without touching an operator repository/index.
            subprocess.run(['git', '-C', str(caller), 'add', '.gitignore'], check=True)
            subprocess.run(['git', '-C', str(caller), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                            'commit', '-qm', 'fixture'], check=True)
            commit = subprocess.check_output(['git', '-C', str(caller), 'rev-parse', 'HEAD'], text=True).strip()
            bin_ = root / 'bin'
            bin_.mkdir()
            (bin_ / 'goreleaser').write_text('''#!/usr/bin/env python3
import os, pathlib, subprocess, sys
assert sys.argv[1:3] == ['build', '--clean']
assert os.environ['GORELEASER_CURRENT_TAG'] == 'v1.2.3'
assert not subprocess.check_output(['git', 'status', '--porcelain']), 'caller source became dirty before second build'
kind = 'oci' if 'docker.yaml' in sys.argv[-1] else 'lambda'
for arch in (['amd64_v1', 'arm64_v8.0'] if kind == 'oci' else ['arm64_v8.0']):
    binary = pathlib.Path('dist') / kind / ('linux_linux_' + arch) / 'example'
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text('binary')
''')
            (bin_ / 'docker').write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
assert args[:2] == ['buildx', 'build']
with open(os.environ['CALLS'], 'a') as log: log.write(json.dumps(args) + '\\n')
output = args[args.index('--output') + 1]
pathlib.Path(output.split('dest=')[1]).write_text('image export')
context = pathlib.Path(args[-1])
if 'type=oci' in output:
    assert (context / 'linux/amd64/example').is_file()
    assert (context / 'linux/arm64/example').is_file()
else:
    assert (context / 'example').is_file()
''')
            for path in bin_.iterdir():
                path.chmod(0o755)
            env = {**os.environ, 'PATH': str(bin_) + os.pathsep + os.environ['PATH'], 'REPO_NAME': 'example',
                   'RELEASE_TAG': 'v1.2.3', 'GORELEASER_CURRENT_TAG': 'v1.2.3', 'PUBLIC_IMAGE': 'true',
                   'LAMBDA_IMAGE': 'true', 'GITHUB_REPOSITORY': 'ConductorOne/example', 'CALLS': str(root / 'calls')}
            result = subprocess.run(['bash', str(ROOT / 'scripts/build-release-images.sh')], cwd=caller, env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(subprocess.check_output(['git', '-C', str(caller), 'status', '--porcelain']), b'')
            self.assertEqual({path.name for path in (root / '_image-handoff').iterdir()}, {'public.oci.tar', 'lambda.docker.tar'})
            calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
            self.assertEqual(len(calls), 2)
            for args in calls:
                self.assertIn('org.opencontainers.image.revision=' + commit, args)
                self.assertIn('org.opencontainers.image.version=1.2.3', args)
                self.assertTrue(any(value.startswith('org.opencontainers.image.created=') for value in args))
            self.assertIn('--attest=type=sbom', calls[0])
            self.assertIn('--attest=type=provenance,mode=min,version=v1', calls[0])
            self.assertIn('type=oci,oci-artifact=true,dest=', calls[0][calls[0].index('--output') + 1])
            self.assertEqual(calls[0][calls[0].index('--platform') + 1], 'linux/amd64,linux/arm64')
            self.assertEqual(calls[1][calls[1].index('--platform') + 1], 'linux/arm64')
            self.assertIn('--provenance=false', calls[1])
            self.assertIn('--sbom=false', calls[1])


if __name__ == '__main__':
    unittest.main()
