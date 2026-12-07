"""The local model client judges a reply by progress, not by its total time (verify_v2_models._stream_chat and
LocalChat). Scenario of 7 Dec 2026: a fixed 20 s cap timed out most claim checks on the owner's host, where a warm
reader call took 45 to 56 s; a cap sized on one machine fails on the next. Here a stand-in model host on a local port
streams NDJSON the way Ollama does, with the pauses each test needs."""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from topos import local_serving as ls
from topos.query import verify_v2_models as m

DONE = {"done": True, "done_reason": "stop", "load_duration": 3_000_000_000, "prompt_eval_count": 600,
        "prompt_eval_duration": 2_000_000_000, "eval_count": 40, "eval_duration": 4_000_000_000}


def _host(script):
    """A model host that answers each POST by running ``script(write)``; ``write(obj)`` sends one NDJSON chunk."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status = script.status if hasattr(script, "status") else 200
            if hasattr(script, "before_headers"):
                time.sleep(script.before_headers)
            self.send_response(status)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def write(obj):
                data = (json.dumps(obj) + "\n").encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()
            try:
                script(write)
                self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture
def host():
    servers = []

    def start(script):
        server, base = _host(script)
        servers.append(server)
        return base
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _tokens(*pieces, gap=0.0, final=DONE):
    def script(write):
        for piece in pieces:
            write({"message": {"role": "assistant", "content": piece}, "done": False})
            time.sleep(gap)
        if final is not None:
            write(final)
    return script


def stream(base, **limits):
    return m._stream_chat(base + "/api/chat", {"model": "x", "messages": []},
                          **{"ceiling": 10.0, "first_token_s": 5.0, "stall_s": 5.0, **limits})


def test_a_slow_reply_that_keeps_making_progress_is_never_cut_off(host):
    """Longer in all than its first-token wait and its stall window together, but never quiet for either."""
    base = host(_tokens('{"a"', " ", ":", " ", "1", "}", gap=0.3))
    started = time.monotonic()
    reply = stream(base, first_token_s=0.8, stall_s=0.6)
    assert time.monotonic() - started > 0.8 + 0.6
    assert json.loads(reply["message"]["content"]) == {"a": 1} and reply["eval_count"] == 40 and reply["done"] is True


def test_no_first_token_in_time_is_a_load_timeout(host):
    script = _tokens("{}")
    script.before_headers = 1.0  # the host is still loading the model
    base = host(script)
    with pytest.raises(m.ModelUnavailable, match="^load_timeout$"):
        stream(base, first_token_s=0.3)


def test_tokens_that_stop_are_a_stall(host):
    def script(write):
        write({"message": {"content": "{"}, "done": False})
        time.sleep(1.0)
        write(DONE)
    base = host(script)
    with pytest.raises(m.ModelUnavailable, match="^stalled$"):
        stream(base, stall_s=0.3)


def test_the_callers_ceiling_still_holds(host):
    base = host(_tokens(*"abcdefghij", gap=0.1))
    with pytest.raises(m.ModelUnavailable, match="^TimeoutError$"):
        stream(base, ceiling=0.45, stall_s=5.0)


def test_an_error_mid_reply_and_an_http_error_are_named(host):
    base = host(_tokens("{", final={"error": "model runner has unexpectedly stopped"}))
    with pytest.raises(m.ModelUnavailable, match="^stream_error$"):
        stream(base)
    script = _tokens()
    script.status = 500
    with pytest.raises(m.ModelUnavailable, match="^http_500$"):
        stream(host(script))


def test_a_reply_cut_before_its_final_chunk_is_incomplete(host):
    base = host(_tokens("{", final=None))
    with pytest.raises(m.ModelUnavailable, match="^IncompleteRead$"):
        stream(base)


def test_no_host_is_the_same_cause_as_before():
    """The lane pauses on ``URLError`` (LOCAL_PAUSE_CAUSES), as it did with the non-streaming client."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(m.ModelUnavailable, match="^URLError$"):
        stream(f"http://127.0.0.1:{port}")


def test_local_chat_streams_measures_the_host_and_parses(host, monkeypatch):
    monkeypatch.setattr(ls, "_speeds", {})
    base = host(_tokens('{"category": ', '"did"}'))
    usage = m.Usage()
    out = m.LocalChat(model="stream-test", base_url=base)("s", "u", m.OutputSchema({"type": "object"}, max_tokens=64), 10.0, usage)
    assert out == {"category": "did"}
    assert (usage.calls, usage.prompt_tokens, usage.output_tokens) == (1, 600, 40)
    assert ls.speed("stream-test") == {"calls": 1, "load_s": 3.0, "prompt_tps": 300.0, "gen_tps": 10.0}


def test_local_chat_sizes_its_waits_from_the_hosts_speed(monkeypatch):
    seen = {}

    def fake(url, body, *, ceiling, first_token_s, stall_s):
        seen.update(ceiling=ceiling, first=first_token_s, stall=stall_s, stream=body["stream"])
        return {"message": {"content": "{}"}}
    monkeypatch.setattr(m, "_stream_chat", fake)
    monkeypatch.setattr(ls, "_speeds", {})
    ls.record_speed("sized", {"load_duration": 100e9, "prompt_eval_count": 1000, "prompt_eval_duration": 100e9,
                              "eval_count": 100, "eval_duration": 100e9})
    m.LocalChat(model="sized", base_url="http://127.0.0.1:1")("s" * 300, "u" * 300, {}, 1800.0, m.Usage())
    assert seen["stream"] is True and 1799.0 < seen["ceiling"] <= 1800.0
    assert seen["first"] == pytest.approx(ls.SPEED_MARGIN * (100 + 200 / 10))  # 600 chars ~ 200 tokens at 10 tok/s
    assert seen["stall"] == ls.STALL_FLOOR_S
