"""端到端管线（注入假网关，不调用真实模型）。"""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.schemas.file import UploadedDocument
from app.service.task_service import TaskError, TaskService
from tests.conftest import (
    MANIFEST_PAGE,
    MASTER_PAGE,
    house_page,
    make_service,
    write_pdf,
)
from tests.fake_gateway import FakeModelGateway


async def _run_task(service: TaskService, task_id: str) -> None:
    service.start(task_id)
    for _ in range(200):
        snapshot = service.get_snapshot(task_id)
        if snapshot.status in {"succeeded", "failed"}:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("任务未在预期时间内结束")


async def test_pipeline_uses_manifest_rows_as_house_bills(settings, tmp_path):
    """有舱单时以舱单为准：舱单行转换成分单，不再抽分单页、也不再做核对。"""

    pdf = write_pdf(
        tmp_path / "bundle.pdf",
        [
            MASTER_PAGE,
            house_page("HAWB0001"),
            house_page("HAWB0002"),
            MANIFEST_PAGE,
        ],
    )
    service = make_service(settings)
    snapshot = service.create_task(
        UploadedDocument(filename="bundle.pdf", content=pdf.read_bytes())
    )
    await _run_task(service, snapshot.task_id)

    snapshot = service.get_snapshot(snapshot.task_id)
    assert snapshot.status == "succeeded", snapshot.error
    result = service.get_result(snapshot.task_id)

    assert result["page_count"] == 4
    assert len(result["master_bills"]) == 1
    master = result["master_bills"][0]
    assert master["skipped"] is True
    assert master["page_indexes"] == [1]
    assert master["master_no"] == "999-12345678"

    # 结果里只有分单（舱单行转换而来）；舱单明细不再随结果返回，只留 summary 计数
    house_bills = result["house_bills"]
    assert len(house_bills) > 0
    assert all(bill["source"] == "manifest" for bill in house_bills)
    assert all(bill["page_indexes"] == [4] for bill in house_bills)
    first = house_bills[0]
    assert first["fields"]["hawb"]
    assert first["fields"]["mdg"]

    # 不再做一致性核对
    assert result["comparisons"] == []
    assert result["totals_checks"] == []
    summary = result["summary"]
    assert summary["total_house_bills"] == len(house_bills)
    assert summary["total_manifest_entries"] > 0
    assert summary["inconsistent"] == 0


async def test_pipeline_succeeds_with_master_only_file(settings, tmp_path):
    pdf = write_pdf(tmp_path / "master_only.pdf", [MASTER_PAGE])
    service = make_service(settings)
    snapshot = service.create_task(
        UploadedDocument(filename="master_only.pdf", content=pdf.read_bytes())
    )
    await _run_task(service, snapshot.task_id)

    snapshot = service.get_snapshot(snapshot.task_id)
    assert snapshot.status == "succeeded"
    result = service.get_result(snapshot.task_id)
    assert result["house_bills"] == []
    assert result["summary"]["total_manifest_entries"] == 0
    assert len(result["master_bills"]) == 1
    assert any("主单" in warning for warning in result["warnings"])


async def test_manifest_only_file_fails_without_master_number(settings, tmp_path):
    """只有舱单、且舱单里读不到主单号：任务失败（NO_MAWB）。

    需求：没有主单号就判定失败 —— 主单号是 ERP 入库的必需条件，
    与其「成功但一条都用不了」，不如直接报错让用户重新上传。
    """

    pdf = write_pdf(tmp_path / "manifest_only.pdf", [MANIFEST_PAGE])
    service = make_service(settings)
    snapshot = service.create_task(
        UploadedDocument(filename="manifest_only.pdf", content=pdf.read_bytes())
    )
    await _run_task(service, snapshot.task_id)

    snapshot = service.get_snapshot(snapshot.task_id)
    assert snapshot.status == "failed"
    assert snapshot.error is not None
    assert snapshot.error.code == "NO_MAWB"


