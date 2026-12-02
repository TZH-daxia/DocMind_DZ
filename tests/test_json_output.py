"""JSON 模式、结构校验以及主备模型重试。"""

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.agent import model_call
from app.agent.gateway import ModelGateway
from app.agent.output_validation import (
    validate_classification,
    validate_house,
    validate_manifest,
)


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.bindings = []

    def bind(self, **kwargs):
        self.bindings.append(kwargs)
        return self

    async def ainvoke(self, messages):
        return self.responses.pop(0)


def response(content, finish_reason="stop"):
    return SimpleNamespace(content=content, response_metadata={"finish_reason": finish_reason})


def gateway_for(clients, retries=1):
    settings = SimpleNamespace(
        model_max_concurrency=2,
        model_circuit_failures=3,
        model_circuit_cooldown_seconds=90,
        model_timeout_seconds=5,
        model_call_retries=retries,
    )
    providers = [SimpleNamespace(name=name) for name in clients]
    gateway = ModelGateway(settings, providers=providers)
    gateway._client = lambda provider, *, vision: clients[provider.name]
    return gateway


async def test_invalid_json_and_structure_retry_then_fail_over(monkeypatch):
    monkeypatch.setattr(model_call, "RETRY_BACKOFF_SECONDS", 0)
    main = FakeClient([response("{broken"), response('{"fields": []}')])
    backup = FakeClient([response('{"fields": {"hawb": "H123"}, "confidence": 0.9}')])
    gateway = gateway_for({"primary": main, "fallback": backup})

    result = await gateway.complete_json("分单", "输出 JSON", "抽取", validate_house)

    assert result["fields"]["hawb"] == "H123"
    assert main.bindings == [{"response_format": {"type": "json_object"}}] * 2
    assert backup.bindings == [{"response_format": {"type": "json_object"}}]


async def test_truncated_response_is_retried(monkeypatch):
    monkeypatch.setattr(model_call, "RETRY_BACKOFF_SECONDS", 0)
    client = FakeClient([
        response('{"fields":{"hawb":"wrong"}}', "length"),
        response('{"fields":{"hawb":"right"}}'),
    ])
    gateway = gateway_for({"primary": client})
    result = await gateway.complete_json("分单", "JSON", "抽取", validate_house)
    assert result["fields"]["hawb"] == "right"


def test_validation_accepts_legacy_and_object_shapes():
    page = {"page": 3, "kind": "house_bill"}
    assert validate_classification(json.dumps({"pages": [page]}), {3}) == [page]
    assert validate_classification(json.dumps([page]), {3}) == [page]
    assert validate_manifest('[{"hawb_no":"H123"}]')["entries"][0]["hawb_no"] == "H123"
    assert validate_house('{"hawb":"H123"}')["hawb"] == "H123"
    assert validate_house('{"fields":{"hawb":"H123"},"evidence":{"hawb":"H123"}}')


async def test_plain_text_call_does_not_enable_json_mode():
    client = FakeClient([response("普通转写文本")])
    gateway = gateway_for({"primary": client})
    assert await gateway.complete("转写", "转写原文", "读取") == "普通转写文本"
    assert client.bindings == []


def test_validation_rejects_missing_pages_and_invalid_fields():
    with pytest.raises(ValueError, match="页号"):
        validate_classification('{"pages":[{"page":1,"kind":"other"}]}', {1, 2})
    with pytest.raises(ValidationError):
        validate_manifest('{"entries":[{"fields": []}]}')
    with pytest.raises(ValidationError):
        validate_house('{"fields":{"hawb":"H1"},"confidence":2}')
