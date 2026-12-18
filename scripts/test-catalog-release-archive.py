#!/usr/bin/env python3
"""Archive SBOM hooks from GoReleaser's dist cwd; optional real Syft smoke."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parent.parent
RENDER = runpy.run_path(ROOT / 'scripts/test-release-config-templates.py')


def archive_config(name):
    values = dict(REPO_NAME='example', GO_MAIN_PACKAGE='./', WXS_PATH='app.wxs',
                  GITHUB_RELEASE_PRERELEASE='true', WINDOWS_BEFORE_HOOKS_BLOCK='')
    rendered = RENDER['render'](RENDER['TEMPLATES'][name], values)
    config = json.loads(subprocess.check_output(['yq', '.'], input=rendered.encode()))
    return config['sboms'][0]


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='release.brew1-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.dist = self.root / '_caller/dist'
        self.dist.mkdir(parents=True)
        scripts = self.root / '_workflows/scripts'
        scripts.mkdir(parents=True)
        shutil.copyfile(ROOT / 'scripts/catalog-release-archive.sh', scripts / 'catalog-release-archive.sh')
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        stub = self.bin / 'syft'
        stub.write_text('''#!/usr/bin/env bash
set -euo pipefail
printf '%s\\0' "$@" > "$CAPTURE/args"
pwd > "$CAPTURE/cwd"
printf '%s' "$SYFT_FILE_METADATA_CATALOGER_ENABLED" > "$CAPTURE/metadata"
cp "$4" "$CAPTURE/scan-bytes"
printf 'diagnostic\\n' >&2
if [[ "$STATUS" != 0 ]]; then exit "$STATUS"; fi
printf '{"spdxVersion":"SPDX-2.3"}\\n' > sbom.json
''', newline='\n')
        stub.chmod(0o755)
        self.env = dict(os.environ, PATH=f'{self.bin}{os.pathsep}{os.environ["PATH"]}',
                        CAPTURE=str(self.root), STATUS='0', TMPDIR=str(self.root))

    def invoke(self, template, archive, document, env=None):
        config = archive_config(template)
        self.assertEqual(config['artifacts'], 'archive')
        args = [arg.replace('{{ .Env.artifact }}', archive).replace('{{ .Env.document }}', document)
                for arg in config['args']]
        environment = dict(self.env if env is None else env)
        environment.update(item.split('=', 1) for item in config['env'])
        return subprocess.run([shutil.which(config['cmd']), *args], cwd=self.dist,
                              env=environment, capture_output=True)

    def test_rendered_hooks_preserve_bytes_name_output_and_metadata(self):
        for template, suffix in [('linux', '.tar.gz'), ('binaries', '.zip'), ('windows', '.zip')]:
            with self.subTest(template=template):
                archive = f'example-v1.2.3-test.brew1 with spaces{suffix}'
                document = archive + '.sbom.json'
                payload = b'archive bytes\x00\xff'
                (self.dist / archive).write_bytes(payload)
                result = self.invoke(template, archive, document)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, b'diagnostic\n')
                self.assertEqual((self.root / 'scan-bytes').read_bytes(), payload)
                self.assertEqual((self.dist / archive).read_bytes(), payload)
                self.assertEqual(json.loads((self.dist / document).read_text()), {'spdxVersion': 'SPDX-2.3'})
                self.assertEqual((self.root / 'args').read_bytes().split(b'\0')[:-1], [
                    b'scan', b'--from', b'local-file', ('archive' + suffix).encode(),
                    b'--source-name', archive.encode(), b'--output', b'spdx-json=sbom.json', b'--enrich', b'all'])
                self.assertEqual((self.root / 'metadata').read_text(), 'true')
                self.assertFalse(Path((self.root / 'cwd').read_text().strip()).exists())

    def test_failure_is_not_retried_or_replaced_with_an_empty_document(self):
        archive = 'example-test.brew1.tar.gz'
        (self.dist / archive).write_bytes(b'input')
        self.env['STATUS'] = '17'
        result = self.invoke('linux', archive, 'failed.sbom.json')
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(result.stderr, b'diagnostic\n')
        self.assertFalse((self.dist / 'failed.sbom.json').exists())
        self.assertFalse(Path((self.root / 'cwd').read_text().strip()).exists())

    def test_unsupported_input_refused_before_syft(self):
        result = self.invoke('linux', 'example.msi', 'installer.sbom.json')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.root / 'args').exists())

    @unittest.skipUnless(os.environ.get('SYFT_ARCHIVE_SMOKE'), 'set SYFT_ARCHIVE_SMOKE to a verified Syft binary for real package discovery')
    def test_real_syft_discovers_archived_go_dependency(self):
        # Local replacement keeps the compiled, dependency-bearing fixture offline.
        source = self.root / 'source'
        dependency = source / 'dependency'
        dependency.mkdir(parents=True)
        (source / 'go.mod').write_text('module example.com/archive-fixture\n\ngo 1.24\n\nrequire example.com/archive-dependency v1.2.3\nreplace example.com/archive-dependency => ./dependency\n')
        (dependency / 'go.mod').write_text('module example.com/archive-dependency\n\ngo 1.24\n')
        (dependency / 'dependency.go').write_text('package dependency\nfunc Value() string { return "fixture" }\n')
        (source / 'main.go').write_text('package main\nimport "example.com/archive-dependency"\nfunc main() { println(dependency.Value()) }\n')
        binary = source / 'example'
        subprocess.run(['go', 'build', '-o', str(binary), '.'], cwd=source, check=True,
                       env=dict(os.environ, GOTOOLCHAIN='local', GOPROXY='off', CGO_ENABLED='0'))
        shutil.copyfile(Path(os.environ['SYFT_ARCHIVE_SMOKE']).resolve(), self.bin / 'syft')
        # The synthetic module has no remote licence to enrich. Keep this smoke
        # offline; production still receives --enrich all without this override.
        self.env.update(SYFT_GOLANG_SEARCH_REMOTE_LICENSES='false', SYFT_CHECK_FOR_APP_UPDATE='false')
        self.env.pop('GOPROXY', None)
        for template, suffix in [('linux', '.tar.gz'), ('binaries', '.zip'), ('windows', '.zip')]:
            with self.subTest(template=template):
                archive = f'example-v0.0.1-test.brew1.g3.1{suffix}'
                path = self.dist / archive
                if suffix == '.tar.gz':
                    with tarfile.open(path, 'w:gz') as output:
                        output.add(binary, arcname='example')
                else:
                    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as output:
                        output.write(binary, arcname='example')
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                for _ in range(3):
                    result = self.invoke(template, archive, archive + '.sbom.json')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    document = json.loads((self.dist / (archive + '.sbom.json')).read_text())
                    self.assertEqual(document['spdxVersion'], 'SPDX-2.3')
                    self.assertEqual(document['name'], archive)
                    packages = {p['name']: p for p in document['packages']}
                    self.assertIn('example.com/archive-dependency', packages)
                    self.assertIn('stdlib', packages)
                    self.assertTrue(any(c.get('checksumValue') == digest
                                        for p in document['packages'] for c in p.get('checksums', [])))
                    self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)


if __name__ == '__main__':
    unittest.main()