async def test_master_and_manifest_rows_become_house_bills(settings, tmp_path):
    """主单 + 舱单：舱单行转换成分单，不做核对。"""

    pdf = write_pdf(tmp_path / "master_manifest.pdf", [MASTER_PAGE, MANIFEST_PAGE])
    service = make_service(settings)
    snapshot = service.create_task(
        UploadedDocument(filename="master_manifest.pdf", content=pdf.read_bytes())
    )
    await _run_task(service, snapshot.task_id)

    assert service.get_snapshot(snapshot.task_id).status == "succeeded"
    result = service.get_result(snapshot.task_id)
    assert len(result["house_bills"]) > 0
    assert all(bill["source"] == "manifest" for bill in result["house_bills"])
    # 结果不含舱单明细，行数只在 summary 里
    assert "manifest" not in result
    assert result["summary"]["total_manifest_entries"] > 0
    # 不做核对
    assert result["comparisons"] == []
    assert result["totals_checks"] == []
    assert result["summary"]["inconsistent"] == 0

    events = service.read_events(snapshot.task_id)
    skipped = {event.step for event in events if event.phase == "skipped"}
    started = {event.step for event in events if event.phase == "started"}
    assert "核对分单与舱单" in skipped
    assert "抽取分单或舱单字段" in started


async def test_house_only_file_skips_compare(settings, tmp_path):
    """只有分单：正常抽取，但不做一致性核对，也不该出现假差异。"""

    pdf = write_pdf(tmp_path / "house_only.pdf", [house_page("HAWB0001")])
    service = make_service(settings)
    snapshot = service.create_task(
        UploadedDocument(filename="house_only.pdf", content=pdf.read_bytes())
    )
    await _run_task(service, snapshot.task_id)

    assert service.get_snapshot(snapshot.task_id).status == "succeeded"
    result = service.get_result(snapshot.task_id)
    assert len(result["house_bills"]) == 1
    assert result["summary"]["total_manifest_entries"] == 0
    assert result["comparisons"] == []
    assert result["summary"]["inconsistent"] == 0
    assert result["summary"]["total_house_bills"] == 1


async def test_master_only_file_skips_extract_and_verify_nodes(settings, tmp_path):
    """只有主单时，图应直接跳到结果装配，不执行抽取与核对节点。"""

    pdf = write_pdf(tmp_path / "master_single.pdf", [MASTER_PAGE])
    service = make_service(settings)
    snapshot = service.create_task(
        UploadedDocument(filename="master_single.pdf", content=pdf.read_bytes())
    )
    await _run_task(service, snapshot.task_id)

    assert service.get_snapshot(snapshot.task_id).status == "succeeded"
    events = service.read_events(snapshot.task_id)
    skipped = {event.step for event in events if event.phase == "skipped"}
    started = {event.step for event in events if event.phase == "started"}
    assert skipped == {"抽取分单或舱单字段", "核对分单与舱单"}
    assert "抽取分单或舱单字段" not in started
    assert "核对分单与舱单" not in started


async def test_progress_only_moves_on_node_boundaries(settings):
    """进度按节点完成推进：节点内部的细粒度事件只进时间线，不改进度。"""

    service = make_service(settings)
    snapshot = service.create_task(
        UploadedDocument(filename="a.pdf", content=b"%PDF-1.4 progress")
    )
    task_id = snapshot.task_id

    # 节点内部事件（phase 为空）：进度不动
    await service.emit_event(task_id, "解析文档", "解析中…", 80)
    assert service.get_snapshot(task_id).progress == 0

    # 节点完成：进度推到下一个节点的入口值
    await service.emit_event(task_id, "解析文档", "解析文档完成", 25, phase="succeeded")
    assert service.get_snapshot(task_id).progress == 25

    # 后续节点内部事件仍然不动
    await service.emit_event(task_id, "图像转写", "逐页转写 3/10", 90)
    assert service.get_snapshot(task_id).progress == 25


def test_correct_emails_uses_text_layer(settings, tmp_path):
    """VLM 漏字符的邮箱按 PDF 文本层纠正；页面没有的邮箱保持原值。"""

    pdf = write_pdf(
        tmp_path / "manifest_email.pdf",
        ["SHIPPER EMAIL yejianjing@lanshenglight.com"],
    )
    service = make_service(settings)
    fields = {
        "email_fhr_hawb": "yejianjing@lanshenglght.com",  # 少一个 i
        "email_shr_hawb": "someone@other.com",  # 页面里没有
    }

    warnings = service.pipeline._correct_emails(fields, pdf, {1: 1})

    assert fields["email_fhr_hawb"] == "yejianjing@lanshenglight.com"
    assert fields["email_shr_hawb"] == "someone@other.com"
    assert warnings
    assert "发货人邮箱" in warnings[0]


