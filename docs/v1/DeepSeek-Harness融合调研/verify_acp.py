"""Offline research fixture, from a Papercheck batch to a real DSH process and back.

Use only a trusted local dsh executable. All evidence and provider responses are
synthetic. The MCP and SSE handlers implement only the messages used by this test.
"""

from __future__ import annotations

import argparse
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading

import acp
from acp.schema import (
    AgentMessageChunk, DeniedOutcome, HttpHeader, HttpMcpServer,
    RequestPermissionResponse, TextContentBlock,
)
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "papercheck"))
from server.adapters import LocalToolPermissionBroker
from server.ai.ai04_numeric import NumericChecker
from server.ai.chapters import Assignment, ChapterReview, fingerprint
from server.ai.semantic import _batches, _check_batch, _instructions
from server.ai.units import DocumentText, TextUnit

U1 = "本月设备合格率为 18/24（80%）。"
U2 = "本月设备合格率为 75%。"
TOOLS = {"read_quote": "取本次分配的段落", "recheck_ratio": "用本机规则复算指定段落的比例"}
NAMES = ["mcp__papercheck__" + name for name in TOOLS]
MODEL = "deepseek-flash"
PLAN = [("read_quote", "U99"), ("read_quote", "U2"), ("recheck_ratio", "U1")]
FOLLOW_UP = ("read_quote", "U2")
KEEP = set("""
    llm deepseek-llm-api-extensions deepseek-auth llm-deepseek agent agent-loop
    tools tool-registry-native system-prompt session session-projection
    session-persistence-jsonl session-data-persisted session-title session-checkpoint-policy
    working-directory sandbox sandbox-policy fs-sandbox attachment-local timer token-meter
    jobs acp acp-app-startup
""".split())


def encode(value):
    return json.dumps(value, ensure_ascii=False)


class DumpLoader(yaml.SafeLoader):
    """Inspect the host's YAML without evaluating JavaScript."""


DumpLoader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: loader.construct_scalar(node))


def profile(executable, root, env, instructions):
    def inspect(*args):
        return subprocess.run([executable, *args], cwd=root, env=env, check=True,
                              capture_output=True, text=True, timeout=15).stdout.strip()

    version = inspect("--version")
    rows = yaml.load(inspect("--profile", "acp", "--dump-config"), Loader=DumpLoader)
    ids = [row["id"] for row in rows]
    assert len(ids) == len(set(ids)) and KEEP <= set(ids), "ACP profile changed"
    patch = [{"id": key, "disabled": True} for key in ids if key not in KEEP]
    patch.extend([
        {"id": "acp", "config": {"provider": "deepseek-official", "model": MODEL}},
        {"id": "tool-registry-native", "config": {"allow": NAMES}},
        {"id": "agent-loop", "config": {"maxParallelToolCalls": 1}},
        {"id": "system-prompt", "config": {
            "includeHarnessIdentity": False, "includeRuntimeContext": False,
            "personaPrefix": instructions,
        }},
        {"id": "session-persistence-jsonl", "config": {
            "root": str(root / "dsh" / "sessions"), "compression": "none",
        }},
    ])
    path = root / "papercheck.patch.yml"
    path.write_text(encode(patch), encoding="utf-8")
    args = ["--profile", "acp", "--patch", str(path)]
    actual = yaml.load(inspect(*args, "--dump-config"), Loader=DumpLoader)
    active = {row["id"] for row in actual if row.get("disabled") is not True}
    assert active == KEEP, "Unexpected active plugins"
    return args, {"dsh": version, "profileRows": len(ids), "activeRows": len(active)}


def response_stream(step, model):
    """Ask DSH to execute tools in turn. The fourth response tests quote rejection."""
    if step == 0:
        block = dict(type="text", text="")
        delta = dict(type="text_delta", text="OK")
        stop = "end_turn"
    elif step <= len(PLAN) or step == 5:
        name, key = FOLLOW_UP if step == 5 else PLAN[step - 1]
        block = dict(type="tool_use", id=f"call_{step}", name="mcp__papercheck__" + name, input={})
        delta = dict(type="input_json_delta", partial_json=encode({"id": key}))
        stop = "tool_use"
    else:
        valid = dict(category="前后矛盾", source=dict(id="U1", quote=U1),
                     related=[dict(id="U2", quote=U2)],
                     reason="本月设备合格率分别写为 80% 和 75%，请核对两处口径。")
        invalid = dict(valid, source=dict(id="U1", quote="本月设备合格率为 99%。"))
        block = dict(type="text", text="")
        delta = dict(type="text_delta", text=encode({"findings": [valid, invalid]}))
        stop = "end_turn"
    events = [
        dict(type="message_start", message=dict(id=f"msg_{step}", model=model,
                                                usage=dict(input_tokens=8, output_tokens=1))),
        dict(type="content_block_start", index=0, content_block=block),
        dict(type="content_block_delta", index=0, delta=delta),
        dict(type="content_block_stop", index=0),
        dict(type="message_delta", delta=dict(stop_reason=stop), usage=dict(output_tokens=5)),
        dict(type="message_stop"),
    ]
    return "".join(f"event: {e['type']}\ndata: {encode(e)}\n\n" for e in events)


