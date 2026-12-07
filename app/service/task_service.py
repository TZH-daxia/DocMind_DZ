"""任务生命周期：上传校验、异步执行、进度事件、产物查询与重试。

单进程内用 asyncio 调度（与 DocMind 一致）：部署时只能起 1 个 uvicorn worker，
否则任务状态文件会被多进程同时读写。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.agent.gateway import build_gateway
from app.config import Settings
from app.schemas.documents import AnalysisResult, TaskSnapshot, WorkflowEvent
from app.schemas.file import UploadedDocument
from app.schemas.submit import SubmitRequest, SubmitResponse
from app.service.gates import ConcurrencyGates
from app.service.pipeline import Pipeline, PipelineError
from app.storage.file_store import FileStore
from app.storage.task_docs import load_document, load_documents, load_pages_meta
from app.workflow.errors import TaskCancelledError, TaskPausedError

if TYPE_CHECKING:
    from app.workflow.graph import AnalysisGraph

logger = logging.getLogger(__name__)

# 终态：进入后不再被节点事件或中断请求改写
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
# 冻结态 = 终态 + 暂停：事件只追加日志，不改写状态
FROZEN_STATUSES = TERMINAL_STATUSES | {"paused"}


class TaskError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


class TaskNotFoundError(TaskError):
    def __init__(self, task_id: str) -> None:
        super().__init__("TASK_NOT_FOUND", f"任务不存在：{task_id}", http_status=404)


def _per_mille(value: float) -> int:
    """归一化坐标（0~1）→ 千分比整数；越界值裁剪到区间内。"""

    return int(round(min(max(value, 0.0), 1.0) * 1000))


def _parse_location_box(box: dict[str, Any], indexes: list[int]) -> list[int] | None:
    """一个高亮框 → `[相对页序, x, y, w, h]`（千分比整数）；数据异常返回 None。

    页号不在该分单的页列表里时退化到第一页：宁可框偏一点，也别整份分单没有高亮。
    """

    if not isinstance(box, dict):
        return None
    try:
        page = int(box.get("page") or 0)
        bbox = [float(value) for value in (box.get("bbox") or [])][:4]
    except (TypeError, ValueError):
        return None
    if len(bbox) < 4:
        return None
    relative = indexes.index(page) + 1 if page in indexes else 1
    return [relative] + [_per_mille(value) for value in bbox]


class TaskReporter:
    """节点进度回调（注入 LangGraph state，不落盘）。"""

    def __init__(self, service: TaskService, task_id: str) -> None:
        self.service = service
        self.task_id = task_id

    async def emit(
        self,
        step: str,
        message: str,
        progress: int,
        level: str = "info",
        *,
        phase: str = "",
        duration_ms: int | None = None,
    ) -> None:
        await self.service.emit_event(
            self.task_id,
            step,
            message,
            progress,
            level,  # type: ignore[arg-type]
            phase=phase,  # type: ignore[arg-type]
            duration_ms=duration_ms,
        )

    async def checkpoint(self) -> None:
        """节点入口的中断检查：命中暂停/取消时抛出对应异常。"""

        await self.service.checkpoint(self.task_id)


class TaskService:
    def __init__(self, settings: Settings, gateway: Any = None) -> None:
        self.settings = settings
        self.store = FileStore(settings)
        self._running: dict[str, asyncio.Task[None]] = {}
        self._stopping = False
        self._lock = asyncio.Lock()
        # 进程内并发闸门：任务 / 模型 / Office 转 PDF 共用一套，便于统一观测排队
        self.gates = ConcurrencyGates()
        self.gateway: Any = None
        self.pipeline: Pipeline | None = None
        self.graph: AnalysisGraph | None = None
        self._gateway_error: str | None = None
        # 注入网关用于测试（离线跑管线）；生产走真实模型网关
        self._injected_gateway = gateway
        try:
            self._build_model_layers()
        except ValueError as exc:
            # 缺少 API Key 不影响服务启动，上传时给出明确错误
            self._gateway_error = str(exc)
            logger.warning("模型未配置：%s", exc)

    def _build_model_layers(self) -> None:
        self.gateway = self._injected_gateway or build_gateway(
            self.settings, gates=self.gates
        )
        self.pipeline = Pipeline(self.settings, self.store, self.gateway)
        self.pipeline.gates = self.gates

    def _ensure_graph(self) -> None:
        """惰性构建工作流图。

        `langgraph` 导入约 0.4s，只有真正跑任务才需要；放到第一次 start 时再付，
        让每次重启服务省掉这部分导入时间。
        """

        if self.graph is not None:
            return
        from app.workflow.graph import NODE_ORDER, AnalysisGraph

        self.graph = AnalysisGraph(
            {name: getattr(self.pipeline, name) for name in NODE_ORDER}
        )

    # ------------------------------------------------------------ 创建/启动
    def create_task(
        self,
        upload: UploadedDocument | list[UploadedDocument],
        *,
        mode: str = "batch",
        uploaded_by: str | None = None,
    ) -> TaskSnapshot:
        """创建任务。

        识别方式由接口显式传入 `mode`（不做后端猜测）：
        - `single`：单票，同一主单的多个文件合成**一个任务**，识别出多个主单即失败；
        - `batch` ：批量，一个文件一个任务（沿用原逻辑，因此只接受单文件）。
        """

        uploads = list(upload) if isinstance(upload, list) else [upload]
        if not uploads:
            raise TaskError("FILE_EMPTY", "未收到上传文件")
        if mode not in ("single", "batch"):
            raise TaskError("INVALID_MODE", f"未知的识别方式：{mode}")
        if mode == "batch" and len(uploads) > 1:
            raise TaskError(
                "BATCH_MODE_SINGLE_FILE",
                "批量识别一次只能上传一个文件，多个文件请分多次上传",
            )
        for item in uploads:
            self._validate_upload(item)

        task_id = self.store.new_task_id(uploads[0].filename)
        paths = self.store.save_uploads(task_id, uploads)
        # 展示名优先用原始文件名；同名文件被落盘改名（a.pdf / a_2.pdf）时用落盘名，
        # 否则附件库里会出现两个同名文件，人工无法区分。
        files: list[dict[str, str]] = []
        used_names: set[str] = set()
        for item, path in zip(uploads, paths, strict=False):
            name = Path(item.filename or path.name).name
            if name in used_names:
                name = path.name
            used_names.add(name)
            files.append({"name": name, "path": str(path)})
        source_name = (
            files[0]["name"]
            if len(files) == 1
            else f"{files[0]['name']} 等 {len(files)} 个文件"
        )

        created_at = datetime.now().astimezone()
        status = {
            "task_id": task_id,
            "source_name": source_name,
            "status": "queued",
            "progress": 0,
            "step": "已排队",
            "error": None,
            "created_at": created_at.isoformat(),
            "finished_at": None,
            "house_bill_count": 0,
            "manifest_entry_count": 0,
            "inconsistent_count": 0,
            "uploaded_by": (uploaded_by or "").strip() or None,
            "mode": mode,
            # 单票：多个原件；批量：只有一个。解析节点按这个列表逐份解析
            "files": files,
            # 原件路径是唯一权威来源（单文件场景/历史任务仍读它）
            "uploaded_path": files[0]["path"],
        }
        self._write_status(task_id, status)
        logger.info(
            "创建任务 %s（%s，%s，%s 个文件，uploaded_by=%r）",
            task_id,
            status["source_name"],
            mode,
            len(files),
            status["uploaded_by"],
        )
        return TaskSnapshot(**status)

    def create_and_start(
        self,
        upload: UploadedDocument | list[UploadedDocument],
        *,
        mode: str = "batch",
        uploaded_by: str | None = None,
    ) -> TaskSnapshot:
        snapshot = self.create_task(upload, mode=mode, uploaded_by=uploaded_by)
        self.start(snapshot.task_id)
        return snapshot

    def start(self, task_id: str) -> None:
        if self._stopping:
            return
        handle = self._running.get(task_id)
        if handle is not None and not handle.done():
            return
        status = self._read_status(task_id)
        if status.get("status") != "queued":
            return
        if self.pipeline is None:
            status.update(
                status="failed",
                step="处理失败",
                error={
                    "code": "MODEL_NOT_CONFIGURED",
                    "message": self._gateway_error
                    or "未配置模型密钥（DOCMIND_DZ_MODEL_API_KEY），无法执行抽取",
                },
                finished_at=datetime.now().astimezone().isoformat(),
                interrupt_requested=None,
            )
            self._write_status(task_id, status)
            return
        self._ensure_graph()
        if status.get("interrupt_requested"):
            status["interrupt_requested"] = None
            self._write_status(task_id, status)
        handle = asyncio.create_task(self._run(task_id), name=f"analysis-{task_id}")
        self._running[task_id] = handle
        handle.add_done_callback(lambda done: self._run_done(task_id, done))

    def _run_done(self, task_id: str, handle: asyncio.Task[None]) -> None:
        if not handle.cancelled() and (exc := handle.exception()) is not None:
            logger.error("任务 %s 收尾失败", task_id, exc_info=exc)
        if self._running.get(task_id) is not handle:
            return
        self._running.pop(task_id)
        if self._stopping:
            return
        try:
            status = self._read_status(task_id)
        except TaskNotFoundError:
            return
        # 旧执行退出前收到继续请求时，queued 已落盘，暂停标记仍属于旧执行。
        if status.get("status") == "queued" and status.get("interrupt_requested") == "pause":
            self.start(task_id)

    async def _run(self, task_id: str) -> None:
        try:
            status = self._read_status(task_id)
            if status.get("status") != "queued" or status.get("interrupt_requested"):
                return
            waiting = self.gates.waiting("task")
            if waiting:
                await self.emit_event(
                    task_id,
                    "排队调度",
                    f"等待执行槽位（前面 {waiting} 个任务）",
                    int(status.get("progress") or 0),
                )
            queued_at = time.perf_counter()
            assert self.graph is not None
            async with self.gates.acquire(
                "task", self.settings.max_concurrent_tasks
            ) as ahead:
                waited = time.perf_counter() - queued_at
                status = self._read_status(task_id)
                if status.get("status") != "queued" or status.get("interrupt_requested"):
                    return
                progress = max(1, int(status.get("progress") or 0))
                status.update(status="running", step="开始处理", progress=progress, error=None)
                self._write_status(task_id, status)
                if waited >= 1 or ahead:
                    await self.emit_event(
                        task_id,
                        "排队调度",
                        f"排队 {waited:.1f} 秒后获得执行槽位",
                        progress,
                    )
                state = self._build_state(task_id, status)
                update = await self.graph.ainvoke(state)  # type: ignore[arg-type]
            status = self._read_status(task_id)
            if status.get("status") != "running":
                return
            result = update.get("result")
            if not result:
                raise PipelineError("INTERNAL_ERROR", "任务未产出结果文件")
            self._finish(task_id, status, AnalysisResult.model_validate(result))
        except (TaskPausedError, TaskCancelledError):
            # 用户操作已先落盘。旧执行的收尾不覆盖它或继续请求。
            return
        except PipelineError as exc:
            await self._fail(task_id, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 兜底避免任务永远停在 running
            logger.exception("任务 %s 执行失败", task_id)
            code = "MODEL_CALL_FAILED" if "调用失败" in str(exc) else "INTERNAL_ERROR"
            await self._fail(task_id, code, f"分析任务执行失败：{exc}")

    def _finish(self, task_id: str, status: dict[str, Any], result: AnalysisResult) -> None:
        summary = result.summary
        status.update(
            status="succeeded",
            step="处理完成" if summary.total_house_bills else "已识别主单，无分单可入库",
            progress=100,
            finished_at=(result.finished_at or datetime.now().astimezone()).isoformat(),
            house_bill_count=summary.total_house_bills,
            manifest_entry_count=summary.total_manifest_entries,
            inconsistent_count=summary.inconsistent,
            interrupt_requested=None,
            recovering_result=False,
        )
        self._write_status(task_id, status)

    def _build_state(self, task_id: str, status: dict[str, Any]) -> dict[str, Any]:
        from app.workflow.state import AnalysisState

        state: AnalysisState = {
            "task_id": task_id,
            "uploaded_path": status.get("uploaded_path", ""),
            "source_name": status.get("source_name", ""),
            "created_at": status.get("created_at"),
            "mode": status.get("mode") or "batch",
            # 单票多文件：解析节点按这个列表逐份解析（为空则退回 uploaded_path）
            "files": status.get("files") or [],
            "reporter": TaskReporter(self, task_id),
        }
        # 断点续跑：跳过已完成节点时，state 里没有上游产物，需从磁盘回填
        doc = load_document(self.store, task_id)
        self._check_legacy_page_limit(doc.get("warnings") or [])
        extracted = load_documents(self.store, task_id)
        comparisons_doc = self.store.read_json_or_none(self.store.comparisons_path(task_id))
        state["completed_nodes"] = self._completed_nodes(
            task_id,
            doc,
            has_extraction=extracted is not None,
            has_comparisons=isinstance(comparisons_doc, dict)
            and isinstance(comparisons_doc.get("summary"), dict),
        )
        if doc.get("pages"):
            state["pages"] = [page.model_dump() for page in doc["pages"]]
            state["parser"] = doc.get("parser", "")
            state["page_boundaries"] = doc.get("page_boundaries", [])
            state["warnings"] = list(doc.get("warnings") or [])
            # 历史任务（曾支持多文件合并）的 document.json 里可能仍记着 files 列表，
            # 续跑时沿用，避免老的页面图片/来源文件名丢失；新任务只有一个原件，走 uploaded_path。
            if doc.get("files"):
                state["files"] = doc["files"]
            if doc.get("segments"):
                state["segments"] = doc["segments"]
                state["master_bills"] = doc.get("master_bills", [])

        if extracted is not None and "extract_documents" in state["completed_nodes"]:
            house_bills, manifest, doc_warnings = extracted
            state["house_bills"] = house_bills
            state["manifest"] = manifest
            state["warnings"] = list(
                dict.fromkeys([*state.get("warnings", []), *doc_warnings])
            )

        if "verify_consistency" in state["completed_nodes"] and isinstance(comparisons_doc, dict):
            state["comparisons"] = comparisons_doc.get("comparisons", [])
            state["totals_checks"] = comparisons_doc.get("totals_checks", [])
            state["summary"] = comparisons_doc.get("summary", {})
            state["warnings"] = list(
                dict.fromkeys(
                    [
                        *state.get("warnings", []),
                        *(comparisons_doc.get("warnings") or []),
                    ]
                )
            )
        return dict(state)

    def _completed_nodes(
        self,
        task_id: str,
        doc: dict[str, Any],
        *,
        has_extraction: bool,
        has_comparisons: bool,
    ) -> list[str]:
        """按磁盘产物推断已完成节点，仅返回连续前缀，避免跳节点。

        判据跟着「节点有没有真的产出」走，而不是「有没有分单」：
        只有舱单的任务也要走抽取节点（只是跳过核对），所以不能用
        「无分单 → 抽取/核对都算完成」的老口径。
        """

        completed: list[str] = []
        if doc.get("pages"):
            completed.append("render_document")
            if doc.get("transcribed"):
                completed.append("transcribe_pages")
            else:
                return completed
        else:
            return completed
        segments = doc.get("segments") or []
        kinds = {segment.get("kind") for segment in segments}
        if not kinds.intersection({"master_bill", "house_bill", "manifest"}):
            return completed
        completed.append("classify_pages")
        # 只有主单：路由直接跳到结果装配，局部精读/抽取/核对都不执行
        if "house_bill" not in kinds and "manifest" not in kinds:
            completed.extend(
                ["transcribe_house_zoom", "extract_documents", "verify_consistency"]
            )
            return completed

        # 分单页 / 舱单页都要做局部精读：目标页存在但 zoom.json 还没落盘，说明节点没跑完。
        # （有舱单时精读的是舱单页，没有舱单才是分单页，具体由节点内部决定。）
        target_kind = "manifest" if "manifest" in kinds else "house_bill"
        has_target_pages = any(
            segment.get("kind") == target_kind and segment.get("page_indexes")
            for segment in segments
        )
        if has_target_pages and not self.store.zoom_status_path(task_id).exists():
            return completed
        completed.append("transcribe_house_zoom")
        if not has_extraction:
            return completed
        completed.append("extract_documents")
        # 核对节点在「只有分单」或「只有舱单」时会写一份空 comparisons.json，
        # 所以文件存在即视为已完成，续跑不会重复进这个节点
        if not has_comparisons:
            return completed
        completed.append("verify_consistency")
        return completed

    async def _fail(self, task_id: str, code: str, message: str) -> None:
        status = self._read_status(task_id)
        if status.get("status") in FROZEN_STATUSES or status.get("interrupt_requested"):
            return
        status.update(
            status="failed",
            step="处理失败",
            error={"code": code, "message": message},
            finished_at=datetime.now().astimezone().isoformat(),
        )
        self._write_status(task_id, status)
        await self.emit_event(task_id, "处理失败", message, status.get("progress", 0), "error")

    # ------------------------------------------------------------ 事件/快照
    async def emit_event(
        self,
        task_id: str,
        step: str,
        message: str,
        progress: int,
        level: str = "info",
        *,
        phase: str = "",
        duration_ms: int | None = None,
    ) -> None:
        async with self._lock:
            seq = self._next_seq(task_id)
            event = WorkflowEvent(
                seq=seq,
                at=datetime.now().astimezone(),
                level=level,  # type: ignore[arg-type]
                step=step,
                message=message,
                progress=max(0, min(progress, 100)),
                phase=phase,  # type: ignore[arg-type]
                duration_ms=duration_ms,
            )
            self.store.append_line(
                self.store.process_log_path(task_id),
                event.model_dump_json(),
            )
            status = self._read_status(task_id)
            # 冻结态（暂停/终态）只追加时间线，不再改写状态，避免收尾事件覆盖
            if (
                status.get("status") not in FROZEN_STATUSES
                and not status.get("interrupt_requested")
            ):
                status["step"] = step
                # 进度只在节点边界推进（started/succeeded/skipped）。
                # 节点内部的事件（逐页转写、逐份分单抽取等）只进时间线，
                # 不参与进度计算 —— 否则同一节点内进度会随分页数跳变，
                # 看起来不是「按节点完成」。
                if phase:
                    status["progress"] = max(
                        int(status.get("progress") or 0), event.progress
                    )
                self._write_status(task_id, status)

    def _next_seq(self, task_id: str) -> int:
        log_path = self.store.process_log_path(task_id)
        if not log_path.exists():
            return 1
        try:
            with log_path.open("rb") as file:
                return sum(1 for _ in file) + 1
        except OSError:
            return 1

    def get_snapshot(self, task_id: str) -> TaskSnapshot:
        status = self._read_status(task_id)
        snapshot = TaskSnapshot(**status)
        snapshot.result_available = (
            snapshot.status != "failed"
            and not status.get("recovering_result")
            and self.store.result_path(task_id).exists()
        )
        return snapshot

    def list_tasks(self) -> list[TaskSnapshot]:
        snapshots: list[TaskSnapshot] = []
        for task_dir in (self.store.root / "tasks").iterdir():
            status_path = task_dir / "task_status.json"
            if not status_path.exists():
                continue
            data = self.store.read_json_or_none(status_path)
            if isinstance(data, dict):
                try:
                    snapshot = TaskSnapshot(**data)
                except ValueError:
                    continue
                snapshot.result_available = (
                    snapshot.status != "failed"
                    and not data.get("recovering_result")
                    and self.store.result_path(snapshot.task_id).exists()
                )
                snapshots.append(snapshot)
        snapshots.sort(key=lambda item: item.created_at, reverse=True)
        return snapshots

    def read_events(self, task_id: str, from_seq: int = 0) -> list[WorkflowEvent]:
        log_path = self.store.process_log_path(task_id)
        if not log_path.exists():
            return []
        events: list[WorkflowEvent] = []
        for line in log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = WorkflowEvent.model_validate_json(line)
            except ValueError:
                continue
            if event.seq > from_seq:
                events.append(event)
        return events

    def get_result(self, task_id: str) -> dict[str, Any]:
        status = self._read_status(task_id)
        if status.get("status") == "failed":
            error = status.get("error") or {}
            raise TaskError(
                error.get("code", "TASK_FAILED"),
                error.get("message", "任务失败，无结果"),
                http_status=409,
            )
        result = self.store.read_json_or_none(self.store.result_path(task_id))
        if result is not None and not status.get("recovering_result"):
            return result
        raise TaskError("RESULT_NOT_READY", "任务尚未完成，请稍后再试", http_status=409)

    def submit(self, task_id: str, payload: SubmitRequest) -> SubmitResponse:
        """保存人工核对后的数据，并把任务标记为已提交。

        本服务没有外部订舱系统，提交结果以 submission.json 落盘并生成提交编号；
        幂等键相同的重复提交直接返回首次结果。
        """

        status = self._read_status(task_id)
        if status.get("status") != "succeeded":
            raise TaskError("TASK_NOT_READY", "任务尚未成功完成，无法提交", http_status=409)
        if not payload.documents:
            raise TaskError("SUBMIT_EMPTY", "提交内容为空", http_status=400)

        existing = self.store.read_json_or_none(self.store.submission_path(task_id))
        if (
            isinstance(existing, dict)
            and payload.request_id
            and existing.get("request_id") == payload.request_id
        ):
            return SubmitResponse(
                ok=True,
                submission_code=existing.get("submission_code", ""),
                submitted_at=existing.get("submitted_at", ""),
                duplicated=True,
            )

        inconsistent = int(status.get("inconsistent_count") or 0)
        if inconsistent > 0 and not payload.acknowledged:
            raise TaskError(
                "DIFF_NOT_ACKNOWLEDGED",
                f"存在 {inconsistent} 份分单与舱单不一致，请先核对差异并勾选确认",
                http_status=409,
            )

        submitted_at = datetime.now().astimezone()
        code = f"DZ{submitted_at.strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4].upper()}"
        record = {
            "request_id": payload.request_id,
            "submission_code": code,
            "submitted_at": submitted_at.isoformat(),
            "acknowledged": payload.acknowledged,
            "documents": [item.model_dump() for item in payload.documents],
        }
        self.store.write_json_atomic(self.store.submission_path(task_id), record)
        status.update(
            submitted=True,
            submitted_at=submitted_at.isoformat(),
            submission_code=code,
        )
        self._write_status(task_id, status)
        logger.info("任务 %s 已提交：%s", task_id, code)
        return SubmitResponse(
            ok=True,
            submission_code=code,
            submitted_at=submitted_at.isoformat(),
            duplicated=False,
        )

    def get_submission(self, task_id: str) -> dict[str, Any] | None:
        self._read_status(task_id)
        record = self.store.read_json_or_none(self.store.submission_path(task_id))
        return record if isinstance(record, dict) else None

    def search_ports(self, keyword: str) -> dict[str, Any]:
        """港口三字码搜索：只查本地 hbinfo.json，不调模型。"""

        from app.service.port_reference import PortReferenceIndex

        index = PortReferenceIndex.load(self.settings.data_root)
        if index is None:
            return {"enabled": False, "items": []}
        return {"enabled": True, "items": index.search(keyword)}

    def house_bill_locations(self, task_id: str) -> dict[str, Any]:
        """每份分单的字段坐标（精简结构，供 ERP 入库后做高亮）。

        与 `/result` 的区别：
        - 只留坐标，去掉 text / zoom_text / fields / comparisons 等大字段（一份分单约 1 KB）；
        - 坐标换算成**相对该分单的页序**（在 `page_indexes` 里排第几，1 起），
          这样 ERP 归档的页面图按 `id` 升序就能直接对上；
        - 归一化坐标转成 0~1000 的整数（千分比），前端除以 1000 即可还原，体积更小。
        """

        result = self.get_result(task_id)
        bills: list[dict[str, Any]] = []

        for bill in result.get("house_bills") or []:
            indexes = [int(value) for value in (bill.get("page_indexes") or [])]
            locations: dict[str, Any] = {}

            for key, boxes in (bill.get("field_locations") or {}).items():
                items: list[list[int]] = []
                for box in boxes or []:
                    parsed = _parse_location_box(box, indexes)
                    if parsed is not None:
                        items.append(parsed)
                if items:
                    locations[str(key)] = items

            if not locations:
                continue

            bills.append(
                {
                    "id": str(bill.get("bill_id") or ""),
                    "off": indexes[0] if indexes else None,
                    "loc": locations,
                }
            )

        return {"schema_version": 1, "task_id": task_id, "bills": bills}

    def source_documents(self, task_id: str) -> list[tuple[Path, str]]:
        """用户上传的**全部**原件（单票可能是多个），按上传顺序。

        单票多文件时 `/file` 只能返回第一个，ERP 侧归档要逐个取，
        所以这里按任务状态里的 `files` 列表遍历；历史任务没有该字段时
        回落到 `uploaded_path`（等价于单文件）。
        """

        status = self._read_status(task_id)
        items: list[tuple[Path, str]] = []
        for entry in status.get("files") or []:
            raw = str((entry or {}).get("path") or "").strip()
            if not raw:
                continue
            path = Path(raw)
            if path.exists():
                items.append((path, str(entry.get("name") or path.name)))
        if items:
            return items
        return [self.source_document(task_id)]

    def source_document(self, task_id: str) -> tuple[Path, str]:
        """用户上传的原件（PDF / 图片 / Office）及其原始文件名。

        路径以任务状态里的 `uploaded_path` 为唯一权威来源（创建任务时写入），
        这里不再按目录猜文件名。产物被 24h 清理后返回 404，由前端决定是否降级。
        """

        status = self._read_status(task_id)
        raw = str(status.get("uploaded_path") or "").strip()
        name = str(status.get("source_name") or "").strip()

        if raw:
            path = Path(raw)
            if path.exists():
                return path, name or path.name

        raise TaskError(
            "SOURCE_FILE_NOT_FOUND",
            "上传的原件不存在（可能已被清理）",
            http_status=404,
        )

    def page_image(self, task_id: str, index: int) -> Path:
        self._read_status(task_id)
        # 多文件任务的图片在 src01/、src02/ 子目录，以 document.json 的 image_rel 为准
        for page in load_pages_meta(self.store, task_id):
            if page.get("index") != index:
                continue
            relative = page.get("image_rel")
            if relative:
                try:
                    path = self.store.resolve_relative(relative)
                except ValueError:
                    break
                if path.exists():
                    return path
            break
        legacy = self.store.page_image_path(task_id, index)
        if legacy.exists():
            return legacy
        raise TaskError("PAGE_NOT_FOUND", f"第 {index} 页图片不存在", http_status=404)

    # ------------------------------------------------------------ 中断控制
    def pause_task(self, task_id: str) -> TaskSnapshot:
        """暂停在途任务：落 paused 并中断当前 await，已产出的节点保留。"""

        status = self._read_status(task_id)
        if status.get("status") in FROZEN_STATUSES:
            return TaskSnapshot(**status)
        self._park_task(task_id, "pause")
        self._cancel_handle(task_id)
        return self.get_snapshot(task_id)

    def resume_task(self, task_id: str) -> TaskSnapshot:
        """从暂停处继续：只执行没有落盘产物的节点。"""

        status = self._read_status(task_id)
        if status.get("status") != "paused":
            return TaskSnapshot(**status)
        status.update(
            status="queued",
            step="继续执行",
            error=None,
            interrupt_requested="pause",
            finished_at=None,
        )
        self._write_status(task_id, status)
        self.start(task_id)
        return self.get_snapshot(task_id)

    def cancel_task(self, task_id: str) -> TaskSnapshot:
        """取消任务：不可恢复，停在当前进度且不写 error。"""

        status = self._read_status(task_id)
        if status.get("status") in TERMINAL_STATUSES:
            return TaskSnapshot(**status)
        self._park_task(task_id, "cancel")
        self._cancel_handle(task_id)
        return self.get_snapshot(task_id)

    async def checkpoint(self, task_id: str) -> None:
        """节点入口的中断检查点：命中暂停/取消时抛出对应异常。"""

        try:
            status = self._read_status(task_id)
        except TaskNotFoundError:
            return
        requested = status.get("interrupt_requested")
        if requested == "pause" or status.get("status") == "paused":
            raise TaskPausedError(f"任务已暂停：{task_id}")
        if requested == "cancel" or status.get("status") == "cancelled":
            raise TaskCancelledError(f"任务已取消：{task_id}")

    def _cancel_handle(self, task_id: str) -> None:
        handle = self._running.get(task_id)
        if handle is not None and not handle.done() and not handle.cancelling():
            handle.cancel()

    def _park_task(self, task_id: str, kind: str) -> None:
        """按中断类型落盘（幂等），并追加一条时间线事件。"""

        try:
            status = self._read_status(task_id)
        except TaskNotFoundError:
            return
        if kind == "pause":
            if status.get("status") in FROZEN_STATUSES:
                return
            status.update(status="paused", step="已暂停", interrupt_requested="pause")
            message = "任务已暂停，可从断点继续"
        else:
            if status.get("status") in TERMINAL_STATUSES:
                return
            status.update(
                status="cancelled",
                step="已取消",
                interrupt_requested="cancel",
                finished_at=datetime.now().astimezone().isoformat(),
            )
            message = "任务已取消"
        self._write_status(task_id, status)
        event = WorkflowEvent(
            seq=self._next_seq(task_id),
            at=datetime.now().astimezone(),
            level="warning",
            step=status["step"],
            message=message,
            progress=int(status.get("progress") or 0),
        )
        self.store.append_line(
            self.store.process_log_path(task_id), event.model_dump_json()
        )

    # ------------------------------------------------------------ 校验/文件
    def _validate_upload(self, upload: UploadedDocument) -> None:
        suffix = Path(upload.filename or "").suffix.lower()
        if suffix not in self.settings.allowed_extensions:
            raise TaskError(
                "FILE_TYPE_NOT_SUPPORTED",
                f"暂不支持的文件类型：{suffix or '无后缀'}，"
                "支持 PDF / Word / Excel",
            )
        if upload.size == 0:
            raise TaskError("FILE_EMPTY", "上传文件为空")
        max_bytes = self.settings.max_file_size_mb * 1024 * 1024
        if upload.size > max_bytes:
            raise TaskError(
                "FILE_TOO_LARGE",
                f"文件超过 {self.settings.max_file_size_mb} MB 限制",
            )
        head = upload.content[:16]
        if suffix == ".pdf" and not upload.content.startswith(b"%PDF"):
            raise TaskError("FILE_CONTENT_INVALID", "文件内容不是有效的 PDF")
        if suffix in {".docx", ".xlsx"} and not head.startswith(b"PK\x03\x04"):
            raise TaskError("FILE_CONTENT_INVALID", "文件内容不是有效的 Office 文档")
        if suffix in {".doc", ".xls"} and not head.startswith(
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        ):
            raise TaskError("FILE_CONTENT_INVALID", "文件内容不是有效的旧版 Office 文档")
        image_signatures = {
            ".png": (b"\x89PNG",),
            ".jpg": (b"\xff\xd8\xff",),
            ".jpeg": (b"\xff\xd8\xff",),
            ".bmp": (b"BM",),
            ".tif": (b"II*\x00", b"MM\x00*"),
            ".tiff": (b"II*\x00", b"MM\x00*"),
            ".webp": (b"RIFF",),
        }
        if suffix in image_signatures and not any(
            head.startswith(signature) for signature in image_signatures[suffix]
        ):
            raise TaskError("FILE_CONTENT_INVALID", "文件内容不是有效的图片")

    def _read_status(self, task_id: str) -> dict[str, Any]:
        path = self.store.task_status_path(task_id)
        if not path.exists():
            raise TaskNotFoundError(task_id)
        data = self.store.read_json_or_none(path)
        if not isinstance(data, dict):
            raise TaskNotFoundError(task_id)
        return data

    def _write_status(self, task_id: str, status: dict[str, Any]) -> None:
        self.store.write_json_atomic(self.store.task_status_path(task_id), status)

    # ------------------------------------------------------------ 运维
    @staticmethod
    def _check_legacy_page_limit(warnings: list[str]) -> None:
        if any("仅解析前" in warning for warning in warnings):
            raise PipelineError("PAGE_LIMIT_EXCEEDED", "原件超过单文件页数限制，请拆分后重试")

    def _result_for_recovery(self, task_id: str) -> AnalysisResult | None:
        payload = self.store.read_json_or_none(self.store.result_path(task_id))
        if payload is None:
            return None
        try:
            result = AnalysisResult.model_validate(payload)
        except ValueError:
            logger.warning("任务 %s 结果文件无法读取，将从断点恢复", task_id)
            return None
        self._check_legacy_page_limit(result.warnings)
        if (
            result.task_id != task_id
            or result.status != "succeeded"
            or result.finished_at is None
            or result.page_count == 0
            or result.page_count != len(result.pages)
            or result.summary.total_house_bills != len(result.house_bills)
        ):
            return None
        if (
            any(segment.kind == "manifest" for segment in result.segments)
            and not result.summary.total_manifest_entries
            and load_documents(self.store, task_id) is None
        ):
            # 历史任务可能在舱单抽取失败后，仍写了一份没有明细的成功结果。
            return None
        return result

    async def recover_interrupted_tasks(self) -> None:
        """恢复保留期内的排队和执行中任务，沿用原任务和已有产物。"""

        self._stopping = False
        for snapshot in reversed(self.list_tasks()):
            if snapshot.status not in {"queued", "running"}:
                continue
            task_id = snapshot.task_id
            if task_id in self._running:
                continue
            try:
                status = self._read_status(task_id)
                if status.get("interrupt_requested"):
                    status["interrupt_requested"] = None
                    self._write_status(task_id, status)
                result = self._result_for_recovery(task_id)
                if result is not None:
                    self._finish(task_id, status, result)
                    continue
                paths = (
                    [item.get("path") for item in status["files"]]
                    if status.get("files")
                    else [status.get("uploaded_path")]
                )
                if not all(path and Path(path).is_file() for path in paths):
                    raise PipelineError("SOURCE_FILE_NOT_FOUND", "任务原件缺失，请重新上传")
                status.update(
                    status="queued",
                    step="服务重启，等待继续执行",
                    recovering_result=self.store.result_path(task_id).exists(),
                )
                self._write_status(task_id, status)
                await self.emit_event(
                    task_id, status["step"], "从已完成的节点产物恢复任务", snapshot.progress
                )
                self.start(task_id)
            except PipelineError as exc:
                await self._fail(task_id, exc.code, exc.message)
            except TaskNotFoundError:
                continue
            except Exception:
                logger.exception("任务 %s 恢复失败", task_id)
                await self._fail(task_id, "TASK_RECOVERY_FAILED", "任务恢复失败，请重新上传")

    async def shutdown(self) -> None:
        """收尾在途执行，保留任务快照供下次启动恢复。"""

        self._stopping = True
        handles = list(self._running.values())
        for task_id in tuple(self._running):
            self._cancel_handle(task_id)
        await asyncio.gather(*handles, return_exceptions=True)

    def run_data_retention_cleanup(self, *, skip_inflight: bool = True) -> int:
        """清理超过保留期的任务产物，返回被删除的条目数。"""

        removed = self.store.cleanup_expired(
            self.settings.data_retention_hours, skip_inflight=skip_inflight
        )
        if removed:
            logger.info("数据保留期清理完成：已删除 %s 个条目", removed)
        return removed
