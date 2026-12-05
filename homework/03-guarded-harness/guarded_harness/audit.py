"""append-only 审计日志：一行一条事件的 JSONL，带哈希链。

只提供追加与读取，不提供修改和删除；每条记录带 rule / decision / actor / tool_call_id，
能按 run_id、tool_call_id 还原"一次调用为什么被放行或拒绝"的完整决策链。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .utils import canonical_json, sha256_text, utc_now_iso

GENESIS_HASH = "0" * 64


class AuditEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    seq: int
    ts: str
    run_id: str
    event: str
    actor: str
    decision: str
    rule: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    step: int | None = None
    fingerprint: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    prev_hash: str
    hash: str


class AuditLog:
    """一个 run 一个日志文件。写入即 flush + fsync，进程被杀也不会丢失已确认的事件。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq = 0
        self._prev_hash = GENESIS_HASH
        self.repaired_tail_bytes = self._drop_partial_tail()
        last = self._read_all()[-1] if self.path.exists() else None
        if last is not None:
            self._seq, self._prev_hash = last.seq, last.hash

    def _drop_partial_tail(self) -> int:
        """进程在写入途中被杀，可能留下半行。完整的事件一定以换行结尾并已 fsync；
        去掉末尾这半行（它从未被确认过），否则下一条追加会接在它后面继续破坏日志。"""
        if not self.path.exists() or self.path.stat().st_size == 0:
            return 0
        with open(self.path, "rb+") as handle:
            data = handle.read()
            if data.endswith(b"\n"):
                return 0
            cut = data.rfind(b"\n") + 1  # 保留到最后一个完整事件；一行完整事件都没有就清零
            handle.truncate(cut)
            handle.flush()
            os.fsync(handle.fileno())
            return len(data) - cut

    def append(
        self,
        *,
        run_id: str,
        event: str,
        actor: str,
        decision: str,
        rule: str | None = None,
        tool_call_id: str | None = None,
        tool_name: str | None = None,
        step: int | None = None,
        fingerprint: str | None = None,
        **details: Any,
    ) -> AuditEvent:
        with self._lock:
            body = {
                "seq": self._seq + 1,
                "ts": utc_now_iso(),
                "run_id": run_id,
                "event": event,
                "actor": actor,
                "decision": decision,
                "rule": rule,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "step": step,
                "fingerprint": fingerprint,
                "details": details,
                "prev_hash": self._prev_hash,
            }
            digest = sha256_text(canonical_json(body))
            record = AuditEvent(**body, hash=digest)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(canonical_json(record.model_dump(mode="json")) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            self._seq, self._prev_hash = record.seq, record.hash
            return record

    def _read_all(self) -> list[AuditEvent]:
        events: list[AuditEvent] = []
        with open(self.path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    events.append(AuditEvent.model_validate(json.loads(line)))
        return events

    def events(self, run_id: str | None = None) -> list[AuditEvent]:
        """按追加顺序返回事件；可按 run_id 过滤。"""
        with self._lock:
            return [event for event in self._read_all() if run_id in (None, event.run_id)]

    def trace(self, run_id: str, tool_call_id: str | None = None) -> list[AuditEvent]:
        """还原决策链：某次 run（可进一步限定到某个 tool_call_id）的全部相关事件。"""
        return [
            event
            for event in self.events(run_id)
            if tool_call_id is None or event.tool_call_id == tool_call_id
        ]

    def verify(self) -> list[int]:
        """校验哈希链，返回断链或被改写记录的 seq；空列表表示完整。"""
        broken: list[int] = []
        with self._lock:
            previous = GENESIS_HASH
            for event in self._read_all():
                body = event.model_dump(mode="json", exclude={"hash"})
                expected = sha256_text(canonical_json(body))
                if event.prev_hash != previous or event.hash != expected:
                    broken.append(event.seq)
                previous = event.hash
        return broken

    @property
    def watermark(self) -> int:
        return self._seq
