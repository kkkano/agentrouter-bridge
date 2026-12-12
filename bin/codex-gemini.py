import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from codex_gemini_stream import CallStore, Response, model_request, provider_events


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def handler(token, api_key, previous_calls):
    class Bridge(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def json_response(self, status, payload):
            data = encode(payload)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if urlsplit(self.path).path != "/v1/responses":
                self.json_response(404, {"error": {"message": "Use /v1/responses."}})
                return
            value = self.headers.get("Authorization", "")
            if not hmac.compare_digest(value, f"Bearer {token}"):
                self.json_response(401, {"error": {"message": "Invalid local bridge credential."}})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8_000_000:
                    raise ValueError("Invalid request size.")
                payload = json.loads(self.rfile.read(size))
                model, native, tools = model_request(payload, previous_calls)
            except (KeyError, TypeError, ValueError) as error:
                self.json_response(400, {"error": {"message": str(error)}})
                return

            streaming = payload.get("stream", False)
            sequence = 0

            def emit(kind, fields):
                nonlocal sequence
                if not streaming:
                    return
                data = encode({"type": kind, "sequence_number": sequence, **fields})
                self.wfile.write(f"event: {kind}\ndata: ".encode() + data + b"\n\n")
                self.wfile.flush()
                sequence += 1

            result = Response(payload["model"], emit, previous_calls, tools)
            if streaming:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                emit("response.created", {"response": result.snapshot("in_progress")})
            events = provider_events(model, native, api_key)
            try:
                for part in events:
                    result.push(part)
                final = result.finish()
                if streaming:
                    emit("response." + final["status"], {"response": final})
                else:
                    self.json_response(200, final)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except RuntimeError as error:
                failure = {"code": "provider_error", "message": str(error)}
                if streaming:
                    emit("response.failed", {"response": result.snapshot("failed", failure)})
                else:
                    self.json_response(502, {"error": failure})
            finally:
                events.close()

    return Bridge


def main():
    api_key = (os.environ.get("AGENTROUTER_API_KEY") or "").strip()
    if not api_key:
        raise SystemExit("Set AGENTROUTER_API_KEY or start this script using codex-gemini.ps1.")
    codex = shutil.which("codex.exe")
    if not codex:
        raise SystemExit("Install Codex CLI and add codex.exe to PATH.")

    token = secrets.token_urlsafe(32)
    key_variables = {"AGENTROUTER_API_KEY", "AGENTROUTER_OPENCODE_API_KEY"}
    codex_env = {key: value for key, value in os.environ.items() if key.upper() not in key_variables}
    codex_env["CODEX_GEMINI_BRIDGE_TOKEN"] = token
    codex_env["NO_PROXY"] = ",".join(filter(None, [codex_env.get("NO_PROXY"), "127.0.0.1", "localhost"]))

    previous_calls = CallStore()
    with ThreadingHTTPServer(("127.0.0.1", 0), handler(token, api_key, previous_calls)) as server:
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        options = [
            'model="gemini-4-neon"', 'model_provider="local-gemini"', 'web_search="disabled"',
            'model_providers.local-gemini.name="Local Gemini bridge"',
            f'model_providers.local-gemini.base_url="http://127.0.0.1:{server.server_port}/v1"',
            'model_providers.local-gemini.env_key="CODEX_GEMINI_BRIDGE_TOKEN"',
            'model_providers.local-gemini.wire_api="responses"',
            'model_providers.local-gemini.request_max_retries=0', 'model_providers.local-gemini.stream_max_retries=0',
        ]
        args = [codex]
        for setting in options:
            args.extend(["-c", setting])
        try:
            return subprocess.run([*args, *sys.argv[1:]], env=codex_env).returncode
        finally:
            server.shutdown()
            listener.join()
            previous_calls.close()


if __name__ == "__main__":
    raise SystemExit(main())