def test_reject_unsupported_extension(settings):
    service = make_service(settings)
    with pytest.raises(TaskError) as excinfo:
        service.create_task(UploadedDocument(filename="a.txt", content=b"hello"))
    assert excinfo.value.code == "FILE_TYPE_NOT_SUPPORTED"


def test_reject_fake_pdf(settings):
    service = make_service(settings)
    with pytest.raises(TaskError) as excinfo:
        service.create_task(UploadedDocument(filename="a.pdf", content=b"not a pdf"))
    assert excinfo.value.code == "FILE_CONTENT_INVALID"


def test_reject_too_large(settings):
    service = make_service(settings.model_copy(update={"max_file_size_mb": 1}))
    with pytest.raises(TaskError) as excinfo:
        service.create_task(
            UploadedDocument(filename="big.pdf", content=b"%PDF" + b"0" * (2 * 1024 * 1024))
        )
    assert excinfo.value.code == "FILE_TOO_LARGE"


def test_upload_20_mb_boundary(settings):
    service = make_service(settings.model_copy(update={"max_file_size_mb": 20}))
    limit = 20 * 1024 * 1024
    content = b"%PDF" + b"0" * (limit - 4)
    service._validate_upload(UploadedDocument(filename="limit.pdf", content=content))
    with pytest.raises(TaskError) as excinfo:
        service._validate_upload(UploadedDocument(filename="large.pdf", content=content + b"0"))
    assert excinfo.value.code == "FILE_TOO_LARGE"


async def test_single_mode_merges_multiple_files_into_one_task(settings, tmp_path):
    """单票：同一主单的多个文件合成一个任务，页面按文件顺序拼接。"""

    first = write_pdf(tmp_path / "part1.pdf", [MASTER_PAGE])
    second = write_pdf(
        tmp_path / "part2.pdf", [house_page("HAWB0001"), MANIFEST_PAGE]
    )
    service = make_service(settings)
    snapshot = service.create_task(
        [
            UploadedDocument(filename="part1.pdf", content=first.read_bytes()),
            UploadedDocument(filename="part2.pdf", content=second.read_bytes()),
        ],
        mode="single",
    )
    await _run_task(service, snapshot.task_id)

    snapshot = service.get_snapshot(snapshot.task_id)
    assert snapshot.status == "succeeded", snapshot.error
    assert snapshot.mode == "single"
    assert [item["name"] for item in snapshot.files] == ["part1.pdf", "part2.pdf"]

    result = service.get_result(snapshot.task_id)
    assert result["page_count"] == 3
    assert len(result["master_bills"]) == 1
    # 有舱单时以舱单为准：分单来自舱单行（舱单明细不再随结果返回）
    assert len(result["house_bills"]) > 0
    assert result["summary"]["total_manifest_entries"] > 0
    assert all(bill["source"] == "manifest" for bill in result["house_bills"])


async def test_single_mode_fails_on_multiple_master_bills(settings, tmp_path):
    """单票：多个文件必须是同一个主单，识别出两个主单直接失败。"""

    first = write_pdf(tmp_path / "a.pdf", [MASTER_PAGE])
    second = write_pdf(
        tmp_path / "b.pdf",
        [MASTER_PAGE.replace("999-12345678", "888-12345678")],
    )
    service = make_service(settings)
    snapshot = service.create_task(
        [
            UploadedDocument(filename="a.pdf", content=first.read_bytes()),
            UploadedDocument(filename="b.pdf", content=second.read_bytes()),
        ],
        mode="single",
    )
    await _run_task(service, snapshot.task_id)

    snapshot = service.get_snapshot(snapshot.task_id)
    assert snapshot.status == "failed"
    assert snapshot.error is not None
    assert snapshot.error.code == "SINGLE_TICKET_MULTIPLE_MASTER"


