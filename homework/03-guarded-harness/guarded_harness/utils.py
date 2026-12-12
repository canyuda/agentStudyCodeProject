"""通用小工具：规范化 JSON、哈希、路径模式匹配、原子写文件、时间与 ID。"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def canonical_json(value: Any) -> str:
    """按键递归排序后的紧凑 JSON：同一内容不论字段书写顺序，结果一致。

    用于动作指纹与存档校验和。不做任何隐式转换，遇到无法序列化的对象直接报错。
    """
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint_of(tool_name: str, arguments: Any) -> str:
    """动作指纹 = sha256(canonicalJson({name, args}))，是重复检测与写幂等判断的键。"""
    return sha256_text(canonical_json({"name": tool_name, "args": arguments}))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def glob_match(relative_path: str, patterns: Iterable[str]) -> str | None:
    """返回第一个命中的路径模式，未命中返回 None。

    语义：`dir/*` 同时匹配 dir 本身与其下所有内容；其余按 fnmatch 处理（`*` 可跨目录）。
    路径一律使用工作区相对的 posix 写法，比较区分大小写。
    """
    for pattern in patterns:
        if pattern.endswith("/*"):
            stem = pattern[:-2]
            if relative_path == stem or relative_path.startswith(stem + "/"):
                return pattern
        if fnmatch.fnmatchcase(relative_path, pattern):
            return pattern
    return None


def truncate(text: str, limit: int) -> str:
    """超长文本截断并标注；用于把观察值摘要写进状态与审计。"""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…[截断，原长 {len(text)}]"


def clip(text: str, limit: int) -> tuple[str, bool]:
    """输出边界：返回的文本总长（含截断说明）不超过 limit。超限时保留头尾各一半，中间标注省略。返回 (文本, 是否截断)。"""
    if len(text) <= limit:
        return text, False
    note = f"\n…[输出截断，原长 {len(text)} 字符]…\n"
    if len(note) >= limit:
        return note[:limit], True
    head = (limit - len(note)) // 2
    return f"{text[:head]}{note}{text[len(text) - (limit - len(note) - head):]}", True


def _fsync_dir(directory: Path) -> None:
    # 目录项也要落盘，否则 rename 之后崩溃可能丢失文件
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_json(path: Path, payload: Any) -> None:
    """先写临时文件再 rename 的原子写：读到的要么是旧内容，要么是完整的新内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def read_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def to_posix_rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()
