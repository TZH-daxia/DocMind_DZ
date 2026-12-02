"""统一的模型调用出口。

业务层只调用 `complete` / `complete_vision`，不关心 provider、重试、并发闸门。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
from collections.abc import Callable
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from app.agent.circuit import CircuitBreaker
from app.agent.model_call import ProviderCall, call_with_failover
from app.agent.providers import ModelProvider, build_providers
from app.config import Settings
from app.service.gates import ConcurrencyGates

logger = logging.getLogger(__name__)


class ModelGateway:
    def __init__(
        self,
        settings: Settings,
        providers: list[ModelProvider] | None = None,
        gates: ConcurrencyGates | None = None,
    ) -> None:
        self.settings = settings
        self.providers = providers or build_providers(settings)
        self._semaphore = asyncio.Semaphore(settings.model_max_concurrency)
        # 与任务/Office 共用一套闸门时，排队人数才能被统一观测；否则退回私有信号量
        self.gates = gates
        self._circuit = CircuitBreaker(
            fail_threshold=settings.model_circuit_failures,
            cooldown_seconds=settings.model_circuit_cooldown_seconds,
        )
        self._clients: dict[tuple[str, bool], object] = {}

    def _client(self, provider: ModelProvider, *, vision: bool):
        key = (provider.name, vision)
        if key not in self._clients:
            self._clients[key] = provider.build_chat_model(vision=vision)
        return self._clients[key]

    async def complete(self, label: str, system_prompt: str, human_prompt: str) -> str:
        messages = [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
        return await self._run(label, messages, vision=False)

    async def complete_json(
        self, label: str, system_prompt: str, human_prompt: str,
        validate: Callable[[str], Any],
    ) -> Any:
        """JSON 解析与校验放入 provider 重试链，失败可切换备用模型。"""
        messages = [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
        return await self._run(label, messages, vision=False, validate=validate)

    async def complete_vision(
        self,
        label: str,
        system_prompt: str,
        human_prompt: str,
        image_paths: list[str | Path] | None = None,
        *,
        image_bytes: list[bytes] | None = None,
    ) -> str:
        content: list[dict[str, object]] = [{"type": "text", "text": human_prompt}]
        for path in image_paths or []:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": _image_data_url(Path(path))},
                }
            )
        # 局部切图只在内存里转 base64，不落盘到任务目录
        for payload in image_bytes or []:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": _bytes_data_url(payload)},
                }
            )
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=content),  # type: ignore[arg-type]
        ]
        return await self._run(
            label, messages, vision=True, timeout=self.settings.model_vision_timeout_seconds
        )

    async def _run(
        self,
        label: str,
        messages: list[SystemMessage | HumanMessage],
        *,
        vision: bool,
        timeout: float | None = None,
        validate: Callable[[str], Any] | None = None,
    ) -> Any:
        timeout_seconds = timeout or self.settings.model_timeout_seconds

        def make_call(provider: ModelProvider) -> ProviderCall:
            async def factory() -> Any:
                model = self._client(provider, vision=vision)
                if validate is not None:
                    model = model.bind(response_format={"type": "json_object"})
                response = await model.ainvoke(messages)
                if (response.response_metadata or {}).get("finish_reason") == "length":
                    raise ValueError("模型输出因长度限制被截断")
                text = _content_to_text(response.content)
                return validate(text) if validate is not None else text

            return ProviderCall(
                provider=provider.name,
                label=f"{label}[{provider.name}]",
                factory=factory,
                timeout_seconds=timeout_seconds,
                retries=self.settings.model_call_retries,
                # 闸门交给 model_call：排队时间不计入超时，退避等待时释放槽位
                guard=lambda: self._model_gate(),
            )

        calls = [make_call(provider) for provider in self.providers]
        return await call_with_failover(
            label,
            calls,
            should_retry=(lambda text: not str(text or "").strip()) if validate is None else None,
            circuit=self._circuit,
        )

    def _model_gate(self):
        if self.gates is not None:
            return self.gates.acquire("model", self.settings.model_max_concurrency)
        return self._semaphore


def _content_to_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
        return "".join(parts)
    return str(content)


def _image_data_url(path: Path) -> str:
    mime, _ = mimetypes.guess_type(path.name)
    mime = mime or "image/png"
    return _bytes_data_url(path.read_bytes(), mime)


def _bytes_data_url(content: bytes, mime: str = "image/png") -> str:
    encoded = base64.b64encode(content).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def build_gateway(settings: Settings, gates: ConcurrencyGates | None = None):
    """按配置构造真实模型网关。"""

    return ModelGateway(settings, gates=gates)