async def test_single_mode_detects_master_no_in_house_page_head(settings, tmp_path):
    """第二个主单号只印在分单页页首（不形成主单段）时，也要在分类阶段拦截。"""

    # 票 A：分单页左上角印着另一个主单号，整页会被判成 house_bill
    first = write_pdf(
        tmp_path / "a.pdf",
        [house_page("HAWB0001").replace("999-12345678", "369-10799445")],
    )
    second = write_pdf(tmp_path / "b.pdf", [MASTER_PAGE])
    service = make_service(settings)
    snapshot = service.create_task(
        [
            UploadedDocument(filename="a.pdf", content=first.read_bytes()),
            UploadedDocument(filename="b.pdf", content=second.read_bytes()),
        ],
        mode="single",
    )
    await _run_task(service, snapshot.task_id)

    snapshot = service.get_snapshot(snapshot.task_id)
    assert snapshot.status == "failed"
    assert snapshot.error is not None
    assert snapshot.error.code == "SINGLE_TICKET_MULTIPLE_MASTER"
    assert "369-10799445" in snapshot.error.message
    assert "999-12345678" in snapshot.error.message


def test_batch_mode_accepts_single_file_only(settings, tmp_path):
    """批量：一个文件一个任务，因此接口层拒绝一次传多个文件。"""

    pdf = write_pdf(tmp_path / "a.pdf", [MASTER_PAGE])
    service = make_service(settings)
    with pytest.raises(TaskError) as excinfo:
        service.create_task(
            [
                UploadedDocument(filename="a.pdf", content=pdf.read_bytes()),
                UploadedDocument(filename="b.pdf", content=pdf.read_bytes()),
            ],
            mode="batch",
        )
    assert excinfo.value.code == "BATCH_MODE_SINGLE_FILE"

def test_canonical_master_no_ignores_forwarder_numbers():
    """单票多主单判定只认 3 位航司代码 + 8 位序号，分单号不参与。"""

    from app.service.pipeline import _canonical_master_no

    assert _canonical_master_no("41652342905") == "416-52342905"
    assert _canonical_master_no("416-52342905") == "416-52342905"
    assert _canonical_master_no("SZA26100005") is None
    assert _canonical_master_no("") is None
    assert _canonical_master_no(None) is None


def test_degenerate_transcription_is_detected():
    """视觉转写读成一堆空单元格时要能被识别出来（回退文本层）。"""

    from app.service.pipeline import _is_degenerate_transcription

    broken = "416 | PVG | 52342905 " + "| " * 400
    assert _is_degenerate_transcription(broken) is True

    normal = (
        "CARGO MANIFEST\n"
        "HAWB NO. | ORIGIN | DEST | FLIGHT | PCS | G.W.\n"
        "WPL26100101 | PVG | DFW | K4917 | 45 | 6687\n"
        "REFRIGERANT PUMP\n"
    )
    assert _is_degenerate_transcription(normal) is False


class _ManifestGateway(FakeModelGateway):
    def __init__(
        self, settings: Settings, response: str, review: dict[str, Any] | None
    ) -> None:
        super().__init__(settings)
        self.response = response
        self.review = review
        self.calls = []

    async def complete(self, label: str, system_prompt: str, human_prompt: str) -> str:
        self.calls.append(label)
        if label == "舱单表格抽取":
            return self.response
        if label == "舱单空结果复核":
            return json.dumps(self.review)
        return await super().complete(label, system_prompt, human_prompt)


@pytest.mark.parametrize(
    ("response", "review_status", "quote", "error"),
    [
        ("invalid json", "no_details", None, "MANIFEST_EXTRACT_FAILED"),
        ('{"entries":[]}', "has_details", None, "MANIFEST_UNCONFIRMED"),
        ('{"entries":[]}', "no_details", "TOTAL | 999", "MANIFEST_UNCONFIRMED"),
    ],
)
async def test_manifest_failure_never_publishes_empty_success(
    settings: Settings,
    tmp_path: Path,
    response: str,
    review_status: str,
    quote: str | None,
    error: str,
) -> None:
    pdf = write_pdf(tmp_path / "bundle.pdf", [
        MASTER_PAGE, house_page("TEST0001"), MANIFEST_PAGE,
    ])
    gateway = _ManifestGateway(settings, response, {
        "pages": [{"page": 3, "status": review_status, "quote": quote}],
    })
    service = TaskService(settings, gateway=gateway)
    upload = UploadedDocument(filename=pdf.name, content=pdf.read_bytes())
    task_id = service.create_task(upload).task_id
    await _run_task(service, task_id)

    snapshot = service.get_snapshot(task_id)
    assert snapshot.status == "failed"
    assert snapshot.error.code == error
    assert not service.store.documents_path(task_id).exists()
    assert "分单字段抽取" not in gateway.calls
    with pytest.raises(TaskError) as caught:
        service.get_result(task_id)
    assert caught.value.code == error


