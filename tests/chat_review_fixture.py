"""Shared in-memory model replies for 3033 review and notification regressions."""
from __future__ import annotations

from dataclasses import replace
import json

from server import adapters


def profile(url="http://localhost:45111/v1", name="offline"):
    identifier = adapters.register_session_model(url, name, "")
    adapters._activate_profile(identifier, replace(adapters._resolve(identifier), verified=True))
    return identifier


def read_packet(payload, *, submitted=True):
    adapters.LocalToolPermissionBroker.check_inference(payload)
    pinned = adapters._FULL_REQUEST.get()
    if submitted and pinned:
        pinned[2]()
    return json.loads(payload["messages"][-1]["content"])


def answer(packet, *, issues=(), uncertain=(), omitted=(), findings=(), keep=True):
    """A complete synthetic review explicitly retains prior opinions unless scripted otherwise."""
    texts = {u["id"]: u["text"] for u in packet["units"]}
    decisions = ({"keepIds": [r["id"] for r in packet["priorFindings"]]}
                 if keep and packet.get("finalSynthesis") and packet.get("priorFindings") else {})
    return {"batch":packet["batch"],"findings":list(findings), **decisions, "receipts":[
        {"id":row["id"],"verdict":"issue" if row["id"] in issues else
         "uncertain" if row["id"] in uncertain else "clear",
         "quotes":{k:texts[k] for k in row["refs"]}}
        for row in packet["targets"] if row["id"] not in omitted]}


def reply(packet, **options):
    return {"content":json.dumps(answer(packet, **options), ensure_ascii=False)}


def clear(gateway, config, payload):
    return reply(read_packet(payload))


def case_profile(case):
    """Bind just this unittest case to its own verified, keyless synthetic selection."""
    if not hasattr(case, "_chat_model"):
        case._chat_model = profile()
        case.addCleanup(adapters._forget_profile, case._chat_model)
    return case._chat_model


def issue(category, source, *related, severity="Warning", tier="standard", reason="核对合成记录。", **extra):
    """Declare a specific model opinion independently of the inspected prose."""
    return dict(category=category, severity=severity, minTier=tier, reason=reason,
                source=source, related=related, **extra)


def quoted(spec, rows):
    """A fixture may identify a table cell by a distinct row excerpt and physical column."""
    text, quote, column = spec if isinstance(spec,tuple) else (spec,spec,None)
    matches = [r["id"] for r in rows if text in r["text"]]
    assert len(matches) == 1, (spec, matches)
    return {"id":matches[0], "quote":quote, **({"column":column} if column else {})}


def scripted(packet, declarations):
    rows = []
    for row in declarations:
        source = quoted(row["source"],packet["units"])
        target = next(t for t in packet["targets"] if source["id"] in t["refs"])
        related = [quoted(spec,[*packet["units"],*packet["context"]]) for spec in row["related"]]
        rows.append({**row,"targetId":target["id"],"source":source,"related":related})
    return reply(packet,findings=rows,issues=[row["targetId"] for row in rows])


def exercise(tmp_path,path,declarations=(), *, project="trial"):
    """Run a real local authorization, parse, request, save and read cycle for a small synthetic document."""
    from unittest.mock import patch
    from server.orchestrator import Orchestrator
    from server.snapshot import SnapshotService
    from server.store import Store
    from server.results import ResultService
    store = Store(tmp_path / "local")
    service = SnapshotService(store)
    if not store.resolve_project_dir(project):
        service.create_project(project)
    identifier = profile()
    packets = []
    try:
        draft,_ = service.create_review(project,"case-" + str(len(store.load_tasks(project))),str(path),identifier)
        def complete(gateway,config,payload):
            assert config==identifier
            packet = read_packet(payload)
            packets.append(packet)
            if packet["targets"][0]["kind"] == "main" and declarations:
                return scripted(packet,declarations)
            return reply(packet)
        with patch.object(adapters.LocalModelGateway,"complete",complete):
            task = Orchestrator(store).start_review(project,draft["taskId"])
        assert task["status"] in ("completed","partial"),task.get("failureReason")
        result = ResultService(store).reload(project,task["resultId"])
        assert result["reviewMode"]=="ai-only"
        assert result["findingsCount"] == len(declarations), result.get("coverage",{}).get("modelReview")
        assert all(f["direction"]=="semantic" for f in result["findings"])
        return store,task,packets
    finally:
        adapters._forget_profile(identifier)


def decision(texts, declarations=(), *, section=None):
    """Check model-grade and source preservation on short synthetic text-only batches."""
    from server.ai import build_units, semantic
    doc = build_units([{"text":text,"page":n,"section":section} for n,text in enumerate(texts,1)])
    data = {f"U{n}":(u,u.text) for n,u in enumerate(doc.units,1)}
    packet = {"units":[{"id":k,"text":v[1]} for k,v in data.items()], "batch":"qa", "context":[],
              "targets":[{"id":k,"refs":[k]} for k in data]}
    raw = json.loads(scripted(packet,declarations)["content"])
    verified = semantic.verify_candidates(raw["findings"],data,{})
    assert len(verified["findings"]) == len(declarations), verified["candidates"]
    return verified["findings"]
