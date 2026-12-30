"""Temporary, keyless AI selection used explicitly by snapshot/reading integration tests."""
from contextlib import contextmanager
from unittest.mock import patch

from chat_review_fixture import profile, read_packet, reply
from server import adapters


def claim(target, source, *, category="原文核对", reason="请核对合成样稿中所引位置。", related=()):
    return {"targetId":target, "source":source, "category":category, "reason":reason,
            "related":list(related), "severity":"Error", "minTier":"relaxed"}


def completion(answers=None, calls=None):
    def complete(gateway, identifier, payload):
        packet = read_packet(payload)
        if calls is not None:
            calls.append(packet)
        findings = list(answers(packet)) if answers else []
        return reply(packet, findings=findings, issues=[f["targetId"] for f in findings])
    return complete


@contextmanager
def review_model(answers=None, calls=None):
    identifier = profile()
    try:
        with patch.object(adapters.LocalModelGateway, "complete", completion(answers, calls)):
            yield identifier
    finally:
        adapters._forget_profile(identifier)


def paragraph_opinion(quote):
    """Script exactly one explicit response to one named synthetic paragraph."""
    def answers(packet):
        if not quote or packet["targets"][0]["kind"] != "main":
            return
        for unit in packet["units"]:
            if quote in unit["text"]:
                yield claim(unit["id"], {"id":unit["id"], "quote":quote})
                return
    return answers
