#!/usr/bin/env python3
"""Publisher compatibility fixtures; no GitHub, signing or AWS credentials."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tarfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


class PublicationTests(unittest.TestCase):
    def test_lambda_push_digest_media_types_config_and_existing_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            verified = root / 'verified/docker'
            verified.mkdir(parents=True)
            config = b'{"architecture":"arm64","os":"linux","config":{"Entrypoint":["/example","lambda"]}}'
            manifest = json.dumps([{'Config': 'config.json', 'Layers': ['layer.tar']}]).encode()
            with tarfile.open(verified / 'lambda.docker.tar', 'w') as archive:
                for name, content in (('config.json', config), ('manifest.json', manifest), ('layer.tar', b'layer')):
                    member = tarfile.TarInfo(name)
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
            registry = {'schemaVersion': 2, 'mediaType': 'application/vnd.docker.distribution.manifest.v2+json',
                        'config': {'mediaType': 'application/vnd.docker.container.image.v1+json',
                                   'digest': 'sha256:' + hashlib.sha256(config).hexdigest()},
                        'layers': [{'mediaType': 'application/vnd.docker.image.rootfs.diff.tar.gzip'}]}
            descriptor_file = root / 'verified/image-descriptors.json'
            descriptor_file.write_text(json.dumps({'lambda.docker.tar': registry['config']['digest']}))
            bin_ = root / 'bin'
            bin_.mkdir()
            (bin_ / 'aws').write_text('''#!/usr/bin/env python3
import os, sys
if os.environ.get("ACCESS_DENIED") == "true":
    print("AccessDeniedException: not authorized to perform ecr:DescribeImages", file=sys.stderr)
    sys.exit(254)
elif os.environ.get("EXISTING") == "true":
    print('{"imageDetails":[{"imageDigest":"existing"}]}')
else:
    print("ImageNotFoundException", file=sys.stderr)
    sys.exit(254)
''')
            (bin_ / 'skopeo').write_text('''#!/usr/bin/env python3
import hashlib, os, pathlib, sys
raw = pathlib.Path(os.environ["REGISTRY_FIXTURE"]).read_bytes()
args = sys.argv[1:]
with open(os.environ["SKOPEO_CALLS"], "a") as log: log.write(args[0] + "\\\\n")
if args[0] == "copy":
    assert "docker-archive:" + os.environ["VERIFIED_ROOT"] + "/docker/lambda.docker.tar" in args
    pathlib.Path(args[args.index("--digestfile") + 1]).write_text("sha256:" + hashlib.sha256(raw).hexdigest())
else:
    assert args[0] == "inspect" and "--raw" in args
    sys.stdout.buffer.write(raw)
''')
            for path in bin_.iterdir():
                path.chmod(0o755)
            env = {**os.environ, 'PATH': str(bin_) + os.pathsep + os.environ['PATH'],
                   'VERIFIED_ROOT': str(root / 'verified'), 'REPO_NAME': 'example', 'RELEASE_TAG': 'v1.2.3',
                   'REGISTRY_FIXTURE': str(root / 'registry.json'), 'SKOPEO_CALLS': str(root / 'calls')}
            def invoke(document, **extra):
                (root / 'registry.json').write_text(json.dumps(document))
                return subprocess.run(['bash', str(ROOT / 'scripts/push-release-image.sh'), 'lambda'],
                                      cwd=root, env={**env, **extra}, capture_output=True)
            result = invoke(registry)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['configDigest'], registry['config']['digest'])
            expected = 'sha256:' + hashlib.sha256((root / 'registry.json').read_bytes()).hexdigest()
            self.assertEqual((root / '_output/images/example_1.2.3_lambda_digests.txt').read_text(),
                             expected + '  168442440833.dkr.ecr.us-west-2.amazonaws.com/example:1.2.3-arm64\n')
            self.assertNotEqual(invoke({**registry, 'mediaType': 'application/vnd.oci.image.manifest.v1+json'}).returncode, 0)
            self.assertNotEqual(invoke({**registry, 'config': {**registry['config'], 'digest': 'sha256:' + '0' * 64}}).returncode, 0)
            before = (root / 'calls').read_text()
            self.assertNotEqual(invoke(registry, EXISTING='true').returncode, 0)
            self.assertEqual((root / 'calls').read_text(), before, 'existing version must fail before any push')
            denied = invoke(registry, ACCESS_DENIED='true')
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn(b'AccessDeniedException', denied.stderr)
            self.assertEqual((root / 'calls').read_text(), before, 'denied lookup must fail before any copy')
            for document in ({}, {'lambda.docker.tar': 'wrong'}, {'lambda.docker.tar': None}):
                descriptor_file.write_text(json.dumps(document))
                self.assertNotEqual(invoke(registry).returncode, 0)
                self.assertEqual((root / 'calls').read_text(), before, 'invalid trusted descriptor must fail before publication')
            descriptor_file.unlink()
            self.assertNotEqual(invoke(registry).returncode, 0)
            self.assertEqual((root / 'calls').read_text(), before)

    def test_public_push_reuses_verified_index_and_compares_pushed_and_registry_digests(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            verified = root / 'verified/docker'
            verified.mkdir(parents=True)
            # Skopeo is stubbed: the verifier's trusted descriptor is checked
            # against the local inspect result before any publication.
            (verified / 'public.oci.tar').write_bytes(b'already verified fixture')
            manifest = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json"}'
            expected = 'sha256:' + hashlib.sha256(manifest).hexdigest()
            descriptor_file = root / 'verified/image-descriptors.json'
            descriptor_file.write_text(json.dumps({'public.oci.tar': expected}))
            (root / 'manifest').write_bytes(manifest)
            (root / 'local-manifest').write_bytes(manifest)
            (root / 'scripts').mkdir()
            (root / 'scripts/run-once.sh').symlink_to(ROOT / 'scripts/run-once.sh')
            (root / 'scripts/cosign-errors.sh').symlink_to(ROOT / 'scripts/cosign-errors.sh')
            bin_ = root / 'bin'
            bin_.mkdir()
            (bin_ / 'skopeo').write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as log: log.write(json.dumps(args) + "\\n")
if args[0] == "copy":
    assert "--all" in args and "--preserve-digests" in args
    assert "oci-archive:" + os.environ["VERIFIED_ROOT"] + "/docker/public.oci.tar" in args
    pathlib.Path(args[args.index("--digestfile") + 1]).write_text(os.environ["PUSHED"])
else:
    assert args[0] == "inspect" and "--raw" in args
    source = "LOCAL_MANIFEST" if args[-1].startswith("oci-archive:") else "MANIFEST"
    sys.stdout.buffer.write(pathlib.Path(os.environ[source]).read_bytes())
''')
            for name in ('cosign', 'go'):
                (bin_ / name).write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$PUBLISH_CALLS"\n')
            for path in bin_.iterdir():
                path.chmod(0o755)
            env = {**os.environ, 'PATH': str(bin_) + os.pathsep + os.environ['PATH'],
                   'VERIFIED_ROOT': str(root / 'verified'), 'REPO_NAME': 'example', 'RELEASE_TAG': 'v1.2.3',
                   'CANDIDATE_TAG': 'release-candidate-123-1', 'PUSHED': expected,
                   'MANIFEST': str(root / 'manifest'), 'LOCAL_MANIFEST': str(root / 'local-manifest'),
                   'CALLS': str(root / 'calls'),
                   'PUBLISH_CALLS': str(root / 'publish-calls')}
            def invoke(**extra):
                return subprocess.run(['bash', str(ROOT / 'scripts/push-release-image.sh'), 'public'],
                                      cwd=root, env={**env, **extra}, capture_output=True)
            result = invoke()
            self.assertEqual(result.returncode, 0, result.stderr)
            published = (root / 'publish-calls').read_text()
            self.assertIn('sign --yes', published)
            self.assertIn('publish-public-ecr-release-tags', published)
            self.assertIn('attest --yes', published)
            self.assertEqual((root / '_output/images/example_1.2.3_digests.txt').read_text(),
                             expected + '  public.ecr.aws/conductorone/example:release-candidate-123-1\n')
            before = (root / 'publish-calls').read_text()
            prior_calls = (root / 'calls').read_text().splitlines()
            (root / 'local-manifest').write_bytes(manifest + b' ')
            self.assertNotEqual(invoke().returncode, 0)
            new_calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()[len(prior_calls):]]
            self.assertEqual(len(new_calls), 1)
            self.assertEqual(new_calls[0][0], 'inspect')
            self.assertTrue(new_calls[0][-1].startswith('oci-archive:'))
            self.assertEqual((root / 'publish-calls').read_text(), before, 'local digest mismatch must not copy or sign')
            (root / 'local-manifest').write_bytes(manifest)
            self.assertNotEqual(invoke(PUSHED='sha256:' + '0' * 64).returncode, 0)
            self.assertEqual((root / 'publish-calls').read_text(), before)
            (root / 'manifest').write_bytes(manifest + b' ')
            self.assertNotEqual(invoke().returncode, 0)
            self.assertEqual((root / 'publish-calls').read_text(), before)
            calls = (root / 'calls').read_text()
            for document in ({}, {'public.oci.tar': 'wrong'}):
                descriptor_file.write_text(json.dumps(document))
                self.assertNotEqual(invoke().returncode, 0)
                self.assertEqual((root / 'calls').read_text(), calls)

    def test_confined_regular_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'caller'
            source.mkdir()
            docs = source / 'docs'
            docs.mkdir()
            (docs / 'connector.mdx').write_text('verified data')
            (source / 'config_schema.json').write_text('{}')
            def invoke(target):
                return subprocess.run(['python3', str(ROOT / 'scripts/stage-release-metadata.py'), str(source), str(target)], capture_output=True)
            target = root / 'staged'
            self.assertEqual(invoke(target).returncode, 0)
            self.assertEqual((target / 'docs/connector.mdx').read_text(), 'verified data')
            (docs / 'connector.mdx').unlink()
            (docs / 'connector.mdx').symlink_to('/etc/passwd')
            self.assertNotEqual(invoke(root / 'bad-link').returncode, 0)
            (docs / 'connector.mdx').unlink()
            docs.rmdir()
            docs.symlink_to(root, target_is_directory=True)
            self.assertNotEqual(invoke(root / 'bad-parent').returncode, 0)

    def test_create_add_equal_skip_and_different_refusal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist = root / 'binaries'
            dist.mkdir()
            names = ['example-v1.2.3-darwin-amd64.zip', 'example-v1.2.3-darwin-arm64.zip',
                     'example-v1.2.3-linux-amd64.tar.gz', 'example-v1.2.3-linux-arm64.tar.gz']
            for name in names:
                (dist / name).write_bytes(name.encode())
            (dist / 'release-notes.md').write_text('notes with $(not-executed)\n')
            uploaded = root / 'uploaded'
            uploaded.mkdir()
            bin_ = root / 'bin'
            bin_.mkdir()
            gh = bin_ / 'gh'
            gh.write_text('''#!/usr/bin/env python3
import json, os, pathlib, shutil, sys
root = pathlib.Path(os.environ['FIXTURE_ROOT'])
args = sys.argv[1:]
with (root / 'calls').open('a') as log: log.write(json.dumps(args) + '\\n')
assets = sorted((root / 'uploaded').iterdir())
if args[:1] == ['api']:
    if 'Accept: application/octet-stream' in args:
        id_ = int(args[-1].split('/')[-1])
        sys.stdout.buffer.write(assets[id_].read_bytes())
    elif (root / 'created').exists():
        print(json.dumps({'assets': [{'name': path.name, 'id': index} for index, path in enumerate(assets)]}))
    else:
        print('gh: Not Found (HTTP 404)', file=sys.stderr)
        sys.exit(1)
elif args[:2] == ['release', 'create']:
    assert args[args.index('--title') + 1] == 'v1.2.3'
    assert pathlib.Path(args[args.index('--notes-file') + 1]).read_text() == 'notes with $(not-executed)\\n'
    assert '--prerelease' in args
    (root / 'created').touch()
elif args[:2] == ['release', 'upload']:
    source = pathlib.Path(args[3])
    target = root / 'uploaded' / source.name
    assert not target.exists()
    shutil.copyfile(source, target)
else:
    raise AssertionError(args)
''')
            gh.chmod(0o755)
            env = {**os.environ, 'PATH': str(bin_) + os.pathsep + os.environ['PATH'], 'FIXTURE_ROOT': str(root),
                   'GITHUB_REPOSITORY': 'ConductorOne/example', 'RELEASE_TAG': 'v1.2.3',
                   'VERIFIED_BINARIES': str(dist), 'GITHUB_RELEASE_PRERELEASE': 'true', 'MACOS_ENABLED': 'true'}
            def invoke():
                return subprocess.run(['python3', str(ROOT / 'scripts/publish-github-release.py')], env=env, capture_output=True)
            result = invoke()
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = set(names) | {'example_1.2.3_checksums.txt'}
            self.assertEqual({path.name for path in uploaded.iterdir()}, expected)
            checksums = (uploaded / 'example_1.2.3_checksums.txt').read_text().splitlines()
            self.assertEqual(set(checksums), {f'{hashlib.sha256((dist / name).read_bytes()).hexdigest()}  {name}' for name in names})
            before = (root / 'calls').read_text().splitlines()
            self.assertEqual(invoke().returncode, 0)
            after = [json.loads(line) for line in (root / 'calls').read_text().splitlines()[len(before):]]
            self.assertFalse(any(call[:1] == ['release'] for call in after), 'equal assets are not uploaded again')
            (uploaded / names[0]).write_text('different bytes')
            self.assertNotEqual(invoke().returncode, 0)
            self.assertEqual((uploaded / names[0]).read_text(), 'different bytes')
            # A Linux-only publication has two archives and matching checksums;
            # the trusted option rejects even otherwise valid Darwin files.
            env['MACOS_ENABLED'] = 'false'
            self.assertNotEqual(invoke().returncode, 0)
            for path in uploaded.iterdir():
                path.unlink()
            for name in names[:2]:
                (dist / name).unlink()
            self.assertEqual(invoke().returncode, 0)
            self.assertEqual({path.name for path in uploaded.iterdir()},
                             set(names[2:]) | {'example_1.2.3_checksums.txt'})
            self.assertEqual(len((uploaded / 'example_1.2.3_checksums.txt').read_text().splitlines()), 2)


if __name__ == '__main__':
    unittest.main()
