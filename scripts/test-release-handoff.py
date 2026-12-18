#!/usr/bin/env python3
import argparse
import copy
import hashlib
import io
import json
import itertools
import os
from pathlib import Path
import runpy
import stat
import subprocess
import tarfile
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
        args = argparse.Namespace(producer=producer, repo='example', tag='v1.2.3',
                                  docker=False, lambda_=False, macos=True)
        for key, value in options.items():
            setattr(args, key, value)
        names = inventory(producer, args.repo, args.tag, args.docker, args.lambda_, args.macos)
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
        for producer, options in [('binaries', {}), ('binaries', {'macos': False}), ('windows', {})]:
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

    def test_linux_only_refuses_darwin_claims(self):
        args, files, listing = self.fixture()
        args.macos = False
        with self.assertRaises(ValueError):
            self.invoke(args, files, listing)
        self.assertFalse(Path(args.target).exists())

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
        args.macos = False
        with self.assertRaises(ValueError):
            self.invoke(args, files, listing)
        with tempfile.TemporaryDirectory() as temporary:
            self.root = Path(temporary)
            args, files, listing = self.fixture('windows')
            args.producer = 'binaries'
            with self.assertRaises(ValueError):
                self.invoke(args, files, listing)

    def public_image_fixture(self, mutate=None, tamper=False):
        import tarfile
        blobs = {}
        manifest_type = "application/vnd.oci.image.manifest.v1+json"

        def blob(value, media):
            raw = json.dumps(value).encode()
            hash_ = hashlib.sha256(raw).hexdigest()
            blobs["blobs/sha256/" + hash_] = raw
            return {"digest": "sha256:" + hash_, "size": len(raw), "mediaType": media}

        images = []
        for architecture in ("amd64", "arm64"):
            config = blob({"architecture": architecture, "os": "linux"}, "application/vnd.oci.image.config.v1+json")
            layer = blob({"files": architecture}, "application/vnd.oci.image.layer.v1.tar")
            desc = blob({"schemaVersion": 2, "config": config, "layers": [layer]}, manifest_type)
            desc["platform"] = {"os": "linux", "architecture": architecture}
            images.append(desc)
        claims = []
        for platform in range(2):
            layers = []
            for predicate_type, predicate in (
                ("https://spdx.dev/Document", {"spdxVersion": "SPDX-2.3", "packages": []}),
                ("https://slsa.dev/provenance/v1", {"buildDefinition": {}, "runDetails": {}}),
            ):
                layers.append({
                    "mediaType": "application/vnd.in-toto+json",
                    "annotations": {"in-toto.io/predicate-type": predicate_type},
                    "statement": {"_type": "https://in-toto.io/Statement/v1", "predicateType": predicate_type,
                                  "subject": [], "predicate": predicate},
                })
            claims.append({"reference": platform, "subject": platform, "layers": layers})
        if mutate:
            mutate(claims)
        manifests = list(images)
        for claim in claims:
            layers = []
            for layer in claim["layers"]:
                desc = blob(layer["statement"], layer["mediaType"])
                desc["annotations"] = layer["annotations"]
                layers.append(desc)
            subject = {key: images[claim["subject"]][key] for key in ("digest", "size", "mediaType")}
            config = blob({}, "application/vnd.oci.empty.v1+json")
            desc = blob({"schemaVersion": 2, "artifactType": "application/vnd.docker.attestation.manifest.v1+json",
                         "config": config, "layers": layers, "subject": subject}, manifest_type)
            desc["platform"] = {"os": "unknown", "architecture": "unknown"}
            desc["annotations"] = {"vnd.docker.reference.type": "attestation-manifest"}
            reference = claim["reference"]
            if reference is not None:
                desc["annotations"]["vnd.docker.reference.digest"] = images[reference]["digest"] if isinstance(reference, int) else reference
            manifests.append(desc)
        selected = blob({"schemaVersion": 2, "manifests": manifests}, "application/vnd.oci.image.index.v1+json")
        blobs["index.json"] = json.dumps({"schemaVersion": 2, "manifests": [selected]}).encode()
        blobs["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
        if tamper:
            blobs[next(iter(blobs))] += b" "
        path = self.root / "public.oci.tar"
        with tarfile.open(path, "w") as archive:
            for name, raw in blobs.items():
                info = tarfile.TarInfo(name)
                info.size = len(raw)
                archive.addfile(info, io.BytesIO(raw))
        return path, selected["digest"]

    def test_image_transport_rejects_compression_aliases_and_excessive_members(self):
        import bz2
        import gzip
        import lzma
        for compress in (gzip.compress, bz2.compress, lzma.compress):
            with self.subTest(compression=compress.__module__):
                path, _ = self.public_image_fixture()
                path.write_bytes(compress(path.read_bytes()))
                with self.assertRaises(tarfile.ReadError):
                    MODULE["image_descriptor"](path, True)
        for name in ("dir//file", "dir/./file", "dir/../file", "././file", "file/", "/file", "../file"):
            with self.subTest(alias=name):
                path, _ = self.public_image_fixture()
                with tarfile.open(path, "a") as archive:
                    archive.addfile(tarfile.TarInfo(name), io.BytesIO(b""))
                with self.assertRaisesRegex(ValueError, "unsafe/duplicate"):
                    MODULE["image_descriptor"](path, True)
        path = self.root / "too-many.oci.tar"
        with tarfile.open(path, "w") as archive:
            for number in range(MODULE["MAX_IMAGE_MEMBERS"] + 1):
                archive.addfile(tarfile.TarInfo(f"member-{number}"), io.BytesIO(b""))
        with self.assertRaisesRegex(ValueError, "too many image entries"):
            MODULE["image_descriptor"](path, True)

    def test_image_transport_allows_one_leading_dot_prefix(self):
        path, expected = self.public_image_fixture()
        with tarfile.open(path, "r:") as archive:
            files = {item.name: archive.extractfile(item).read() for item in archive}
        with tarfile.open(path, "w") as archive:
            for name, raw in files.items():
                member = tarfile.TarInfo("./" + name)
                member.size = len(raw)
                archive.addfile(member, io.BytesIO(raw))
        self.assertEqual(MODULE["image_descriptor"](path, True), expected)

    def test_image_descriptors_platforms_and_digest_binding(self):
        path, expected = self.public_image_fixture()
        self.assertEqual(MODULE["image_descriptor"](path, True), expected)
        # Mutation after export must fail even though outer handoff could be rehashed.
        path, _ = self.public_image_fixture(tamper=True)
        with self.assertRaisesRegex(ValueError, "OCI blob mismatch"):
            MODULE["image_descriptor"](path, True)

    def test_each_platform_requires_its_own_complete_attestation(self):
        for platform in range(2):
            mutations = {
                "missing attestation": lambda c: c.pop(platform),
                "both attestations reference one platform": lambda c: c[platform].update(reference=1 - platform),
                "missing reference": lambda c: c[platform].update(reference=None),
                "unknown reference": lambda c: c[platform].update(reference="sha256:" + "f" * 64),
                "wrong OCI subject": lambda c: c[platform].update(subject=1 - platform),
                "missing SBOM": lambda c: c[platform]["layers"].pop(0),
                "missing provenance": lambda c: c[platform]["layers"].pop(1),
                "duplicate SBOM": lambda c: c[platform]["layers"].append(copy.deepcopy(c[platform]["layers"][0])),
                "ordinary image layer": lambda c: c[platform]["layers"][0].update(mediaType="application/vnd.oci.image.layer.v1.tar"),
                "wrong predicate annotation": lambda c: c[platform]["layers"][0]["annotations"].update({"in-toto.io/predicate-type": "wrong"}),
                "wrong statement type": lambda c: c[platform]["layers"][0]["statement"].update(_type="wrong"),
                "wrong predicate type": lambda c: c[platform]["layers"][0]["statement"].update(predicateType="wrong"),
                "non-object statement": lambda c: c[platform]["layers"][0].update(statement=[]),
                "non-object predicate": lambda c: c[platform]["layers"][0]["statement"].update(predicate=[]),
                "non-object statement subject": lambda c: c[platform]["layers"][0]["statement"].update(subject=[None]),
                "non-string SPDX version": lambda c: c[platform]["layers"][0]["statement"]["predicate"].update(spdxVersion=3),
                "false SBOM format": lambda c: c[platform]["layers"][0]["statement"].update(predicate={"sbom": "not SPDX"}),
                "false provenance format": lambda c: c[platform]["layers"][1]["statement"].update(predicate={"build": "not SLSA"}),
                "wrong statement subject": lambda c: c[platform]["layers"][0]["statement"].update(subject=[{"name": "wrong", "digest": {"sha256": "f" * 64}}]),
            }
            for name, mutate in mutations.items():
                with self.subTest(platform=platform, mutation=name):
                    path, _ = self.public_image_fixture(mutate)
                    with self.assertRaises(ValueError):
                        MODULE["image_descriptor"](path, True)
        def duplicate_claim(claims):
            extra = copy.deepcopy(claims[0])
            extra["layers"][0]["statement"]["predicate"]["name"] = "different bytes, same target"
            claims.append(extra)
        path, _ = self.public_image_fixture(duplicate_claim)
        with self.assertRaisesRegex(ValueError, "uniquely reference"):
            MODULE["image_descriptor"](path, True)

    def test_invalid_image_attestation_refused_with_valid_outer_handoff(self):
        path, _ = self.public_image_fixture(lambda claims: claims[1]["layers"].pop(0))
        args, files, _ = self.fixture("docker", docker=True)
        files["public.oci.tar"] = path.read_bytes()
        listing = [{"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                   for name, data in sorted(files.items())]
        with self.assertRaisesRegex(ValueError, "SPDX SBOM"):
            self.invoke(args, files, listing)

    def lambda_image_fixture(self):
        path = self.root / 'lambda.docker.tar'
        config = b'{"os":"linux","architecture":"arm64","config":{"Entrypoint":["/example","lambda"]}}'
        files = {'config.json': config, 'layer.tar': b'layer',
                 'manifest.json': json.dumps([{'Config': 'config.json', 'Layers': ['layer.tar']}]).encode()}
        with tarfile.open(path, 'w') as archive:
            for name, raw in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(raw)
                archive.addfile(member, io.BytesIO(raw))
        return path, 'sha256:' + hashlib.sha256(config).hexdigest()

    def all_fixture(self, msi=False, docker=False, lambda_=False, macos=True):
        raw_root = self.root / '_raw'
        raw_root.mkdir()
        env = {**os.environ, 'REPO_NAME': 'example', 'RELEASE_TAG': 'v1.2.3',
               'VERIFIED_ROOT': str(self.root / 'verified'),
               **{key: str(value).lower() for key, value in (
                   ('MSI_ENABLED', msi), ('PUBLIC_IMAGE', docker), ('LAMBDA_IMAGE', lambda_),
                   ('MACOS_ENABLED', macos))}}
        descriptors = {}
        producers = ['binaries'] + (['windows'] if msi else []) + (['docker'] if docker or lambda_ else [])
        for producer in producers:
            args, files, _ = self.fixture(producer, docker=docker, lambda_=lambda_, macos=macos)
            for name, enabled, fixture in (('public.oci.tar', docker, self.public_image_fixture),
                                            ('lambda.docker.tar', lambda_, self.lambda_image_fixture)):
                if producer == 'docker' and enabled:
                    path, descriptor = fixture()
                    files[name] = path.read_bytes()
                    descriptors[name] = descriptor
            listing = [{'name': name, 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}
                       for name, data in sorted(files.items())]
            raw = json.dumps(listing).encode()
            directory = raw_root / producer
            directory.mkdir()
            with zipfile.ZipFile(directory / 'artifact.zip', 'w') as archive:
                for name, data in {**files, 'handoff.json': raw}.items():
                    archive.writestr(name, data)
            env[producer.upper() + '_SHA256'] = hashlib.sha256(raw).hexdigest()
        return env, descriptors

    def run_all(self, env):
        return subprocess.run(['bash', str(Path(__file__).with_name('verify-handoff.sh').resolve())],
                              cwd=self.root, env=env, capture_output=True, text=True)

    def test_verify_all_enabled_inventory_and_trusted_descriptors(self):
        for options in itertools.product((False, True), repeat=4):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary)
                env, descriptors = self.all_fixture(*options)
                result = self.run_all(env)
                self.assertEqual(result.returncode, 0, result.stderr)
                target = Path(env['VERIFIED_ROOT'])
                self.assertEqual(json.loads((target / 'image-descriptors.json').read_text()), descriptors)
                expected = {'binaries', 'image-descriptors.json'} | ({'windows'} if options[0] else set()) | (
                    {'docker'} if options[1] or options[2] else set())
                self.assertEqual({p.name for p in target.iterdir()}, expected)
                for producer in expected - {'image-descriptors.json'}:
                    names = inventory(producer, 'example', 'v1.2.3', options[1], options[2], options[3])
                    self.assertEqual({p.name for p in (target / producer).iterdir()}, names)

    def test_verify_all_never_emits_trusted_result_on_partial_or_invalid_handoffs(self):
        mutations = {
            'bad later hash': lambda env: env.update(WINDOWS_SHA256='0' * 64),
            'disabled extra producer': lambda env: (self.root / '_raw/extra').mkdir(),
            'missing enabled producer': lambda env: env.update(PUBLIC_IMAGE='true'),
            'malformed option': lambda env: env.update(MSI_ENABLED='yes'),
            'missing hash': lambda env: env.pop('WINDOWS_SHA256'),
        }
        for name, mutation in mutations.items():
            with self.subTest(mutation=name), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary)
                env, _ = self.all_fixture(msi=True)
                mutation(env)
                result = self.run_all(env)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((Path(env['VERIFIED_ROOT']) / 'image-descriptors.json').exists())

    def test_formula_is_rejected_even_with_matching_claim(self):
        for macos in (False, True):
            with self.subTest(macos=macos), tempfile.TemporaryDirectory() as temporary:
                self.root = Path(temporary)
                args, files, listing = self.fixture(macos=macos)
                formula = b'untrusted Ruby'
                files['example.rb'] = formula
                listing.append({'name': 'example.rb', 'sha256': hashlib.sha256(formula).hexdigest(),
                                'size': len(formula)})
                with self.assertRaisesRegex(ValueError, 'artifact files differ from trusted expected set'):
                    self.invoke(args, files, listing)
                self.assertFalse(Path(args.target).exists())

    def test_real_create_then_raw_download(self):
        args, files, listing = self.fixture()
        source = self.root / 'dist'
        source.mkdir()
        for name, data in files.items():
            source_name = 'CHANGELOG.md' if name == 'release-notes.md' else name
            path = source / source_name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        args.source, args.target = str(source), str(self.root / 'handoff')
        MODULE['create'](args)
        self.assertEqual(json.loads((Path(args.target) / 'handoff.json').read_text()), listing)


if __name__ == '__main__':
    unittest.main()
