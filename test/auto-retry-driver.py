#!/usr/bin/env python3
"""Regression test: /retry must survive provider auto-retry and remove its trigger.

Uses a local OpenAI-compatible mock provider (no network/API key) and RPC mode:
  1. error tail + persistent 503 -> initial request + all 3 automatic retries run,
     no extension error, auto_retry_end fires, trigger is omitted from projection.
  2. completed tail + persistent 503 + `/retry force` -> old answer stays untouched
     in the session while retried requests never contain it.
  3. error tail + 503 then 200 -> normal retry succeeds and trigger is omitted.
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
PI_BIN = os.environ.get("PI_BIN", "pi")


class MockProvider:
    def __init__(self, fail_count: int | None):
        self.fail_count = fail_count
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                with provider.lock:
                    provider.requests.append(body)
                    n = len(provider.requests)
                if provider.fail_count is None or n <= provider.fail_count:
                    payload = json.dumps(
                        {
                            "error": {
                                "message": "Selected model is at capacity. Please try a different model.",
                                "type": "server_error",
                            }
                        }
                    ).encode()
                    self.send_response(503)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("cache-control", "no-cache")
                self.send_header("connection", "close")
                self.end_headers()
                chunks = [
                    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"}, "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                ]
                for chunk in chunks:
                    chunk.update({"id": "x", "object": "chat.completion.chunk", "created": int(time.time()), "model": "mock-model"})
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def write_env(root: pathlib.Path, base_url: str) -> dict[str, str]:
    agent = root / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    (agent / "settings.json").write_text(
        json.dumps(
            {
                "defaultProvider": "local",
                "defaultModel": "mock-model",
                "defaultThinkingLevel": "off",
                "packages": [],
                "retry": {"enabled": True, "maxRetries": 3, "baseDelayMs": 20},
            }
        )
    )
    (agent / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "local": {
                        "name": "Local",
                        "baseUrl": base_url,
                        "apiKey": "test-key",
                        "api": "openai-completions",
                        "models": [
                            {
                                "id": "mock-model",
                                "name": "Mock",
                                "reasoning": False,
                                "input": ["text"],
                                "contextWindow": 128000,
                                "maxTokens": 4096,
                            }
                        ],
                    }
                }
            }
        )
    )
    return dict(os.environ, PI_CODING_AGENT_DIR=str(agent))


def write_session(path: pathlib.Path, stop_reason: str) -> None:
    usage = {
        "input": 10,
        "output": 5,
        "cacheRead": 0,
        "cacheWrite": 0,
        "totalTokens": 15,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }
    assistant = {
        "role": "assistant",
        "content": [{"type": "text", "text": "OLD_ANSWER"}],
        "api": "openai-completions",
        "provider": "local",
        "model": "mock-model",
        "usage": usage,
        "stopReason": stop_reason,
        "timestamp": 1794190002000,
        "durationMs": 10,
    }
    if stop_reason == "error":
        assistant["content"] = []
        assistant["errorMessage"] = "503: Selected model is at capacity."
    entries = [
        {
            "type": "session",
            "version": 3,
            "id": "01a1bdeb-0000-7000-8000-000000000000",
            "timestamp": "2026-11-09T00:00:00.000Z",
            "cwd": str(path.parent),
        },
        {
            "type": "message",
            "id": "e1",
            "parentId": None,
            "timestamp": "2026-11-09T00:00:01.000Z",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "hello"}],
                "timestamp": 1794190000000,
            },
        },
        {
            "type": "message",
            "id": "e2",
            "parentId": "e1",
            "timestamp": "2026-11-09T00:00:02.000Z",
            "message": assistant,
        },
    ]
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n")


def run_case(name: str, *, stop_reason: str, command: str, fail_count: int | None) -> list[dict]:
    provider = MockProvider(fail_count)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="pi-retry-auto-"))
    try:
        env = write_env(tmp, provider.base_url)
        session = tmp / "session.jsonl"
        write_session(session, stop_reason)
        proc = subprocess.Popen(
            [
                PI_BIN,
                "-ne",
                "--mode",
                "rpc",
                "--session",
                str(session),
                "-e",
                str(ROOT / "index.ts"),
            ],
            cwd=tmp,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        events: list[dict] = []
        settled = threading.Event()

        def drain() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except Exception:
                    continue
                events.append(event)
                if event.get("type") == "agent_settled":
                    settled.set()

        threading.Thread(target=drain, daemon=True).start()
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"id": "p1", "type": "prompt", "message": command}) + "\n")
        proc.stdin.flush()
        if not settled.wait(20):
            proc.kill()
            raise AssertionError(f"{name}: timed out waiting for agent_settled")
        time.sleep(0.2)
        proc.kill()
        proc.wait(timeout=5)

        errors = [e for e in events if e.get("type") == "extension_error"]
        assert not errors, f"{name}: extension errors: {errors}"

        entries = [json.loads(line) for line in session.read_text().splitlines() if line.strip()]
        trigger_ids = [
            e["id"] for e in entries if e.get("type") == "custom_message" and e.get("customType") == "pi-retry/trigger"
        ]
        latest_edit = {
            e.get("targetId"): e for e in entries if e.get("type") == "context_edit"
        }
        assert trigger_ids, f"{name}: missing trigger entry"
        for trigger_id in trigger_ids:
            assert trigger_id in latest_edit and latest_edit[trigger_id].get("replacement") is None, (
                f"{name}: trigger was not omitted"
            )

        if stop_reason == "stop":
            old = next(e for e in entries if e.get("id") == "e2")
            assert old["message"]["content"][0]["text"] == "OLD_ANSWER", f"{name}: old answer changed"
            restored = latest_edit.get("e2")
            assert restored is not None and restored.get("replacement") is not None, (
                f"{name}: old answer was left omitted in projection"
            )
            assert "OLD_ANSWER" in json.dumps(restored["replacement"]), f"{name}: old answer not restored"

        # The hidden trigger and the forced-out old answer must never reach the provider.
        for request in provider.requests:
            serialized = json.dumps(request)
            assert "pi-retry/trigger" not in serialized, f"{name}: trigger leaked into provider request"
            assert "OLD_ANSWER" not in serialized, f"{name}: old answer leaked into retried request"

        retry_starts = [e for e in events if e.get("type") == "auto_retry_start"]
        retry_ends = [e for e in events if e.get("type") == "auto_retry_end"]
        assert retry_ends, f"{name}: missing auto_retry_end"

        if fail_count is None:
            assert len(provider.requests) == 4, f"{name}: expected initial + 3 retries, got {len(provider.requests)}"
            assert len(retry_starts) == 3, f"{name}: expected 3 auto retries, got {len(retry_starts)}"
            last = retry_ends[-1]
            assert last.get("success") is False and last.get("attempt") == 3, f"{name}: unexpected retry end: {last}"
            assert "Selected model is at capacity" in str(last.get("finalError")), f"{name}: missing final error: {last}"
        else:
            assert len(provider.requests) == 2, f"{name}: expected 2 requests, got {len(provider.requests)}"
            assert retry_ends[-1].get("success") is True, f"{name}: retry did not succeed: {retry_ends[-1]}"

        return events
    finally:
        provider.close()
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    cases = [
        ("error tail + persistent 503", dict(stop_reason="error", command="/retry", fail_count=None)),
        ("completed tail + force + persistent 503", dict(stop_reason="stop", command="/retry force", fail_count=None)),
        ("error tail + transient 503", dict(stop_reason="error", command="/retry", fail_count=1)),
    ]
    for name, kwargs in cases:
        run_case(name, **kwargs)
        print(f"PASS: {name}")
    print("RESULT: PASS")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as error:
        print(f"FAIL: {error}")
        sys.exit(1)
