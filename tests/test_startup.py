"""服务启动、暂停续跑及重启恢复的回归测试。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app import main
from app.collector.parsers import ParsedDocument
from app.config import Settings, _local_ipv4_addresses
from app.logging_config import daily_log_path
from app.main import _display_hosts, format_startup_banner
from app.schemas.documents import TaskSnapshot
from app.schemas.file import UploadedDocument
from app.service.task_service import TaskError, TaskService
from tests.conftest import MANIFEST_PAGE, MASTER_PAGE, make_service, write_pdf
from tests.fake_gateway import FakeModelGateway


def test_startup_banner_lists_addresses_and_logs(tmp_path: Path) -> None:
    settings = Settings(
        app_host="0.0.0.0",
        app_port=8010,
        log_dir=tmp_path / "logs",
        data_root=tmp_path / "data",
    )

    banner = format_startup_banner(settings)

    assert "http://127.0.0.1:8010/" in banner
    assert "http://127.0.0.1:8010/docs" in banner
    assert "http://127.0.0.1:8010/health" in banner
    # 日志文件名带日期：系统日志那一行指向当天文件，不再是无日期的 app.log
    assert str(daily_log_path(tmp_path / "logs").resolve()) in banner
    log_line = next(line for line in banner.splitlines() if "系统日志：" in line)
    assert log_line.rstrip().endswith(daily_log_path(tmp_path / "logs").name)
    assert "app.log.YYYY-MM-DD" in banner
    # 模型模式不再展示在终端横幅里（改由启动日志记录）
    assert "模型模式" not in banner
    # 绑 0.0.0.0 时，除回环地址外还给出局域网地址（本机取不到网卡 IP 时跳过）
    if _local_ipv4_addresses():
        assert "局域网访问：" in banner


def test_display_hosts_include_loopback_and_lan() -> None:
    hosts = _display_hosts("0.0.0.0")

    assert hosts[0] == "127.0.0.1"
    assert hosts == _display_hosts("::")
    # 绑具体地址时原样展示
    assert _display_hosts("192.168.1.10") == ["192.168.1.10"]


def test_app_import_does_not_load_openai_sdk() -> None:
    code = "import sys, app.main; print('langchain_openai' in sys.modules)"
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "False", "langchain_openai 应在真正调用模型时才导入"


def _create(service: TaskService, pdf: Path) -> str:
    return service.create_task(
        UploadedDocument(filename=pdf.name, content=pdf.read_bytes())
    ).task_id


async def _wait_for_status(
    service: TaskService, task_id: str, *statuses: str
) -> TaskSnapshot:
    async with asyncio.timeout(8):
        while (snapshot := service.get_snapshot(task_id)).status not in statuses:
            await asyncio.sleep(0.02)
    return snapshot


class _BlockedVision(FakeModelGateway):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.entered = asyncio.Event()
        self.calls = 0

    async def complete_vision(self, *args: Any, **kwargs: Any) -> str:
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            await asyncio.Event().wait()
        return ""


@pytest.mark.parametrize("before_start", [True, False])
async def test_immediate_resume_starts_once(
    settings: Settings, tmp_path: Path, before_start: bool
) -> None:
    gateway = _BlockedVision(settings)
    if before_start:
        gateway.calls = 1
    service = TaskService(settings, gateway=gateway)
    task_id = _create(service, write_pdf(tmp_path / "master.pdf", [MASTER_PAGE]))
    service.start(task_id)
    if not before_start:
        await asyncio.wait_for(gateway.entered.wait(), 5)

    assert service.pause_task(task_id).status == "paused"
    assert service.resume_task(task_id).status == "queued"
    service.resume_task(task_id)

    done = await _wait_for_status(service, task_id, "succeeded", "failed", "cancelled")
    assert done.status == "succeeded"
    assert gateway.calls == 2


@pytest.mark.parametrize("cancel_after_resume", [False, True])
async def test_resume_waits_for_render_thread(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_after_resume: bool
) -> None:
    service = make_service(settings)
    parser = service.pipeline.registry.get(".pdf")
    parse = parser.parse
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def blocked_parse(source: Path, out_dir: Path, settings: Settings) -> ParsedDocument:
        calls.append(release.is_set())
        entered.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test did not release parser")
        return parse(source, out_dir, settings)

    monkeypatch.setattr(parser, "parse", blocked_parse)
    task_id = _create(service, write_pdf(tmp_path / "master.pdf", [MASTER_PAGE]))
    service.start(task_id)
    try:
        assert await asyncio.to_thread(entered.wait, 4)
        service.pause_task(task_id)
        service.resume_task(task_id)
        await asyncio.sleep(0.1)
        assert calls == [False]
        assert service.get_snapshot(task_id).status == "queued"
        if cancel_after_resume:
            service.cancel_task(task_id)
    finally:
        release.set()
    if cancel_after_resume:
        await service.shutdown()
        assert service.get_snapshot(task_id).status == "cancelled"
        assert calls == [False]
    else:
        done = await _wait_for_status(service, task_id, "succeeded", "failed", "cancelled")
        assert done.status == "succeeded"
        assert calls == [False, True]


async def test_startup_recovers_live_tasks_and_preserves_user_actions(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = write_pdf(tmp_path / "master.pdf", [MASTER_PAGE])
    gateway = _BlockedVision(settings)
    original = TaskService(settings, gateway=gateway)
    running = _create(original, pdf)
    original.start(running)
    await asyncio.wait_for(gateway.entered.wait(), 5)
    await original.shutdown()
    assert original.get_snapshot(running).status == "running"
    assert original.store.document_path(running).is_file()

    queued = _create(original, pdf)
    paused = _create(original, pdf)
    original.pause_task(paused)
    cancelled = _create(original, pdf)
    original.cancel_task(cancelled)
    missing = _create(original, pdf)
    original.source_document(missing)[0].unlink()
    expired = _create(original, pdf)
    old = time.time() - 25 * 3600
    os.utime(original.store.task_dir(expired), (old, old))

    recovered = make_service(settings)
    monkeypatch.setattr(main, "get_task_service", lambda: recovered)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "configure_logging", lambda _: None)
    monkeypatch.setattr(main, "_echo", lambda _: None)
    async with main.lifespan(None):
        for task_id in (running, queued):
            snapshot = await _wait_for_status(recovered, task_id, "succeeded", "failed")
            assert snapshot.status == "succeeded"
        assert len([
            event for event in recovered.read_events(running)
            if event.step == "解析文档" and event.phase == "started"
        ]) == 1
        assert recovered.get_snapshot(paused).status == "paused"
        assert recovered.get_snapshot(cancelled).status == "cancelled"
        assert recovered.get_snapshot(missing).error.code == "SOURCE_FILE_NOT_FOUND"
        assert not (recovered.store.root / "tasks" / expired).exists()


async def test_startup_finalizes_durable_result(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = make_service(settings)
    task_id = _create(original, write_pdf(tmp_path / "master.pdf", [MASTER_PAGE]))
    original.start(task_id)
    await _wait_for_status(original, task_id, "succeeded")
    result = original.get_result(task_id)
    status = original._read_status(task_id)
    status.update(status="running", finished_at=None, progress=95)
    original._write_status(task_id, status)
    recovered = make_service(settings)

    def unexpected_start(task_id: str) -> None:
        pytest.fail("已有完整结果，不能重复运行任务")

    monkeypatch.setattr(recovered, "start", unexpected_start)
    await recovered.recover_interrupted_tasks()

    snapshot = recovered.get_snapshot(task_id)
    assert snapshot.status == "succeeded"
    assert snapshot.finished_at == datetime.fromisoformat(result["finished_at"])
    assert snapshot.result_available
    assert recovered.get_result(task_id) == result


async def test_old_truncated_checkpoint_cannot_resume_as_success(
    settings: Settings, tmp_path: Path
) -> None:
    service = make_service(settings)
    task_id = _create(service, write_pdf(tmp_path / "master.pdf", [MASTER_PAGE]))
    service.store.write_json_atomic(
        service.store.document_path(task_id),
        {"warnings": ["master.pdf：文件共 31 页，仅解析前 30 页"]},
    )
    await service.recover_interrupted_tasks()
    failed = await _wait_for_status(service, task_id, "succeeded", "failed")
    assert failed.status == "failed"
    assert failed.error.code == "PAGE_LIMIT_EXCEEDED"
    with pytest.raises(TaskError, match="页数限制"):
        service.get_result(task_id)



async def test_startup_reextracts_legacy_unverified_empty_manifest(
    settings: Settings, tmp_path: Path
) -> None:
    service = make_service(settings)
    pdf = write_pdf(tmp_path / "manifest.pdf", [MASTER_PAGE, MANIFEST_PAGE])
    task_id = _create(service, pdf)
    service.start(task_id)
    await _wait_for_status(service, task_id, "succeeded")
    result = service.get_result(task_id)
    result.update(house_bills=[], summary={})
    service.store.write_json_atomic(service.store.result_path(task_id), result)
    service.store.write_json_atomic(
        service.store.documents_path(task_id),
        {"house_bills": [], "manifest": {"entries": []}, "warnings": []},
    )
    status = service._read_status(task_id)
    status.update(status="running", finished_at=None, progress=95)
    service._write_status(task_id, status)

    recovered = make_service(settings)
    await recovered.recover_interrupted_tasks()
    assert not recovered.get_snapshot(task_id).result_available
    with pytest.raises(TaskError) as caught:
        recovered.get_result(task_id)
    assert caught.value.code == "RESULT_NOT_READY"

    snapshot = await _wait_for_status(recovered, task_id, "succeeded", "failed")
    assert snapshot.status == "succeeded"
    assert snapshot.house_bill_count == 3
    assert snapshot.manifest_entry_count == 3
