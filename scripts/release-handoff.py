#!/usr/bin/env python3
"""Build claims are files only. Verify the complete artifact before materializing it."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import tarfile
import zipfile

MAX_FILE = 4 * 1024**3
MAX_TOTAL = 8 * 1024**3
MAX_IMAGE_MEMBERS = 4096


def digest(stream):
    result = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        result.update(chunk)
    return result.hexdigest()


def inventory(producer, repo, tag, brew=False, docker=False, lambda_=False, macos=True):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", repo) or not re.fullmatch(r"v[0-9][A-Za-z0-9.+-]*", tag):
        raise ValueError("unsafe release identity")
    prefix = f"{repo}-{tag}"
    if producer == "binaries":
        platforms = [("linux-amd64", "tar.gz"), ("linux-arm64", "tar.gz")]
        if macos:
            platforms += [("darwin-amd64", "zip"), ("darwin-arm64", "zip")]
        archives = [f"{prefix}-{platform}.{extension}" for platform, extension in platforms]
        return set(archives + [name + ".sbom.json" for name in archives] +
                   ["release-notes.md"] + ([repo + ".rb"] if brew else []))
    if producer == "windows":
        archives = [f"{prefix}-windows-amd64.zip", f"{repo}_{tag}_windows_amd64.msi"]
        return set(archives + [name + ".sbom.json" for name in archives])
    if producer == "docker" and (docker or lambda_):
        return set((["public.oci.tar"] if docker else []) + (["lambda.docker.tar"] if lambda_ else []))
    raise ValueError("disabled or unknown producer")


def safe_name(name):
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", name) or name in (".", ".."):
        raise ValueError("unsafe handoff name")
    return name


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def load_json(data):
    return json.loads(data, object_pairs_hook=unique_object)


def verify_sbom(data, archive):
    document = load_json(data)
    if not isinstance(document, dict) or not document.get("spdxVersion", "").startswith("SPDX-2."):
        raise ValueError("SBOM must be an SPDX 2 document")
    names = [document.get("name", "")] + [item.get("name", "") for item in document.get("packages", [])]
    # Syft's native Windows installer source name includes backslash-separated
    # directories. These are document strings only, never filesystem paths.
    names = [name.replace("\\", "/") for name in names if isinstance(name, str)]
    if not any(name in (archive, "./" + archive) or name.endswith("/" + archive) for name in names):
        raise ValueError("SBOM does not name its archive")


def image_descriptor(path, public):
    # Do not extract caller-controlled image tar files. Skopeo consumes verified data.
    with tarfile.open(path, "r:") as archive:
        members = {}
        total = 0
        for number, item in enumerate(archive, 1):
            if number > MAX_IMAGE_MEMBERS:
                raise ValueError("too many image entries")
            name = item.name.removeprefix("./")
            if (not name or name.startswith("/") or ".." in name.split("/") or "\\" in name or
                    posixpath.normpath(name) != name or name in members):
                raise ValueError("unsafe/duplicate image entry")
            if not (item.isfile() or item.isdir()) or item.size > MAX_FILE:
                raise ValueError("non-regular or oversized image entry")
            total += item.size
            if total > MAX_TOTAL:
                raise ValueError("oversized image")
            members[name] = item

        def read(name, bound=16 * 1024**2):
            item = members[name]
            if not item.isfile() or item.size > bound:
                raise ValueError("invalid image metadata")
            return archive.extractfile(item).read()

        if public:
            if load_json(read("oci-layout")) != {"imageLayoutVersion": "1.0.0"}:
                raise ValueError("invalid OCI layout")
            root = load_json(read("index.json"))
            if len(root["manifests"]) != 1:
                raise ValueError("expected one public index descriptor")
            selected = root["manifests"][0]

            def descriptor(desc):
                value = desc["digest"]
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
                    raise ValueError("invalid OCI digest")
                name = "blobs/sha256/" + value[7:]
                member = members[name]
                if not member.isfile() or member.size != desc["size"] or digest(archive.extractfile(member)) != value[7:]:
                    raise ValueError("OCI blob mismatch")
                return name

            if selected["mediaType"] != "application/vnd.oci.image.index.v1+json":
                raise ValueError("public image requires an OCI index")
            index = load_json(read(descriptor(selected)))
            if index.get("schemaVersion") != 2:
                raise ValueError("invalid OCI index schema")
            platforms = {}
            attestations = []
            seen = set()
            manifest_type = "application/vnd.oci.image.manifest.v1+json"
            for desc in index["manifests"]:
                if desc["mediaType"] != manifest_type or desc["digest"] in seen:
                    raise ValueError("invalid or duplicate OCI manifest descriptor")
                seen.add(desc["digest"])
                manifest = load_json(read(descriptor(desc)))
                if manifest.get("schemaVersion") != 2:
                    raise ValueError("invalid OCI manifest schema")
                config = load_json(read(descriptor(manifest["config"])))
                for layer in manifest["layers"]:
                    descriptor(layer)
                platform = desc.get("platform", {})
                pair = (platform.get("os"), platform.get("architecture"))
                if pair == ("unknown", "unknown"):
                    if desc.get("annotations", {}).get("vnd.docker.reference.type") != "attestation-manifest":
                        raise ValueError("unknown image platform")
                    attestations.append((desc, manifest))
                else:
                    if pair not in {("linux", "amd64"), ("linux", "arm64")} or pair in platforms:
                        raise ValueError("invalid or duplicate image platform")
                    if (config.get("os"), config.get("architecture")) != pair:
                        raise ValueError("image config does not match its platform")
                    platforms[pair] = desc
            if set(platforms) != {("linux", "amd64"), ("linux", "arm64")}:
                raise ValueError("public image requires both platforms")
            images = {desc["digest"]: desc for desc in platforms.values()}
            attested = set()
            required_predicates = {"https://spdx.dev/Document", "https://slsa.dev/provenance/v1"}
            for desc, manifest in attestations:
                reference = desc.get("annotations", {}).get("vnd.docker.reference.digest")
                if reference not in images or reference in attested:
                    raise ValueError("attestation must uniquely reference a platform image")
                subject = manifest.get("subject", {})
                if not isinstance(subject, dict) or any(
                    subject.get(key) != images[reference][key] for key in ("digest", "size", "mediaType")
                ):
                    raise ValueError("attestation manifest subject does not match its platform image")
                predicates = set()
                for layer in manifest["layers"]:
                    predicate_type = layer.get("annotations", {}).get("in-toto.io/predicate-type")
                    if (layer["mediaType"] != "application/vnd.in-toto+json" or
                            predicate_type not in required_predicates or predicate_type in predicates):
                        raise ValueError("invalid or duplicate image attestation predicate")
                    statement = load_json(read(descriptor(layer)))
                    if (not isinstance(statement, dict) or
                            statement.get("_type") != "https://in-toto.io/Statement/v1" or
                            statement.get("predicateType") != predicate_type):
                        raise ValueError("image attestation statement does not match its predicate")
                    # BuildKit OCI-artifact statements have empty subjects: the
                    # manifest's OCI subject binds every layer to the image.
                    subjects = statement.get("subject")
                    if subjects != [] and not (isinstance(subjects, list) and len(subjects) == 1 and
                                               isinstance(subjects[0], dict) and
                                               subjects[0].get("digest") == {"sha256": reference[7:]}):
                        raise ValueError("image attestation statement subject mismatch")
                    predicate = statement.get("predicate")
                    if not isinstance(predicate, dict):
                        raise ValueError("image attestation predicate must be an object")
                    if predicate_type == "https://spdx.dev/Document":
                        if (not isinstance(predicate.get("spdxVersion"), str) or
                                not predicate["spdxVersion"].startswith("SPDX-2.") or
                                not isinstance(predicate.get("packages"), list)):
                            raise ValueError("image SBOM must be an SPDX 2 document")
                    elif not isinstance(predicate.get("buildDefinition"), dict) or not isinstance(predicate.get("runDetails"), dict):
                        raise ValueError("image build provenance must be SLSA v1")
                    predicates.add(predicate_type)
                if predicates != required_predicates:
                    raise ValueError("each platform requires SPDX SBOM and SLSA build provenance")
                attested.add(reference)
            if attested != set(images):
                raise ValueError("each platform requires exactly one attestation manifest")
            return selected["digest"]
        manifests = load_json(read("manifest.json"))
        if len(manifests) != 1:
            raise ValueError("expected one Lambda image")
        manifest = manifests[0]
        config_raw = read(manifest["Config"])
        config = load_json(config_raw)
        if config["os"] != "linux" or config["architecture"] != "arm64":
            raise ValueError("Lambda must be linux/arm64")
        for layer in manifest["Layers"]:
            if not members[layer].isfile():
                raise ValueError("invalid Lambda layer")
        return "sha256:" + hashlib.sha256(config_raw).hexdigest()


def create(args):
    expected = inventory(args.producer, args.repo, args.tag, args.brew, args.docker, args.lambda_, args.macos)
    source, target = Path(args.source), Path(args.target)
    target.mkdir(exist_ok=False)
    for name in sorted(expected):
        origin = source / name
        if name == "release-notes.md":
            # GoReleaser v2.13.3's changelog pipe writes CHANGELOG.md even when
            # publication is skipped. The handoff uses one platform-neutral name.
            origin = source / "CHANGELOG.md"
        elif name == args.repo + ".rb":
            origin = source / "homebrew" / "Formula" / name
        if not origin.is_file() or origin.is_symlink():
            raise ValueError("missing regular build output: " + name)
        shutil.copyfile(origin, target / name)
    listing = []
    for name in sorted(expected):
        path = target / name
        with path.open("rb") as stream:
            listing.append({"name": name, "sha256": digest(stream), "size": path.stat().st_size})
    raw = json.dumps(listing, sort_keys=True, separators=(",", ":")).encode()
    (target / "handoff.json").write_bytes(raw)
    print("handoff_sha256=" + hashlib.sha256(raw).hexdigest())


def verify(args, expected=None):
    if expected is None:
        expected = inventory(args.producer, args.repo, args.tag, args.brew, args.docker, args.lambda_, args.macos)
    raw_dir, target = Path(args.source), Path(args.target)
    files = list(raw_dir.iterdir())
    if len(files) != 1 or not files[0].is_file() or files[0].is_symlink():
        raise ValueError("expected exactly one raw artifact ZIP")
    with zipfile.ZipFile(files[0]) as archive:
        entries = {}
        total = 0
        for item in archive.infolist():
            name = safe_name(item.filename)
            mode = item.external_attr >> 16
            if name in entries or item.is_dir() or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or item.flag_bits & 1:
                raise ValueError("duplicate or non-regular artifact entry")
            total += item.file_size
            if item.file_size > MAX_FILE or total > MAX_TOTAL:
                raise ValueError("oversized handoff")
            entries[name] = item
        if set(entries) != expected | {"handoff.json"}:
            raise ValueError("artifact files differ from trusted expected set")
        if entries["handoff.json"].file_size > 64 * 1024:
            raise ValueError("oversized handoff list")
        raw = archive.read("handoff.json")
        if hashlib.sha256(raw).hexdigest() != args.sha256:
            raise ValueError("handoff digest mismatch")
        listing = load_json(raw)
        if not isinstance(listing, list) or len(listing) != len(expected):
            raise ValueError("invalid handoff list")
        seen = set()
        for item in listing:
            if not isinstance(item, dict) or set(item) != {"name", "sha256", "size"}:
                raise ValueError("build claims must contain only name, sha256, size")
            name = safe_name(item["name"])
            if name not in expected or name in seen or type(item["size"]) is not int or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
                raise ValueError("invalid/duplicate handoff claim")
            seen.add(name)
            if entries[name].file_size != item["size"]:
                raise ValueError("handoff size mismatch")
            with archive.open(name) as stream:
                if digest(stream) != item["sha256"]:
                    raise ValueError("handoff file digest mismatch")
            if name.endswith(".sbom.json"):
                if item["size"] > 64 * 1024**2:
                    raise ValueError("oversized SBOM")
                verify_sbom(archive.read(name), name.removesuffix(".sbom.json"))
        # Nothing is materialized until the entire ZIP/list has been checked.
        target.mkdir(exist_ok=False)
        for name in sorted(expected):
            with archive.open(name) as source, (target / name).open("xb") as dest:
                shutil.copyfileobj(source, dest)
    return {name: image_descriptor(target / name, name == "public.oci.tar")
            for name in ("public.oci.tar", "lambda.docker.tar") if name in expected}


def verify_all(args):
    # Options and digests come from trusted workflow inputs/needs, not build data.
    options = {}
    for name, variable in (("macos", "MACOS_ENABLED"), ("brew", "BREW_ENABLED"), ("msi", "MSI_ENABLED"),
                           ("docker", "PUBLIC_IMAGE"), ("lambda_", "LAMBDA_IMAGE")):
        value = os.environ[variable]
        if value not in ("true", "false"):
            raise ValueError("invalid release option: " + variable)
        options[name] = value == "true"
    producers = ["binaries"] + (["windows"] if options["msi"] else []) + (
        ["docker"] if options["docker"] or options["lambda_"] else [])
    expected = {producer: inventory(producer, args.repo, args.tag, options["brew"],
                                    options["docker"], options["lambda_"], options["macos"]) for producer in producers}
    source, target = Path(args.source), Path(args.target)
    if {path.name for path in source.iterdir()} != set(expected):
        raise ValueError("raw artifact producers differ from enabled inventory")
    target.mkdir(exist_ok=False)
    descriptors = {}
    for producer, names in expected.items():
        current = argparse.Namespace(producer=producer, source=str(source / producer),
                                     target=str(target / producer), sha256=os.environ[producer.upper() + "_SHA256"])
        descriptors.update(verify(current, names))
    # This result is generated only by trusted verification after ALL handoffs
    # pass; producer ZIPs cannot supply or overwrite it.
    (target / "image-descriptors.json").write_text(json.dumps(descriptors, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("create", "verify", "verify-all"))
    parser.add_argument("--producer", choices=("binaries", "windows", "docker"))
    parser.add_argument("--repo", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--sha256")
    parser.add_argument("--no-macos", dest="macos", action="store_false")
    for option in ("brew", "docker", "lambda"):
        parser.add_argument("--" + option, dest=option + ("_" if option == "lambda" else ""), action="store_true")
    args = parser.parse_args()
    try:
        if args.mode != "verify-all" and args.producer is None:
            raise ValueError("--producer is required for create/verify")
        {"create": create, "verify": verify, "verify-all": verify_all}[args.mode](args)
    except (ValueError, KeyError, TypeError, OSError, zipfile.BadZipFile, tarfile.TarError) as error:
        parser.exit(1, f"handoff refused: {error}\n")


if __name__ == "__main__":
    main()
