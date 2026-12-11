#!/usr/bin/env python3
"""Read authenticated v1 entries; reconcile public release digests, never payload hashes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from datetime import datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DIST = "https://dist.conductorone.com"
GITHUB = "https://api.github.com"
ISSUER = "https://token.actions.githubusercontent.com"
PINNED = {
    "https://github.com/ConductorOne/github-workflows/.github/workflows/release.yaml@refs/tags/v4",
    "https://github.com/ConductorOne/github-axiomatic-workflows/.github/workflows/release.yaml@refs/tags/v1",
    "https://github.com/ConductorOne/multipass-workflows/.github/workflows/release-artifacts.yaml@refs/tags/v1",
}
LANE_WORKFLOWS = {
    "conductorone/baton-github-test": "https://github.com/ConductorOne/github-workflows/.github/workflows/release.yaml",
    "conductorone/baton-axiomatic-test": "https://github.com/ConductorOne/github-axiomatic-workflows/.github/workflows/release.yaml",
}
WATCHED_WORKFLOWS = {san.rsplit("@", 1)[0] for san in PINNED}
WINDOW = 6 * 3600
FRESHNESS = 2 * 3600


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url):
    if urlsplit(url).scheme != "https" or urlsplit(url).netloc not in {"dist.conductorone.com", "api.github.com"}:
        raise ValueError("unexpected lookup host")
    headers = {"User-Agent": "release-rekor-monitor"}
    if url.startswith(GITHUB + "/") and os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=30) as response:
        return response.read()


def checkpoint_progress(checkpoint, previous, now):
    # Signed checkpoints have no timestamp. Track the first observation of the
    # SAME origin/size/root; a new note signature alone is not log progress.
    fields = checkpoint.replace("\\n", "\n").splitlines()
    if len(fields) < 3 or not fields[1].isdigit():
        raise ValueError("malformed checkpoint")
    view = hashlib.sha256("\n".join(fields[:3]).encode()).hexdigest()
    first = previous.get("first_observed", now) if previous.get("view") == view else now
    if first > now:
        raise ValueError("checkpoint observation clock moved backwards")
    return {"view": view, "first_observed": first}, now - first > FRESHNESS


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def run_identity(entry, get=fetch):
    identity = entry.get("identity", {})
    san = identity.get("subjectAlternativeName", "")
    repository_uri = identity.get("sourceRepositoryURI", "")
    if san in PINNED and (not isinstance(repository_uri, str) or not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository_uri)):
        return "ANOMALY", "unidentifiable caller repository under a production identity"
    repository = repository_uri.removeprefix("https://github.com/")
    workflow, _, ref = san.rpartition("@")
    # Only the two lanes may use their own workflow at a branch or commit.
    # This is a candidate exception, not LANE until the run evidence joins.
    lane = (LANE_WORKFLOWS.get(repository.lower()) == workflow
            and (ref.startswith("refs/heads/") and bool(ref.removeprefix("refs/heads/"))
                 or re.fullmatch(r"[0-9a-fA-F]{40}", ref) is not None))
    if identity.get("issuer") != ISSUER:
        return "ANOMALY", "unexpected workflow issuer"
    if (repository_uri.startswith("https://github.com/")
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            and repository.split("/")[0].lower() != "conductorone"
            and workflow in WATCHED_WORKFLOWS):
        if san in PINNED:
            return "OUTSIDE-ORG", f"outside-organisation caller: {repository}"
        return "OUTSIDE-ORG-REF", f"unexpected workflow ref from outside-organisation caller: {repository}"
    if san not in PINNED and not lane:
        return "ANOMALY", "unexpected workflow identity"
    run_uri = identity.get("runInvocationURI", "")
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/actions/runs/([0-9]+)(?:/attempts/([0-9]+))?", run_uri)
    if not repository_uri.startswith("https://github.com/") or not match or match[1] != repository or not identity.get("sourceRepositoryDigest"):
        return "UNKNOWN", "missing or non-joinable certificate run extensions"
    try:
        endpoint = f"{GITHUB}/repos/{repository}/actions/runs/{match[2]}"
        if match[3]:
            endpoint += f"/attempts/{match[3]}"
        run = json.loads(get(endpoint))
    except HTTPError as error:
        if error.code == 404:
            if identity.get("sourceRepositoryVisibilityAtSigning") == "public":
                return "ANOMALY", "missing run"
            return "UNKNOWN", "run not readable for source not public at signing (404)"
        return "PENDING", f"run lookup unavailable ({error.code})"
    if run.get("repository", {}).get("full_name", "").lower() != repository.lower() or run.get("head_sha") != identity["sourceRepositoryDigest"]:
        return "ANOMALY", "run repository or commit differs from certificate"
    if run.get("status") != "completed":
        return "PENDING", "run has not concluded"
    # GitHub returns a call spelling such as @v4 plus a canonical ref. For a
    # direct SHA call without ref, retain the actual ref spelled in path.
    references = {item.get("path", "").rsplit("@", 1)[0] + "@"
                  + (item.get("ref") or item.get("path", "").rpartition("@")[2])
                  for item in run.get("referenced_workflows", [])}
    if san.removeprefix("https://github.com/") not in references:
        return "ANOMALY", "run does not reference the signed workflow ref"
    signed_at = entry["integrated_time"]
    if not timestamp(run["run_started_at"]) - 600 <= signed_at <= timestamp(run["updated_at"]) + 600:
        return "ANOMALY", "signature time is not plausible for the run"
    if lane:
        return "LANE", "authenticated test-lane run on its own non-production workflow ref"
    return "MATCH", "real concluded run on the pinned workflow"


def release_data(identity, get=fetch):
    repository = identity.get("sourceRepositoryURI", "").removeprefix("https://github.com/")
    ref = identity.get("sourceRepositoryRef", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not ref.startswith("refs/tags/"):
        return None, "UNKNOWN", "missing repository/tag or unknown storage alias"
    tag = ref.removeprefix("refs/tags/")
    if not tag or "/" in tag or tag in {".", ".."}:
        return None, "UNKNOWN", "non-joinable release tag"
    catalog = json.loads(get(DIST + "/index.json"))["catalogs"].get(repository)
    if not catalog or catalog.get("hidden"):
        return None, "UNKNOWN", "catalog hidden or storage alias not published"
    base = f"{DIST}/releases/{repository}"
    index = json.loads(get(base + "/index.json"))
    release = index["semvers"].get(tag)
    if not release:
        return None, "PENDING", "release not published yet"
    url = f"{base}/{quote(tag, safe='')}/manifest.json"
    if release.get("manifest") != url:
        return None, "UNKNOWN", "unexpected manifest location"
    raw = get(url)
    manifest = json.loads(raw)
    org, name = repository.split("/")
    if (manifest.get("org"), manifest.get("name"), manifest.get("semver")) != (org, name, tag):
        return None, "UNKNOWN", "manifest release identity differs from index"
    digests = {hashlib.sha256(raw).hexdigest()}
    digests.update(asset["sha256"].lower() for asset in manifest.get("assets", {}).values() if re.fullmatch(r"[0-9a-fA-F]{64}", asset.get("sha256", "")))
    # There is no signed flag today. Only public-ECR image indexes belong to the
    # current signed-image set; private Lambda images do not grant ambiguity budget.
    budget = sum(image.get("isIndex") is True and image.get("uri", "").startswith("public.ecr.aws/")
                 for image in manifest.get("images", {}).values())
    return {"key": f"{repository}@{tag}", "digests": digests, "budget": budget}, "READY", "public release loaded"


def evaluate(entry, state, now, get=fetch):
    identity = entry.get("identity", {})
    row = {"uuid": entry["uuid"], "log_index": entry["index"],
           "san": identity.get("subjectAlternativeName"), "repository": identity.get("sourceRepositoryURI"),
           "run_uri": identity.get("runInvocationURI"), "subject_digest": entry.get("digest"),
           "run_identity_match": "UNKNOWN", "artifact_authorized": "UNKNOWN"}
    if entry.get("error"):
        row.update(status="INFORMATIONAL" if entry["error"] == "UNAUTHENTICATED-SAN" else "MONITOR-ERROR", reason=entry["error"])
        if row["status"] == "MONITOR-ERROR":
            state.setdefault("first_seen", {}).setdefault(entry["uuid"], now)
        return row
    # The helper deliberately emits no certificate identity for attestations.
    # Do not invent caller or issuer verdicts for these opaque payloads.
    if entry.get("kind") in {"dsse", "intoto"} and not identity:
        row.update(status="UNKNOWN", reason="opaque or unsupported signed payload; never compare payloadHash to artifact digest")
        return row
    if entry.get("kind") == "hashedrekord" and not identity:
        row.update(status="ANOMALY", reason="hashedrekord entry missing authenticated identity")
        return row
    first = state.setdefault("first_seen", {}).setdefault(entry["uuid"], now)
    expired = now - first >= WINDOW
    run_status, reason = run_identity(entry, get)
    if run_status in {"OUTSIDE-ORG", "OUTSIDE-ORG-REF"}:
        row.update(status="ANOMALY", reason=reason,
                   anomaly_class="OUTSIDE-ORG" if run_status == "OUTSIDE-ORG" else "UNEXPECTED-WORKFLOW-REF",
                   outside_org_caller=identity["sourceRepositoryURI"].removeprefix("https://github.com/"))
        return row
    if run_status not in {"LANE", "ANOMALY"} and (entry.get("kind") != "hashedrekord" or not entry.get("digest")):
        row.update(status="UNKNOWN", reason="opaque or unsupported signed payload; never compare payloadHash to artifact digest")
        return row
    row["run_identity_match"] = "UNKNOWN" if run_status == "PENDING" and "lookup unavailable" in reason else run_status
    if run_status != "MATCH":
        status = "ANOMALY" if run_status == "PENDING" and expired else run_status
        if status == "PENDING" and "lookup unavailable" in reason:
            status = "UNKNOWN"
        row.update(status=status, reason=reason)
        if row["run_identity_match"] != "UNKNOWN":
            return row
    artifact = evaluate_artifact(entry, row.copy(), state, expired, get)
    if run_status != "MATCH" and artifact["status"] != "ANOMALY":
        if row["status"] == "ANOMALY" or artifact["status"] == "MATCHED":
            artifact.update(status=row["status"], reason=row["reason"])
        elif "unavailable" in row["reason"]:
            artifact["reason"] = row["reason"] + "; " + artifact["reason"]
    return artifact


def evaluate_artifact(entry, row, state, expired, get):
    try:
        release, release_status, reason = release_data(entry.get("identity", {}), get)
    except HTTPError as error:
        release = None
        release_status = "UNKNOWN" if error.code == 403 else "PENDING"
        reason = "release catalog not readable (403)" if error.code == 403 else f"release lookup unavailable ({error.code})"
    if release_status != "READY":
        status = "ANOMALY" if release_status == "PENDING" and expired else release_status
        if status == "PENDING" and "lookup unavailable" in reason:
            status = "UNKNOWN"
        row.update(status=status, reason=reason)
        return row
    if entry["digest"] in release["digests"]:
        row.update(status="MATCHED", artifact_authorized="AUTHORIZED", reason="signed-byte digest recorded in this public release")
        return row
    if not expired:
        row.update(status="PENDING", reason="digest not recorded yet; bounded reconciliation window")
        return row
    hashes = state.setdefault("unmatched_hashes", {}).setdefault(release["key"], [])
    if entry["digest"] not in hashes:
        hashes.append(entry["digest"])
    if len(hashes) <= release["budget"]:
        row.update(status="UNKNOWN", reason="unmatched hash within this release's opaque image-payload budget")
    else:
        row.update(status="ANOMALY", artifact_authorized="UNRECORDED", reason="unexpected digest exceeds signed-image ambiguity budget")
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default="monitor-state")
    parser.add_argument("--identities", default="monitor-state/identities.jsonl")
    parser.add_argument("--entry-helper", required=True)
    parser.add_argument("--bootstrap", action="store_true")
    args = parser.parse_args()
    directory = Path(args.state_dir)
    state_path = directory / "reconciliation.json"
    if state_path.exists():
        state = json.loads(state_path.read_text())
    elif args.bootstrap:
        state = {}
    else:
        raise ValueError("missing reconciliation state; refusing to reset monitor history")
    now = int(time.time())
    progress, stale = checkpoint_progress((directory / "checkpoint.txt").read_text(), state.get("checkpoint", {}), now)
    observations = {item["UUID"]: item for item in state.get("pending", [])}
    for line in Path(args.identities).read_text().splitlines():
        item = json.loads(line)
        observations[item["UUID"]] = item
    rows = []
    lookup_failed = False
    opaque_attestation_count = 0
    if observations:
        checked = subprocess.run([args.entry_helper, "-checkpoint", str(directory / "checkpoint.txt")],
                                 input="".join(json.dumps(item) + "\n" for item in observations.values()),
                                 capture_output=True, text=True, check=True)
        entries = [json.loads(line) for line in checked.stdout.splitlines()]
        if {item["uuid"] for item in entries} != set(observations):
            raise ValueError("proof helper omitted observations")
        cache = {}
        def cached_get(url):
            if url not in cache:
                cache[url] = fetch(url)
            return cache[url]
        for entry in entries:
            if entry.get("kind") in {"dsse", "intoto"} and not entry.get("identity"):
                opaque_attestation_count += 1
            try:
                rows.append(evaluate(entry, state, now, cached_get))
            except (URLError, KeyError, ValueError, OSError, TypeError, AttributeError, HTTPException) as error:
                identity = entry.get("identity")
                if not isinstance(identity, dict):
                    identity = {}
                rows.append({"uuid": entry.get("uuid"), "log_index": entry.get("index"),
                             "san": identity.get("subjectAlternativeName"), "repository": identity.get("sourceRepositoryURI"),
                             "run_uri": identity.get("runInvocationURI"), "subject_digest": entry.get("digest"),
                             "run_identity_match": "UNKNOWN", "artifact_authorized": "UNKNOWN",
                             "status": "UNKNOWN", "reason": f"lookup unavailable ({type(error).__name__}): {error}"})
                lookup_failed = True
    # Public reusable workflows let outsiders mint arbitrary entry volume.
    # Keep one finding per authenticated caller repository, not per entry.
    outside_findings = {}
    deduplicated = []
    for row in rows:
        caller = row.get("outside_org_caller")
        if not caller:
            deduplicated.append(row)
            continue
        key = caller.lower()
        if key not in outside_findings:
            row["entry_count"] = 1
            outside_findings[key] = row
            deduplicated.append(row)
        else:
            finding = outside_findings[key]
            count = finding["entry_count"] + 1
            # Prefer the distinct production-identity class in mixed-ref groups.
            if row["anomaly_class"] == "OUTSIDE-ORG":
                finding.update(anomaly_class="OUTSIDE-ORG",
                               reason=f"outside-organisation caller: {finding['outside_org_caller']}; includes a watched production identity")
            finding["entry_count"] = count
    rows = deduplicated
    state["checkpoint"] = progress
    retry = {row["uuid"] for row in rows
             if (row["status"] in {"PENDING", "MONITOR-ERROR"}
                 or (row["status"] == "UNKNOWN" and "unavailable" in row["reason"]))
             and now - state.get("first_seen", {}).get(row["uuid"], now) < WINDOW}
    state["pending"] = [item for uuid, item in observations.items() if uuid in retry]
    state["first_seen"] = {key: value for key, value in state.get("first_seen", {}).items() if key in retry}
    state_path.write_text(json.dumps(state, indent=2) + "\n")
    report = {"alert_channel_placeholder": "#ops-testing-new-alerts", "checkpoint_stale": stale,
              "opaque_attestation_count": opaque_attestation_count, "entries": rows}
    diagnostics = directory / "diagnostics.log"
    chain_failures = diagnostics.read_text().count("Certificate chain for log entry") if diagnostics.exists() else 0
    report["unauthenticated_san_diagnostics"] = {"status": "INFORMATIONAL", "label": "UNAUTHENTICATED-SAN",
                                               "count": chain_failures, "run_identity_match": "UNKNOWN"}
    (directory / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    Path(args.identities).write_text("")
    print(json.dumps(report, indent=2))
    if lookup_failed or stale or any(row["status"] in {"ANOMALY", "MONITOR-ERROR"} for row in rows):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"monitor lookup or proof check failed: {error}", file=sys.stderr)
        sys.exit(1)
