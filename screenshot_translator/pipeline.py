"""集成管线（引擎）：按设计书第六章图 2 的端到端主流程把各模块串起来。

    提交 → 输入校验 → 预处理(归一化) → 识别 → 敏感扫描 → 质量门判定
        → (需确认? 待确认 60 秒) → 翻译编排 → 结果组装与展示

本模块只做"编排与状态持有"，不重写任何业务规则：规则都在各模块里，这里只按设计书
顺序调用并汇总事件、指标与判定结论。对外暴露 submit / confirm / cancel / retry /
edit_original 等会话动作，供 CLI、Web 演示界面与测试调用。

操作语义（设计书表 4）：
- 每次提交分配递增任务序号；结果只接受最新序号（旧序号丢弃）；
- 取消不回填（已发出的请求结果不展示、不写入会话状态）；
- 重译/重试按"任务序号 + 块 ID"幂等去重；
- "需确认"60 秒无操作按取消处理，不默认放行；
- 默认不留存：状态只在内存，缓存默认只在本会话内有效，写盘须显式确认。
"""
from __future__ import annotations

import io
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .access import AccessLayer, InputValidator, Task
from .config import AppConfig
from .error_policy import message_for
from .language_config import LanguageConfig
from .models import (EVENTS, NON_READING_TYPES, BlockStatus, QualityVerdict, StageMetrics,
                     TextBlock, TranslationResult)
from .orchestrator import TranslationOrchestrator, TranslationProvider
from .preprocess import Preprocessor
from .presentation import DisplayModel, PresentationModule
from .privacy import PrivacyBoundary
from .quality_gate import ConfirmSession, QualityGate
from .recognition import RecognitionModule, Recognizer, resplit_text
from .session_cache import SessionCache


# 引擎级状态（PipelineResult.status）
STATUS_REJECTED = "rejected"                 # 输入校验不通过（接入层直接拒绝）
STATUS_PRIVACY_PENDING = "privacy_pending"   # 未确认风险提示，未开始处理
STATUS_NO_TEXT = "no_text_found"             # 识别结果为空 / 无可判定文本
STATUS_QUALITY_INVALID = "quality_invalid"   # 质量门判"无效"
STATUS_PENDING_CONFIRM = "pending_confirm"   # 停在待确认状态，未启动编排
STATUS_RETAKE = "retake"                     # 用户选"重截"，回接入层
STATUS_CANCELLED = "cancelled"               # 已取消（含待确认超时取消）
STATUS_SUPERSEDED = "superseded"             # 任务序号已过期，结果被丢弃
STATUS_DONE = "done"                         # 已产出展示模型


@dataclass
class PipelineResult:
    """一次会话动作的结果（可直接序列化给界面/CLI）。"""

    status: str
    task_seq: int = 0
    target_lang: str = ""
    error_code: Optional[str] = None
    message: str = ""
    events: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    verdict: Optional[dict] = None
    image_level: str = "ok"                   # ok / original_only
    model: Optional[dict] = None
    cached: bool = False
    confirm_timeout_seconds: int = 0
    metrics: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "task_seq": self.task_seq,
            "target_lang": self.target_lang,
            "error_code": self.error_code,
            "message": self.message,
            "events": list(self.events),
            "notes": list(self.notes),
            "verdict": self.verdict,
            "image_level": self.image_level,
            "model": self.model,
            "cached": self.cached,
            "confirm_timeout_seconds": self.confirm_timeout_seconds,
            "metrics": self.metrics,
        }


@dataclass
class _TaskState:
    """当前任务的会话内状态（默认只在内存，不写盘）。"""

    task: Task
    raw_bytes: bytes = b""
    blocks: List[TextBlock] = field(default_factory=list)
    results: Dict[str, TranslationResult] = field(default_factory=dict)
    verdict: Optional[QualityVerdict] = None
    model: Optional[DisplayModel] = None          # 已完成的展示模型（status=done）
    pending_model: Optional[DisplayModel] = None  # 待确认时先展示的原文
    image_level: str = "ok"
    cached: bool = False
    local_only: bool = False
    scope_note: str = ""
    included_parent_ids: Set[str] = field(default_factory=set)
    image: object = None                      # PIL.Image，仅内存（缩略图/覆盖视图用）
    width: int = 0
    height: int = 0

    @property
    def seq(self) -> int:
        return self.task.task_seq


