#!/usr/bin/env python3
"""Opt-in real cosign v2.6.6 check; no real identity or registry credentials.

Run with COSIGN=/path/to/cosign python3 scripts/test-cosign-token-flow.py.
The registry and empty/invalid OIDC response are local fixtures. Cosign may
bootstrap public Sigstore trust metadata; no valid token or signature is issued.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    cosign = os.environ.get("COSIGN", "cosign")
    version = subprocess.run([cosign, "version"], capture_output=True, text=True, check=True)
    assert "v2.6.6" in version.stdout and "75f97a8b8b2e018b75b53bf7ecfa1afce63a0213" in version.stdout, version.stdout
    state = dict(mode="absent", tokens=0)

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/token?"):
                state["tokens"] += 1
                body = b'{"value":""}' if state["mode"] == "empty" else b"unavailable"
                status = 200
            elif self.path == "/v2/":
                body, status = b"{}", 200
            else:
                body, status = b'{"errors":[{"code":"MANIFEST_UNKNOWN","message":"fixture"}]}', 404
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with tempfile.TemporaryDirectory(prefix="cosign-token-flow-") as temporary:
            work = Path(temporary)
            artifact = work / "artifact"
            artifact.write_text("fixture\n")
            predicate = work / "predicate.json"
            predicate.write_text("{}\n")
            image = f"127.0.0.1:{server.server_port}/fixture@sha256:" + "0" * 64
            commands = {
                "sign-blob": ["--new-bundle-format", "--bundle", str(work / "blob.json"), str(artifact)],
                "sign": [image],
                "attest": ["--predicate", str(predicate), "--type", "custom", image],
                "attest-blob": ["--predicate", str(predicate), "--type", "custom", "--bundle", str(work / "attest.json"), str(artifact)],
            }
            for mode in ("absent", "empty", "invalid"):
                state.update(mode=mode, tokens=0)
                env = dict(os.environ)
                for key in ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "SIGSTORE_ID_TOKEN", "GITHUB_ACTIONS"):
                    env.pop(key, None)
                if mode != "absent":
                    env.update(ACTIONS_ID_TOKEN_REQUEST_URL=f"http://127.0.0.1:{server.server_port}/token?fixture=1",
                               ACTIONS_ID_TOKEN_REQUEST_TOKEN="synthetic-fixture-not-a-credential")
                for command, args in commands.items():
                    started = time.monotonic()
                    result = subprocess.run(["bash", str(ROOT / "scripts/run-once.sh"), cosign, command,
                                             "--yes", "--fulcio-auth-flow=token", "--oidc-provider=github-actions", *args],
                                            env=env, capture_output=True, text=True, timeout=40)
                    elapsed = time.monotonic() - started
                    output = result.stdout + result.stderr
                    assert result.returncode == 1, output
                    assert "device flow" not in output.lower(), output
                    assert "::error::the identity-token service returned an invalid response" in result.stderr, output
                    suffix = ("getting key from Fulcio: reading id token: fetching ambient OIDC credentials: " if mode == "invalid" else
                              "getting key from Fulcio: retrieving cert: go-jose/go-jose: compact JWS format must have three parts")
                    error = next(line for line in result.stderr.splitlines() if line.startswith("Error: "))
                    prefix = {"sign-blob": f"Error: signing {artifact}: getting Fulcio signer: ",
                              "sign": f"Error: signing [{image}]: signing digest: getting Fulcio signer: ",
                              "attest": f"Error: signing {image}: getting Fulcio signer: ",
                              "attest-blob": "Error: getting Fulcio signer: "}[command]
                    assert error.startswith(prefix + suffix), error
                    print(f"{mode} {command}: exit=1, {elapsed:.2f}s, no device flow\n{error}", flush=True)
                assert state["tokens"] == (0 if mode == "absent" else 4), state
            assert not (work / "blob.json").exists()
            assert not (work / "attest.json").exists()
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


if __name__ == "__main__":
    main()
