"""Optional live HTTP smoke test through Uvicorn, not ASGI TestClient."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request


def main() -> None:
    with tempfile.TemporaryDirectory() as data_dir, tempfile.TemporaryFile() as logs:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory",
             "--host", "127.0.0.1", "--port", str(port)],
            env={**os.environ, "PAYMENTS_DATA_DIR": data_dir,
                 "DEMO_PROVIDER_MODE": "timeout-after-commit"},
            stdout=logs, stderr=logs,
        )
        base = f"http://127.0.0.1:{port}"
        try:
            for _ in range(50):
                try:
                    with urllib.request.urlopen(base + "/openapi.json", timeout=0.5) as reply:
                        assert reply.status == 200
                    break
                except OSError:
                    if server.poll() is not None:
                        raise RuntimeError("Uvicorn exited before startup")
                    time.sleep(0.1)
            else:
                raise RuntimeError("Uvicorn startup timed out")

            def post(path, payload=None):
                request = urllib.request.Request(
                    base + path, data=json.dumps(payload).encode() if payload is not None else b"",
                    method="POST", headers={"Content-Type": "application/json",
                                              "Idempotency-Key": "smoke-checkout-001"})
                with urllib.request.urlopen(request, timeout=3) as reply:
                    return reply.status, json.load(reply)

            payload = {"amount_minor": 4200, "currency": "USD"}
            status, first = post("/payments", payload)
            assert status == 202 and first["state"] == "unknown"
            status, replay = post("/payments", payload)
            assert status == 202 and replay == first
            status, final = post("/payments/" + first["id"] + "/reconcile")
            assert status == 200 and final["state"] == "succeeded" and final["id"] == first["id"]
            print("PASS: OpenAPI 200; initial 202 unknown; replay 202 same UUID; reconciliation 200 succeeded")
        except BaseException:
            logs.seek(0)
            print(logs.read().decode(), file=sys.stderr)
            raise
        finally:
            server.terminate()
            server.wait(timeout=5)


if __name__ == "__main__":
    main()