class TranslationEngine:
    """会话级引擎：一个实例 = 一个用户的一次会话（不跨用户共享）。"""

    def __init__(self, config: Optional[AppConfig] = None,
                 recognizer: Optional[Recognizer] = None,
                 provider: Optional[TranslationProvider] = None,
                 cache: Optional[SessionCache] = None):
        self.config = config or AppConfig()
        self.t = self.config.thresholds
        self.languages = LanguageConfig(self.config)
        self.validator = InputValidator(self.config.input_policy, self.config)
        self.access = AccessLayer(self.validator, self.config)
        self.preprocessor = Preprocessor(self.config)
        self.privacy = PrivacyBoundary(self.config.privacy)
        self.recognition = RecognitionModule(self.config, recognizer)
        self.quality_gate = QualityGate(self.config)
        self.orchestrator = TranslationOrchestrator(self.config, provider=provider, privacy=self.privacy)
        self.presentation = PresentationModule(self.config, privacy=self.privacy)
        self.cache = cache or SessionCache(self.t)

        self._events: List[str] = []
        self.notes: List[str] = []
        self.privacy_metrics = StageMetrics(stage="privacy")
        self._state: Optional[_TaskState] = None
        self._confirm: Optional[Tuple[int, ConfirmSession]] = None

    # ── 会话动作：提交 ──────────────────────────────────────────────────────
    def submit(self, data: bytes, filename: Optional[str] = None, ui_lang: str = "zh",
               target_lang: Optional[str] = None, allow_first_frame: bool = False,
               local_only: bool = False, privacy_ack: bool = True) -> PipelineResult:
        """提交一张截图：校验 → 归一化 → 识别 → 敏感扫描 → 质量门分流。

        返回 status=pending_confirm 时必须再调用 confirm() 选择 continue/retake/cancel；
        只有确认继续（或质量门直接判 continue）才会进入翻译编排。
        """
        if not privacy_ack:
            # 接入层只提示风险并取确认；未确认不进入链路，也不分配任务序号
            return PipelineResult(status=STATUS_PRIVACY_PENDING,
                                  message=PrivacyBoundary.access_prompt())

        task = self.access.submit_task(ui_lang, target_lang)
        self._begin_task_scope()
        state = _TaskState(task=task, local_only=local_only, raw_bytes=bytes(data) if data else b"")
        self._state = state
        self._confirm = None

        # 1) 输入校验（接入层是唯一入口）
        validation = self.access.validate_input(data, filename, allow_first_frame)
        for ev in validation.events:
            self._note("校验事件：%s" % ev)
        if not validation.ok:
            return self._respond(status=STATUS_REJECTED, state=state,
                                 error_code=validation.error_code or "input_rejected",
                                 message=validation.message or message_for("input_rejected"))

        # 2) 预处理：只归一化
        pre = self.preprocessor.normalize(validation)
        state.image = pre.image
        state.width, state.height = pre.width, pre.height
        if validation.scaled:
            self._note("图片超过像素上限，已等比缩放至 %dx%d" % (pre.width, pre.height))

        # 3) 识别与版面分析
        blocks = self.recognition.recognize(pre)
        state.blocks = blocks
        if not blocks:
            state.verdict = self.quality_gate.judge(blocks)
            self._event("no_text_found")
            return self._respond(status=STATUS_NO_TEXT, state=state,
                                 error_code="no_text_found", message=message_for("no_text_found"))

        # 4) 隐私边界：识别完成后、外发前做敏感扫描并打标记（P0-1）
        blocks, hits = self.privacy.scan_blocks(blocks)
        self._record_sensitive_hits(blocks, hits)

        # 5) 质量门判定：识别之后、编排之前（ADR-005）
        verdict = self.quality_gate.judge(blocks)
        state.verdict = verdict
        if verdict.decision == "invalid":
            if verdict.reason == "no_text":
                self._event("no_text_found")
                return self._respond(status=STATUS_NO_TEXT, state=state,
                                     error_code="no_text_found", message=message_for("no_text_found"))
            self._event("quality_invalid")
            return self._respond(status=STATUS_QUALITY_INVALID, state=state,
                                 error_code="quality_invalid", message=message_for("quality_invalid"))
        if verdict.decision == "confirm":
            # 待确认：识别结果先展示、不启动编排；60 秒无操作按取消
            session = self.quality_gate.confirm_state(verdict)
            self._confirm = (task.task_seq, session)
            self._event("quality_confirm")
            state.pending_model = self._build_original_only_model(state)
            return self._respond(status=STATUS_PENDING_CONFIRM, state=state,
                                 error_code="quality_confirm", message=message_for("quality_confirm"),
                                 confirm_timeout_seconds=session.timeout_seconds)
        return self._translate_stage(state)

    # ── 会话动作：待确认三选一 ──────────────────────────────────────────────
    def confirm(self, task_seq: int, action: str, now: Optional[float] = None) -> PipelineResult:
        """待确认状态下用户动作：continue（进编排）/ retake（回接入层）/ cancel（回入口）。"""
        if self._state is None or self._state.seq != task_seq:
            return self._stale_result(task_seq)
        state = self._state
        if not self._confirm or self._confirm[0] != task_seq:
            return self._respond(status=STATUS_SUPERSEDED, state=state,
                                 message=message_for("task_superseded"))
        session = self._confirm[1]
        # 先看是否已超时：超时按取消处理，不默认放行
        if session.check_timeout(now) == "cancelled":
            self.access.cancel(task_seq)
            self._event("task_cancelled")
            self._confirm = None
            return self._respond(status=STATUS_CANCELLED, state=state,
                                 message=message_for("task_cancelled"))
        if session.state != "pending":
            # 已决策过（防重复点击）：沿用已有结论，不重复触发编排
            status = {"continue": STATUS_PENDING_CONFIRM, "retake": STATUS_RETAKE,
                      "cancelled": STATUS_CANCELLED}.get(session.state, STATUS_PENDING_CONFIRM)
            return self._respond(status=status, state=state, message="该待确认状态已处理")
        session.decide(action, now)
        self._confirm = None
        if session.state == "cancelled":
            self.access.cancel(task_seq)
            self._event("task_cancelled")
            return self._respond(status=STATUS_CANCELLED, state=state,
                                 message=message_for("task_cancelled"))
        if session.state == "retake":
            return self._respond(status=STATUS_RETAKE, state=state,
                                 message="请重新截图，或放大/提高清晰度后再提交")
        return self._translate_stage(state)

    # ── 会话动作：取消 ──────────────────────────────────────────────────────
    def cancel(self, task_seq: int) -> PipelineResult:
        """取消：置任务失效并停止等待；已发出的请求结果不回填、不展示。"""
        if self._state is None or self._state.seq != task_seq:
            return self._stale_result(task_seq)
        state = self._state
        if self._confirm and self._confirm[0] == task_seq and self._confirm[1].state == "pending":
            self._confirm[1].decide("cancel")
        self._confirm = None
        self.access.cancel(task_seq)
        self._event("task_cancelled")
        return self._respond(status=STATUS_CANCELLED, state=state,
                             message=message_for("task_cancelled"))

    # ── 会话动作：单块重试 / 重试全部（幂等去重）────────────────────────────
    def retry_block(self, task_seq: int, block_id: str) -> PipelineResult:
        if not self._is_active(task_seq):
            return self._stale_result(task_seq)
        state = self._state
        if not self.access.try_begin_retry(task_seq, block_id):
            # 同键请求进行中：幂等忽略，不重复发起
            return self._respond(status=STATUS_DONE, state=state,
                                 message="该块正在重试中，已忽略重复请求")
        try:
            changed, reason = self._retranslate_parent(state, block_id)
        finally:
            self.access.end_retry(task_seq, block_id)
        if changed:
            self._after_results_changed(state)
        return self._respond(status=STATUS_DONE, state=state, message=reason or "")

    def retry_all(self, task_seq: int) -> PipelineResult:
        """重试全部失败/部分成功的块（逐块幂等去重）。"""
        if not self._is_active(task_seq):
            return self._stale_result(task_seq)
        state = self._state
        targets = [it.block_id for it in (state.model.items if state.model else [])
                   if it.status in (BlockStatus.FAILED.value, BlockStatus.PARTIAL.value)]
        for block_id in targets:
            if not self.access.try_begin_retry(task_seq, block_id):
                continue
            try:
                self._retranslate_parent(state, block_id)
            finally:
                self.access.end_retry(task_seq, block_id)
        self._after_results_changed(state)
        return self._respond(status=STATUS_DONE, state=state)

    # ── 会话动作：手动改字（沿用原块 ID，改完触发该块重译）──────────────────
    def edit_original(self, task_seq: int, block_id: str, new_text: str) -> PipelineResult:
        if not self._is_active(task_seq):
            return self._stale_result(task_seq)
        state = self._state
        block = self._find_parent(state, block_id)
        if block is None or state.model is None:
            return self._respond(status=STATUS_DONE, state=state,
                                 message="未找到对应文本块：%s" % block_id)
        # 改字沿用原块 ID；展示层改原文并重新扫描敏感
        self.presentation.edit_original(state.model, block, new_text)
        # 若该块已被切分：按新文本重新切分（沿用母块 ID + 段序），替换旧子块
        new_blocks = resplit_text(block, new_text, self.t.max_block_chars)
        if len(new_blocks) > 1:
            self._event("text_split")
            self._note("改字后长文本重新切分（%d 段）" % block.segments)
        rebuilt: List[TextBlock] = []
        for b in state.blocks:
            if b is block:
                rebuilt.extend(new_blocks)          # 母块 + 新子块
            elif b.parent_id == block.block_id:
                continue                            # 旧子块由新切分替换
            else:
                rebuilt.append(b)
        state.blocks = rebuilt
        # 新子块重新做敏感扫描（母块已在展示层 edit_original 里重扫）
        _, hits = self.privacy.scan_blocks(new_blocks)
        self._record_sensitive_hits(new_blocks, hits)
        # 用户改字即视为已复核：清掉该块的"需复核"标记
        if state.verdict is not None and block.block_id in state.verdict.low_conf_blocks:
            state.verdict.low_conf_blocks = [x for x in state.verdict.low_conf_blocks
                                             if x != block.block_id]
        # 触发该块重译（同键防重）；仍敏感则只标敏感、不外发
        if not self.access.try_begin_retry(task_seq, block.block_id):
            self._reassemble(state)
            return self._respond(status=STATUS_DONE, state=state,
                                 message="该块正在重译中，已忽略重复请求")
        try:
            if block.sensitive:
                self._set_block_results(state, block, BlockStatus.SKIPPED.value)
                reason = message_for("sensitive_blocked")
            else:
                _, reason = self._retranslate_parent(state, block.block_id)
        finally:
            self.access.end_retry(task_seq, block.block_id)
        self._after_results_changed(state)
        return self._respond(status=STATUS_DONE, state=state, message=reason or "")

    # ── 展示层会话动作（视图/定位/展开/复制/导出）──────────────────────────
    def set_view(self, task_seq: int, view: str) -> dict:
        model = self._model_for(task_seq)
        if model is not None:
            PresentationModule.set_view(model, view)
        return self.snapshot()

    def locate(self, task_seq: int, block_id: Optional[str]) -> dict:
        model = self._model_for(task_seq)
        if model is not None:
            PresentationModule.locate(model, block_id)
        return self.snapshot()

    def toggle_expand(self, task_seq: int, block_id: str, expanded: Optional[bool] = None) -> dict:
        model = self._model_for(task_seq)
        if model is not None:
            PresentationModule.toggle_expand(model, block_id, expanded)
        return self.snapshot()

    def copy_item(self, task_seq: int, block_id: str) -> str:
        model = self._model_for(task_seq)
        return PresentationModule.copy_item(model, block_id) if model is not None else ""

    def export_text(self, task_seq: Optional[int] = None, mode: str = "bilingual_doc") -> str:
        model = self._model_for(task_seq) if task_seq is not None else (
            self._state.model if self._state else None)
        return PresentationModule.export(model, mode) if model is not None else ""

    def snapshot(self) -> dict:
        """当前会话状态快照（界面渲染用）。"""
        state = self._state
        if state is None:
            return {"task_seq": 0, "status": None, "view": "compare", "active_block_id": None,
                    "expanded": {}, "model": None, "image_level": "ok", "cached": False}
        model = state.model if state.model is not None else state.pending_model
        return {
            "task_seq": state.seq,
            "status": STATUS_PENDING_CONFIRM if (self._confirm and state.model is None
                                                  and state.pending_model is not None) else
                      (STATUS_DONE if state.model is not None else None),
            "target_lang": state.task.target_lang,
            "ui_lang": state.task.ui_lang,
            "view": model.view if model else "compare",
            "active_block_id": model.active_block_id if model else None,
            "expanded": dict(model.expanded) if model else {},
            "model": model.to_dict() if model else None,
            "image_level": state.image_level,
            "cached": state.cached,
            "local_only": state.local_only,
            "scope_note": state.scope_note,
            "image_size": [state.width, state.height],
            "has_image": state.image is not None,
        }

    def current_model(self) -> Optional[DisplayModel]:
        return self._state.model if self._state else None

    def current_blocks(self) -> List[TextBlock]:
        return list(self._state.blocks) if self._state else []

    def current_results(self) -> Dict[str, TranslationResult]:
        return dict(self._state.results) if self._state else {}

    # ── 横切：可观测 / 缓存 / 留存 ──────────────────────────────────────────
    def health(self) -> dict:
        """健康状态：外部翻译能力是否"降级中" + 各阶段指标快照（P1-3）。"""
        stages: Dict[str, dict] = {}
        for m in (self.access.metrics.get("access"), self.preprocessor.metrics,
                  self.recognition.metrics, self.privacy_metrics, self.quality_gate.metrics,
                  self.orchestrator.metrics, self.presentation.metrics):
            if m is not None:
                stages[m.stage] = m.to_dict()
        return {
            "degrading": self.orchestrator.degrade.is_degrading(),
            "rolling_failure_rate": round(self.orchestrator.degrade.rolling_failure_rate(), 4),
            "stages": stages,
        }

    def clear_cache(self) -> None:
        """清除缓存：同步清理识别结果、译文、术语表与会话状态。"""
        self.cache.clear()
        self.orchestrator.glossary.terms.clear()
        self._state = None
        self._confirm = None

    def enable_retention(self, confirm: bool = False) -> bool:
        ok = self.cache.enable_retention(confirm=confirm)
        if ok:
            self._note("已开启留存（显式确认）")
        return ok

    def disable_retention(self) -> None:
        self.cache.disable_retention()

    # ── 内部：翻译阶段（质量门通过/确认继续后）──────────────────────────────
    def _translate_stage(self, state: _TaskState) -> PipelineResult:
        seq = state.seq
        if not self.access.is_current(seq):
            return self._cancelled_or_superseded(state)
        state.pending_model = None
        target = state.task.target_lang
        parents = [b for b in state.blocks if not b.is_segment]

        # 缓存键 = 图片内容哈希 + 源语种对 + 目标语种 + 版本号；同图同目标语种会话内复用
        source_langs = self._source_langs(state.blocks)
        cache_key = self.cache.make_key(state.raw_bytes, source_langs, target)
        cached = self.cache.get(cache_key) if not state.local_only else None
        if cached:
            if self._restore_from_cache(state, cached):
                state.cached = True
                return self._respond(status=STATUS_DONE, state=state,
                                     message=self._done_message(state))

        # 本地处理：不对外发送，不做翻译，只保留原文
        if state.local_only:
            for b in parents:
                state.results[b.block_id] = TranslationResult(block_id=b.block_id,
                                                              status=BlockStatus.SKIPPED.value)
            state.image_level = "ok"
            self._reassemble(state)
            self._note("本地处理模式：未对外发送任何内容")
            return self._respond(status=STATUS_DONE, state=state,
                                 message="本地处理模式：未对外发送，仅保留原文")

        # 总长度上限：超出部分不再送翻，保留原文占位并告知剩余量（C3）
        included, remaining, total = self._split_by_total_limit(parents)
        state.included_parent_ids = included
        if remaining:
            self._event("text_truncated")
            state.scope_note = "已处理 %d 块 / 剩余 %d 块" % (len(included), remaining)
            self._note("文本超出总长度上限（%d 字符）：%s，剩余部分未处理，可分段提交"
                       % (self.t.max_total_chars, state.scope_note))
        included_blocks = [b for b in state.blocks
                           if (not b.is_segment and b.block_id in included)
                           or (b.is_segment and b.parent_id in included)]
        excluded_parents = [b for b in parents if b.block_id not in included]

        # 翻译编排（白名单外发、逐块容错重试、母块拼装）
        if included_blocks:
            results, image_level = self.orchestrator.translate(
                included_blocks, target, seq, is_current=self.access.is_current)
            if not self.access.is_current(seq):
                # 取消 / 过期：结果不回填，不展示
                return self._cancelled_or_superseded(state)
            state.results.update(results)
            state.image_level = image_level
        else:
            state.image_level = "ok"

        # 超出总长度上限的块：按"块过长"失败处理，保留原文占位，可分段提交
        for b in excluded_parents:
            state.results[b.block_id] = TranslationResult(
                block_id=b.block_id, status=BlockStatus.FAILED.value,
                fail_reason="too_long", retryable=False)

        self._reassemble(state)
        # 会话内缓存（默认只在内存；开启留存才写盘）
        self.cache.put(cache_key, self._serialize_state(state))
        return self._respond(status=STATUS_DONE, state=state, message=self._done_message(state))

    # ── 内部：重新组装展示模型（保持视图/定位/展开状态）─────────────────────
    def _build_original_only_model(self, state: _TaskState) -> DisplayModel:
        """待确认时先展示原文：所有块按"无译文"占位（不启动编排）。"""
        empty: Dict[str, TranslationResult] = {}
        return self.presentation.assemble(state.blocks, empty, state.verdict)

    def _reassemble(self, state: _TaskState) -> None:
        old = state.model
        model = self.presentation.assemble(state.blocks, state.results, state.verdict,
                                           local_only=state.local_only)
        if old is not None:
            model.view = old.view
            model.active_block_id = old.active_block_id
            model.expanded = dict(old.expanded)
        state.model = model

    def _after_results_changed(self, state: _TaskState) -> None:
        # 结果变化后：重建展示模型、刷新整图级降级判定并更新缓存（同键覆盖）
        state.image_level = self._recompute_image_level(state)
        self._reassemble(state)
        source_langs = self._source_langs(state.blocks)
        cache_key = self.cache.make_key(state.raw_bytes, source_langs, state.task.target_lang)
        self.cache.put(cache_key, self._serialize_state(state))

    @staticmethod
    def _recompute_image_level(state: _TaskState) -> str:
        parents = [b for b in state.blocks if not b.is_segment]
        results = [state.results[b.block_id] for b in parents if b.block_id in state.results]
        if not results:
            return "ok"
        if any(r.status != BlockStatus.FAILED.value for r in results):
            return "ok"
        return "original_only"

    # ── 内部：单块重译（不含幂等登记，由调用方 try_begin_retry/end_retry 包裹）──
    def _retranslate_parent(self, state: _TaskState, block_id: str) -> Tuple[bool, Optional[str]]:
        block = self._find_parent(state, block_id)
        if block is None:
            return False, "未找到对应文本块：%s" % block_id
        if block.block_type in NON_READING_TYPES:
            return False, ""
        if block.sensitive:
            # 敏感块不外发：仅本地展示
            return False, message_for("sensitive_blocked")
        kids = [b for b in state.blocks if b.parent_id == block.block_id]
        subset = [block] + kids
        results, _ = self.orchestrator.translate(
            subset, state.task.target_lang, state.seq, is_current=self.access.is_current)
        if not self.access.is_current(state.seq):
            return False, ""
        state.results.update(results)
        if any(r.status in (BlockStatus.FAILED.value, BlockStatus.PARTIAL.value)
               for r in results.values()):
            return True, message_for("translate_failed")
        return True, ""

    def _set_block_results(self, state: _TaskState, block: TextBlock, status: str) -> None:
        state.results[block.block_id] = TranslationResult(block_id=block.block_id, status=status)
        for kid in [b for b in state.blocks if b.parent_id == block.block_id]:
            state.results[kid.block_id] = TranslationResult(block_id=kid.block_id, status=status)

    # ── 内部：结果/事件/响应构建 ────────────────────────────────────────────
    def _respond(self, status: str, state: _TaskState, message: str = "",
                 error_code: Optional[str] = None,
                 confirm_timeout_seconds: int = 0) -> PipelineResult:
        model = state.model if state.model is not None else state.pending_model
        return PipelineResult(
            status=status,
            task_seq=state.seq,
            target_lang=state.task.target_lang,
            error_code=error_code,
            message=message,
            events=self._collected_events(),
            notes=list(self.notes),
            verdict=state.verdict.to_dict() if state.verdict else None,
            image_level=state.image_level,
            model=model.to_dict() if model else None,
            cached=state.cached,
            confirm_timeout_seconds=confirm_timeout_seconds,
            metrics=self.health()["stages"],
        )

    def _stale_result(self, task_seq: int) -> PipelineResult:
        # 旧任务序号（已被新提交取代或已取消）：结果丢弃、不回填
        self._event("task_superseded")
        return PipelineResult(status=STATUS_SUPERSEDED, task_seq=task_seq,
                              message=message_for("task_superseded"),
                              events=self._collected_events())

    def _cancelled_or_superseded(self, state: _TaskState) -> PipelineResult:
        if self.access.is_cancelled(state.seq):
            self._event("task_cancelled")
            return self._respond(status=STATUS_CANCELLED, state=state,
                                 message=message_for("task_cancelled"))
        self._event("task_superseded")
        return self._respond(status=STATUS_SUPERSEDED, state=state,
                             message=message_for("task_superseded"))

    def _is_active(self, task_seq: int) -> bool:
        return (self._state is not None and self._state.seq == task_seq
                and self._state.model is not None and self.access.is_current(task_seq))

    def _model_for(self, task_seq: int) -> Optional[DisplayModel]:
        if self._state is None or self._state.seq != task_seq:
            return None
        return self._state.model if self._state.model is not None else self._state.pending_model

    def _done_message(self, state: _TaskState) -> str:
        if state.image_level == "original_only":
            return message_for("degraded_original_only")
        items = state.model.items if state.model else []
        if any(it.status in (BlockStatus.FAILED.value, BlockStatus.PARTIAL.value) for it in items):
            return message_for("translate_failed")
        return ""

    def _collected_events(self) -> List[str]:
        raw: List[str] = []
        for source in (self._events, self.access.events, self.recognition.events,
                       self.orchestrator.events, self.presentation.events):
            raw.extend(source)
        out: List[str] = []
        for name in raw:
            if name in EVENTS and name not in out:
                out.append(name)
        return out

    def _event(self, name: str) -> None:
        if not self._events or self._events[-1] != name:
            self._events.append(name)

    def _note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def _begin_task_scope(self) -> None:
        """新提交开始：清空上一任务的会话内事件/备注（模块指标为会话级累计，不清）。"""
        self._events = []
        self.notes = []
        self.access.events.clear()
        self.recognition.events.clear()
        self.orchestrator.events.clear()
        self.presentation.events.clear()

    def _record_sensitive_hits(self, blocks: List[TextBlock], hits: Dict[str, int]) -> None:
        if not hits:
            return
        self.privacy_metrics.sensitive_blocked += sum(
            1 for b in blocks if b.sensitive and not b.is_segment)
        for name, count in hits.items():
            self.privacy_metrics.sensitive_types[name] = \
                self.privacy_metrics.sensitive_types.get(name, 0) + count
        self._event("sensitive_blocked")
        self._note(message_for("sensitive_blocked"))

    # ── 内部：查找/切分/缓存序列化 ──────────────────────────────────────────
    @staticmethod
    def _find_parent(state: _TaskState, block_id: str) -> Optional[TextBlock]:
        return next((b for b in state.blocks if b.block_id == block_id and not b.is_segment), None)

    @staticmethod
    def _source_langs(blocks: List[TextBlock]) -> str:
        return ",".join(sorted({(b.lang or "unknown").lower() for b in blocks if not b.is_segment}))

    def _split_by_total_limit(self, parents: List[TextBlock]) -> Tuple[Set[str], int, int]:
        included: Set[str] = set()
        total = 0
        remaining = 0
        for b in sorted(parents, key=lambda x: x.reading_order):
            if total + len(b.text) <= self.t.max_total_chars:
                included.add(b.block_id)
                total += len(b.text)
            else:
                remaining += 1
        return included, remaining, total

    @staticmethod
    def _serialize_state(state: _TaskState) -> dict:
        return {
            "blocks": [b.to_dict() for b in state.blocks],
            "results": [r.to_dict() for r in state.results.values()],
            "verdict": state.verdict.to_dict() if state.verdict else None,
            "image_level": state.image_level,
        }

    def _restore_from_cache(self, state: _TaskState, data: dict) -> bool:
        try:
            blocks = [TextBlock.from_dict(b) for b in data.get("blocks", [])]
            results = {r["block_id"]: TranslationResult.from_dict(r) for r in data.get("results", [])}
            vd = data.get("verdict")
            verdict = QualityVerdict(decision=vd["decision"], avg_confidence=vd.get("avg_confidence", 0.0),
                                     reason=vd.get("reason", ""),
                                     low_conf_blocks=list(vd.get("low_conf_blocks", []))) if vd else None
        except Exception:
            return False
        if not blocks:
            return False
        state.blocks = blocks
        state.results = results
        state.verdict = verdict
        state.image_level = data.get("image_level", "ok")
        self._reassemble(state)
        self._note("命中会话缓存：同图同目标语种，直接复用已有结果")
        return True