class Fixture(ThreadingHTTPServer):
    def __init__(self, batch):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.batch = batch
        self.api_key = secrets.token_hex(24)
        self.grant = secrets.token_hex(24)
        self.steps = 0
        self.follow_up_steps = 0
        self.calls = []
        self.tool_lists = 0
        self.offer_control = False
        self.control_names = None
        self.errors = []
        self.waiting = threading.Event()
        self.final_step = threading.Event()
        self.release = threading.Event()

    def tool(self, name, args):
        self.calls.append((name, args.get("id")))
        if name == "read_quote" and args == {"id": "U2"}:
            return self.batch["U2"][1]
        if name == "recheck_ratio" and args == {"id": "U1"}:
            result = NumericChecker().check(DocumentText([self.batch["U1"][0]], 1))
            assert result.findings[0]["ruleId"] == "AI04-CALC-PCT"
            return result.findings[0]["reason"]
        return "OUT_OF_SCOPE"


class Handler(BaseHTTPRequestHandler):
    server: Fixture

    def log_message(self, *args):
        pass

    def send(self, body="", code=200, mime="application/json"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send(code=405)

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size < 262144 or self.headers.get("Origin"):
            return self.send(code=400)
        try:
            body = json.loads(self.rfile.read(size))
            if self.path == "/mcp" and self.headers.get("Authorization") == "Bearer " + self.server.grant:
                return self.mcp(body)
            if self.path == "/v1/messages" and self.headers.get("x-api-key") == self.server.api_key:
                return self.model(body)
            self.server.errors.append("Unexpected path or token")
            self.send(code=403)
        except Exception as exc:
            self.server.errors.append(type(exc).__name__ + " " + str(exc))
            self.send(code=400)

    def mcp(self, body):
        rpc = {"jsonrpc": "2.0", "id": body.get("id")}
        method = body["method"]
        if method == "initialize":
            result = dict(protocolVersion="2025-06-18", capabilities={"tools": {}},
                          serverInfo=dict(name="papercheck", version="1"))
        elif method == "tools/list":
            self.server.tool_lists += 1
            schema = dict(type="object", required=["id"], additionalProperties=False,
                          properties={"id": {"type": "string"}})
            # Measure whether the host filters a third, inert tool in a separate session.
            offered = dict(TOOLS)
            if self.server.offer_control:
                offered["excluded_control"] = "白名单外的测试项"
            result = {"tools": [dict(name=k, description=v, inputSchema=schema) for k, v in offered.items()]}
        elif method == "tools/call":
            params = body["params"]
            answer = self.server.tool(params["name"], params["arguments"])
            result = dict(content=[dict(type="text", text=answer)], isError=answer == "OUT_OF_SCOPE")
        elif "id" not in body:
            return self.send(code=202)
        else:
            # Decline newer discovery so the client negotiates the legacy fixture.
            return self.send(encode(dict(rpc, error=dict(code=-32601, message="Method not found"))))
        self.send(encode(dict(rpc, result=result)))

    def model(self, body):
        fixture = self.server
        assert body["model"] == MODEL
        assert "dsh_session_log" not in body and fixture.grant not in encode(body)
        messages = encode(body["messages"])
        names = sorted(t["name"] for t in body.get("tools", []))
        if "TOOL_FILTER_TEST" in messages:
            assert fixture.offer_control and fixture.control_names is None
            assert U1 not in messages and U2 not in messages
            fixture.control_names = names
            return self.send(response_stream(0, body["model"]), mime="text/event-stream")
        if "RESTORE_TEST" in messages:
            fixture.follow_up_steps += 1
            assert U1 in messages and U2 in messages and names == sorted(NAMES)
            if fixture.follow_up_steps == 1:
                return self.send(response_stream(5, body["model"]), mime="text/event-stream")
            last = body["messages"][-1]["content"][0]
            assert fixture.follow_up_steps == 2 and last["tool_use_id"] == "call_5"
            assert not last.get("is_error") and U2 in encode(last)
            return self.send(response_stream(0, body["model"]), mime="text/event-stream")
        if "CANCEL_FIXTURE" in messages:
            assert not names and U1 not in messages and U2 not in messages
            fixture.waiting.set()
            fixture.release.wait(12)
            return
        fixture.steps += 1
        n = fixture.steps
        assert n <= 4 and names == sorted(NAMES)
        assert U1 in messages and (U2 in messages) == (n >= 3)
        assert "分子分母" in encode(body["system"])
        if n > 1:
            last = body["messages"][-1]["content"][0]
            assert last["type"] == "tool_result" and last["tool_use_id"] == f"call_{n - 1}"
            assert bool(last.get("is_error")) == (n == 2)
            assert ("OUT_OF_SCOPE", U2, "18 ÷ 24 = 75.0%")[n - 2] in encode(last)
        if n == 4:
            fixture.final_step.set()
            assert fixture.release.wait(10)
        self.send(response_stream(n, body["model"]), mime="text/event-stream")


class Client:
    def __init__(self):
        self.output = {}

    def on_connect(self, conn):
        pass

    async def session_update(self, session_id, update, **kwargs):
        if isinstance(update, AgentMessageChunk) and isinstance(update.content, TextContentBlock):
            self.output.setdefault(session_id, []).append(update.content.text)

    async def request_permission(self, **kwargs):
        return RequestPermissionResponse(outcome=DeniedOutcome())


async def examine(executable, root, fixture, payload, summary, resume_with):
    env = dict(
        HOME=str(root), PATH=os.environ["PATH"], LANG="en_US.UTF-8",
        DSH_HOME=str(root / "dsh"), DSH_PERMISSION_MODE="read-only", DSH_TELEMETRY_DISABLED="1",
        DEEPSEEK_API_KEY=fixture.api_key, DEEPSEEK_BASE_URL=fixture.url + "/v1",
        NODE_OPTIONS="--import=" + Path(__file__).with_name("loopback.mjs").resolve().as_uri(),
    )
    args, metadata = profile(executable, root, env, payload["messages"][0]["content"])
    summary.update(metadata)
    first = json.loads(payload["messages"][1]["content"])["units"][0]
    prompt = "请通过工具读取 U2，并用比例复算工具核对 U1，返回 JSON。" + encode({"units": [first]})

    def connection(client):
        return acp.spawn_agent_process(client, executable, *args, cwd=root, env=env)

    def tools():
        header = HttpHeader(name="Authorization", value="Bearer " + fixture.grant)
        return [HttpMcpServer(name="papercheck", url=fixture.url + "/mcp", headers=[header])]

    client = Client()
    async with connection(client) as (conn, _):
        init = await conn.initialize(protocol_version=1)
        assert init.protocol_version == 1 and init.agent_capabilities.mcp_capabilities.http
        primary = (await conn.new_session(cwd=str(root), mcp_servers=tools())).session_id
        other = (await conn.new_session(cwd=str(root), mcp_servers=[])).session_id
        stalled = asyncio.create_task(conn.prompt(
            session_id=other, prompt=[TextContentBlock(text="CANCEL_FIXTURE")]))
        assert await asyncio.to_thread(fixture.waiting.wait, 6), fixture.errors
        running = asyncio.create_task(conn.prompt(
            session_id=primary, prompt=[TextContentBlock(text=prompt)]))
        assert await asyncio.to_thread(fixture.final_step.wait, 8), fixture.errors
        await conn.cancel(session_id=other)
        assert (await asyncio.wait_for(stalled, 4)).stop_reason == "cancelled"
        await conn.close_session(session_id=other)
        assert not running.done() and not client.output.get(other)
        fixture.release.set()
        assert (await running).stop_reason == "end_turn"
        await conn.close_session(session_id=primary)
        result = "".join(client.output[primary])
    # Clean process, fresh MCP credential, same disposable workspace and DSH home.
    if resume_with:
        executable = resume_with
        args, metadata = profile(executable, root, env, payload["messages"][0]["content"])
    summary["resumedWith"] = metadata["dsh"]
    fixture.grant = secrets.token_hex(24)
    fresh = Client()
    async with connection(fresh) as (conn, _):
        await conn.initialize(protocol_version=1)
        await conn.resume_session(session_id=primary, cwd=str(root), mcp_servers=tools())
        assert not fresh.output
        follow_up = await conn.prompt(session_id=primary, prompt=[TextContentBlock(text="RESTORE_TEST")])
        assert follow_up.stop_reason == "end_turn" and fresh.output[primary] == ["OK"]
        await conn.close_session(session_id=primary)
        fixture.offer_control = True
        fixture.grant = secrets.token_hex(24)
        test = (await conn.new_session(cwd=str(root), mcp_servers=tools())).session_id
        await conn.prompt(session_id=test, prompt=[TextContentBlock(text="TOOL_FILTER_TEST")])
        await conn.close_session(session_id=test)
    assert not fixture.errors, fixture.errors
    assert fixture.calls == PLAN + [FOLLOW_UP] and fixture.tool_lists == 3
    assert (fixture.steps, fixture.follow_up_steps) == (4, 2)
    assert fixture.control_names is not None
    logs = (root / "dsh" / "sessions").rglob("*.jsonl")
    assert any(U2.encode() in f.read_bytes() for f in logs), "Expected retained evidence"
    summary.update(mockModel=MODEL, mainModelRequests=fixture.steps,
                   visibleTools=len(NAMES), successfulTools=2, deniedScope=1,
                   followUpModelRequests=fixture.follow_up_steps, rereadWithNewGrant=True,
                   otherSession="cancelled", otherSessionTools=0, reopenedInFreshProcess=True,
                   evidenceInTemporaryLog=True, controlTools=fixture.control_names,
                   extraToolFiltered=fixture.control_names == sorted(NAMES))
    return result


def verify(executable, resume_with):
    doc = DocumentText([TextUnit(f"text-{i}", i, 1, 1, "paragraph", text)
                        for i, text in enumerate([U1, U2], 1)], 2)
    batch = next(_batches(doc))
    summary = {}

    class TestGateway:
        def complete(self, model, payload):
            LocalToolPermissionBroker.check_inference(payload)
            return {"content": asyncio.run(asyncio.wait_for(
                examine(executable, root, fixture, payload, summary, resume_with), 55))}

    with tempfile.TemporaryDirectory(prefix="papercheck-acp-") as tmp, Fixture(batch) as fixture:
        root = Path(tmp).resolve()
        thread = threading.Thread(target=fixture.serve_forever, daemon=True)
        thread.start()
        errors = []

        def worker(job):
            try:
                return _check_batch(job, TestGateway(), "fixture")
            except Exception as exc:
                errors.append(exc)
                raise

        try:
            task = dict(projectId="demo", taskId="audit", documentVersion="v1", coverage={})
            job = Assignment(1, 1, 2, (batch, {}), fingerprint([_instructions(batch, {}), U1, U2]))
            dispatcher = ChapterReview(task, root, lambda *args: None)
            answer, = dispatcher.execute("semantic", [job], worker, call_limit=1)
            if errors:
                raise errors[0]
            assert answer["status"] == "completed" and answer["calls"] == 1
            counts = answer["candidateReview"]
            assert (counts["returned"], counts["admitted"], counts["rejected"]) == (2, 1, 1)
            assert counts["exclusions"][0]["code"] == "quote"
            item, = answer["findings"]
            assert item["source"]["page"] == 1 and item["related"][0]["page"] == 2
            replay = ChapterReview(task, root, lambda *args: None)

            def unexpected(_):
                raise AssertionError("Unexpected resubmit")

            cached, = replay.execute("semantic", [job], unexpected, call_limit=1)
            assert cached == answer and task["coverage"]["chapterReview"]["semantic"]["reused"] == 1
            summary.update(pythonBatchCalls=answer["calls"], admitted=counts["admitted"],
                           rejectedQuote=counts["rejected"], reusedReceipt=True)
        finally:
            fixture.release.set()
            fixture.shutdown()
            thread.join()
    return summary


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dsh", nargs="+", type=Path, help="Local dsh executable(s) to compare")
    parser.add_argument("--resume-with", type=Path, help="Use another local dsh for the second process")
    options = parser.parse_args()
    resume_with = str(options.resume_with.resolve(strict=True)) if options.resume_with else None
    failures = []
    for path in options.dsh:
        report = verify(str(path.resolve(strict=True)), resume_with)
        print(encode(report), flush=True)
        if not report["extraToolFiltered"]:
            failures.append(report["resumedWith"])
    if failures:
        raise SystemExit("Tool allowlist failed for " + ", ".join(failures))