@pytest.mark.parametrize(
    ("with_master", "with_house"), [(True, False), (True, True), (False, False)]
)
async def test_confirmed_empty_manifest_uses_only_standalone_house_pages(
    settings: Settings, tmp_path: Path, with_master: bool, with_house: bool
) -> None:
    pages = [MASTER_PAGE] if with_master else []
    if with_house:
        pages.append(house_page("TEST0001"))
    pages.append(
        "CARGO MANIFEST\nMAWB NO.: 999-12345678\n"
        "HAWB NO. | ORIGIN | DEST | PCS | G.W. | CBM\nTOTAL | 42 | 2776"
    )
    pdf = write_pdf(tmp_path / "summary.pdf", pages)
    gateway = _ManifestGateway(settings, '{"entries":[]}', {
        "pages": [{"page": len(pages), "status": "no_details", "quote": "TOTAL | 42 | 2776"}],
    })
    service = TaskService(settings, gateway=gateway)
    upload = UploadedDocument(filename=pdf.name, content=pdf.read_bytes())
    task_id = service.create_task(upload).task_id
    await _run_task(service, task_id)

    snapshot = service.get_snapshot(task_id)
    assert snapshot.status == "succeeded"
    assert snapshot.house_bill_count == int(with_house)
    assert snapshot.manifest_entry_count == 0
    assert ("分单字段抽取" in gateway.calls) == with_house
    assert service.store.read_json(service.store.documents_path(task_id))["manifest_empty_verified"]
    if not with_house:
        assert snapshot.step == "已识别主单，无分单可入库"


async def test_confirmed_house_row_without_number_survives_manifest_pipeline(
    settings: Settings, tmp_path: Path
) -> None:
    pdf = write_pdf(tmp_path / "manifest.pdf", [MASTER_PAGE, MANIFEST_PAGE])
    gateway = _ManifestGateway(settings, json.dumps({
        "entries": [
            {"line_no": 1, "row_type": "H", "fields": {"hawb_no": None, "pieces": "12"}},
            {"line_no": 2, "row_type": "H", "fields": {"hawb_no": "12345678901", "pieces": "8"}},
        ],
    }), None)
    service = TaskService(settings, gateway=gateway)
    upload = UploadedDocument(filename=pdf.name, content=pdf.read_bytes())
    task_id = service.create_task(upload).task_id
    await _run_task(service, task_id)

    result = service.get_result(task_id)
    assert [bill["fields"]["hawb"] for bill in result["house_bills"]] == ["识别失败", "12345678901"]
    assert [bill["fields"]["zdpiece"] for bill in result["house_bills"]] == ["12", "8"]
    assert "舱单空结果复核" not in gateway.calls


async def test_over_page_limit_fails_before_rendering(settings: Settings, tmp_path: Path) -> None:
    limit = settings.max_pages
    pages = [MASTER_PAGE] + [""] * (limit - 1) + [MANIFEST_PAGE]
    pdf = write_pdf(tmp_path / "too-many-pages.pdf", pages)
    service = make_service(settings)
    upload = UploadedDocument(filename=pdf.name, content=pdf.read_bytes())
    task_id = service.create_task(upload).task_id
    await _run_task(service, task_id)

    snapshot = service.get_snapshot(task_id)
    assert snapshot.status == "failed"
    assert snapshot.error.code == "PAGE_LIMIT_EXCEEDED"
    assert str(limit + 1) in snapshot.error.message
    assert not list(service.store.task_dir(task_id).glob("src*/*.png"))
    assert not snapshot.result_available



async def test_master_with_unreadable_page_cannot_report_no_house_details(
    settings: Settings, tmp_path: Path
) -> None:
    pdf = write_pdf(tmp_path / "master_and_unreadable.pdf", [MASTER_PAGE, ""])
    service = make_service(settings)
    upload = UploadedDocument(filename=pdf.name, content=pdf.read_bytes())
    task_id = service.create_task(upload).task_id
    await _run_task(service, task_id)

    snapshot = service.get_snapshot(task_id)
    assert snapshot.status == "failed"
    assert snapshot.error.code == "DOCUMENT_UNCONFIRMED"
