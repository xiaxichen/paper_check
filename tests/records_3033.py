"""Explicit keyless fixtures for history, export, trash and material permission tests.

Tests opt in per fixture; no product code or default gateway is changed.
"""
import json
from server import adapters
from chat_review_fixture import read_packet, reply


def configure(patch, callback=None):
    patch.setenv("PAPERCHECK_BASE_URL","http://127.0.0.1:51504/v1")
    patch.setenv("PAPERCHECK_MODEL","fixture-3033")
    patch.delenv("PAPERCHECK_API_KEY",raising=False)
    patch.setattr(adapters.LocalModelGateway, "complete", callback or complete)


def complete(gateway, config, payload):
    return result(read_packet(payload))


def result(body):
    if body.get("task")=="compare_reports":
        sides=[k for k in body if k in ("L","R") or k.startswith("D")]
        def sample(side,token):
            part=next((r for r in body[side] if token in r["text"]),None)
            if part:
                return {"id":part["id"],"quote":part["text"]}
        items=[]
        for label in ("入组", "完成研究"):
            pair=[sample(side,label) for side in sides]
            pair=[r for r in pair if r]
            if len(pair)>=2:
                # Only the fixed, synthetic examples below have expected model answers.
                flag=any(any(a in p["quote"] for p in pair) and any(b in p["quote"] for p in pair)
                         for a,b in (("118","108"),("118","109"),("105","100")))
                items.append(dict(kind="findings" if flag else "agreements",category=label+"人数",
                                  severity="Error",minTier="standard",
                                  reason="本轮各稿"+label+"记录"+("有差异。" if flag else "相符。"),evidence=pair))
        return {"content": json.dumps(dict(batch=body["batch"],checked=[sample(side,"") for side in sides],
                                          outcome="checked", items=items),ensure_ascii=False)}
    if body['targets'][0]['kind']=='relation':
        for row in body['units']:
            if "CL-101" not in row["text"]:
                continue
            value=row.get("cellQuotes",{}).get("2")
            main=next((u for u in body["context"] if "本研究共纳入" in u["text"]),None)
            target=next((t for t in body["targets"] if row["id"] in t["refs"]),None)
            if value in ("108","109") and main and target:
                return reply(body,issues=[target["id"]],findings=[{
                    "targetId":target["id"],"category":"前后矛盾","minTier":"standard","severity":"Error",
                    "source":{"id":main["id"],"quote":main["text"]},
                    "related":[{"id":row["id"],"column":2,"quote":value}],
                    "reason":"合成样例的受试者人数记录存在差异。"}])
    return reply(body)
