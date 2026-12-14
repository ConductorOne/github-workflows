#!/usr/bin/env python3
import argparse
import copy
import hashlib
import io
import json
from pathlib import Path
import runpy
import stat
import tempfile
import unittest
import zipfile

MODULE = runpy.run_path(str(Path(__file__).with_name('release-handoff.py')))
inventory = MODULE['inventory']
verify = MODULE['verify']


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def fixture(self, producer='binaries', **options):
        args = argparse.Namespace(producer=producer, repo='example', tag='v1.2.3', brew=False,
                                  docker=False, lambda_=False, **{})
        for key, value in options.items():
            setattr(args, key, value)
        names = inventory(producer, args.repo, args.tag, args.brew, args.docker, args.lambda_)
        payload = {name: b'fixture' for name in names}
        for name in names:
            if name.endswith('.sbom.json'):
                payload[name] = json.dumps({'spdxVersion': 'SPDX-2.3', 'name': name.removesuffix('.sbom.json'), 'packages': []}).encode()
        listing = [{'name': name, 'sha256': hashlib.sha256(payload[name]).hexdigest(), 'size': len(payload[name])} for name in sorted(names)]
        return args, payload, listing

    def invoke(self, args, payload, listing, *, bad_digest=False, special=None):
        args.source = str(self.root / 'raw')
        args.target = str(self.root / 'verified')
        Path(args.source).mkdir()
        raw = json.dumps(listing).encode()
        args.sha256 = ('0' * 64) if bad_digest else hashlib.sha256(raw).hexdigest()
        with zipfile.ZipFile(Path(args.source) / 'artifact.zip', 'w') as archive:
            for name, data in {**payload, 'handoff.json': raw}.items():
                archive.writestr(name, data)
            if special:
                archive.writestr(*special)
        verify(args)
        return Path(args.target)

    def test_enabled_file_sets(self):
        for producer, options in [('binaries', {}), ('binaries', {'brew': True}), ('windows', {})]:
            with self.subTest(producer=producer, options=options), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary)
                args, files, listing = self.fixture(producer, **options)
                result = self.invoke(args, files, listing)
                self.assertEqual(set(path.name for path in result.iterdir()), set(files))

    def test_exact_option_matrix(self):
        for docker in (False, True):
            for lambda_ in (False, True):
                if not (docker or lambda_):
                    with self.assertRaises(ValueError):
                        inventory('docker', 'example', 'v1.2.3')
                else:
                    self.assertEqual(inventory('docker', 'example', 'v1.2.3', docker=docker, lambda_=lambda_),
                        set((['public.oci.tar'] if docker else []) + (['lambda.docker.tar'] if lambda_ else [])))

    def test_tamper_false_claims_and_omissions(self):
        def omit_both(files, listing):
            name = next(name for name in files if name.endswith('.sbom.json'))
            files.pop(name)
            listing[:] = [item for item in listing if item['name'] != name]
        mutations = {
            'bytes': lambda f, l: f.update({'release-notes.md': b'tampered'}),
            'size': lambda f, l: l[0].update(size=999),
            'digest': lambda f, l: l[0].update(sha256='0' * 64),
            'false inputs': lambda f, l: l[0].update(inputs={'msi': False}),
            'false commit': lambda f, l: l[0].update(source_commit='a' * 40),
            'false producer': lambda f, l: l[0].update(producer='windows'),
            'duplicate': lambda f, l: l.append(copy.deepcopy(l[0])),
            'missing list': lambda f, l: l.pop(),
            'missing both mandatory sbom': omit_both,
            'extra payload': lambda f, l: f.update({'extra.sh': b'echo executed'}),
            'sbom archive binding': lambda f, l: f.update({next(n for n in f if n.endswith('.sbom.json')): b'{"spdxVersion":"SPDX-2.3","name":"wrong"}'}),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary)
                args, files, listing = self.fixture()
                mutate(files, listing)
                with self.assertRaises(ValueError):
                    self.invoke(args, files, listing)
                self.assertFalse(Path(args.target).exists(), 'must refuse before materializing files')

    def test_native_windows_sbom_name_binding(self):
        archive = 'example_v1.2.3_windows_amd64.msi'
        document = {'spdxVersion': 'SPDX-2.3', 'name': 'msi\\example_v1.2.3_windows_amd64\\' + archive}
        MODULE['verify_sbom'](json.dumps(document), archive)
        for name in ('msi\\wrong.msi', 'example_v1.2.3_windows_amd64.msi.extra'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                MODULE['verify_sbom'](json.dumps({**document, 'name': name}), archive)

    def test_bad_list_digest(self):
        with self.assertRaises(ValueError):
            self.invoke(*self.fixture(), bad_digest=True)

    def test_paths_links_and_nonregular_entries(self):
        entries = []
        for name in ('/absolute', '../escape', 'dir/file', 'C:\\escape', 'duplicate', 'directory/'):
            info = zipfile.ZipInfo(name)
            entries.append((info, b'bad'))
        for mode in (stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFSOCK):
            info = zipfile.ZipInfo('special')
            info.create_system = 3
            info.external_attr = (mode | 0o777) << 16
            entries.append((info, b'target'))
        for special in entries:
            with self.subTest(name=special[0].filename), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary)
                with self.assertRaises(ValueError):
                    self.invoke(*self.fixture(), special=special)
        with tempfile.TemporaryDirectory() as temporary:
            self.root = Path(temporary)
            with self.assertRaises(ValueError):
                self.invoke(*self.fixture(), special=(zipfile.ZipInfo('release-notes.md'), b'duplicate'))

    def test_disabled_and_mismatched_producers(self):
        args, files, listing = self.fixture()
        args.brew = True
        with self.assertRaises(ValueError):
            self.invoke(args, files, listing)
        with tempfile.TemporaryDirectory() as temporary:
            self.root = Path(temporary)
            args, files, listing = self.fixture('windows')
            args.producer = 'binaries'
            with self.assertRaises(ValueError):
                self.invoke(args, files, listing)

    def test_image_descriptors_platforms_and_digest_binding(self):
        import tarfile
        def blob(value):
            raw = json.dumps(value).encode()
            hash_ = hashlib.sha256(raw).hexdigest()
            blobs["blobs/sha256/" + hash_] = raw
            return {"digest": "sha256:" + hash_, "size": len(raw)}
        def image(platform):
            config = blob({"architecture": platform, "os": "linux"})
            config["mediaType"] = "application/vnd.oci.image.config.v1+json"
            layer = blob({"sbom": "untrusted build claim"})
            layer["mediaType"] = "application/vnd.oci.image.layer.v1.tar"
            result = blob({"schemaVersion": 2, "config": config, "layers": [layer]})
            result["mediaType"] = "application/vnd.oci.image.manifest.v1+json"
            result["platform"] = {"os": "linux", "architecture": platform}
            return result
        blobs = {}
        manifests = [image("amd64"), image("arm64")]
        for architecture in ("amd64", "arm64"):
            claim = image("claim-" + architecture)
            claim["platform"] = {"os": "unknown", "architecture": "unknown"}
            claim["annotations"] = {"vnd.docker.reference.type": "attestation-manifest"}
            manifests.append(claim)
        selected = blob({"schemaVersion": 2, "manifests": manifests})
        selected["mediaType"] = "application/vnd.oci.image.index.v1+json"
        blobs["index.json"] = json.dumps({"schemaVersion": 2, "manifests": [selected]}).encode()
        blobs["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
        def write_image():
            path = self.root / "public.oci.tar"
            with tarfile.open(path, "w") as archive:
                for name, raw in blobs.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(raw)
                    archive.addfile(info, io.BytesIO(raw))
            return path
        self.assertEqual(MODULE["image_descriptor"](write_image(), True), selected["digest"])
        # Mutation after export must fail even though outer handoff could be rehashed.
        name = next(name for name in blobs if name.startswith("blobs/"))
        blobs[name] += b" "
        with self.assertRaises(ValueError):
            MODULE["image_descriptor"](write_image(), True)

    def test_real_create_then_raw_download(self):
        args, files, listing = self.fixture(brew=True)
        source = self.root / 'dist'
        source.mkdir()
        for name, data in files.items():
            source_name = 'CHANGELOG.md' if name == 'release-notes.md' else name
            path = source / ('homebrew/Formula/' + name if name.endswith('.rb') else source_name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        args.source, args.target = str(source), str(self.root / 'handoff')
        MODULE['create'](args)
        self.assertEqual(json.loads((Path(args.target) / 'handoff.json').read_text()), listing)


if __name__ == '__main__':
    unittest.main()
