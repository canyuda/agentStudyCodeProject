"""Sandbox：执行边界。文件路径、敏感目录、命令白名单、超时、环境变量和输出边界都在这里强制执行。

两处调用同一套规则：Gate 在执行前做静态检查（check_*，决定放行还是拒绝），handler 执行时经
resolve_* 再做一次"真实落点"校验——防止检查通过之后现场被换成符号链接而绕过。

能力边界：这里是进程级隔离（路径校验 + 命令白名单 + 进程组），不是容器隔离。
通过白名单的命令（例如 pytest）本身可以执行任意代码，需要更强隔离时应叠加 Docker/OpenSandbox。
"""

from __future__ import annotations

import difflib
import fnmatch
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .config import SandboxPolicy
from .utils import canonical_json, clip, glob_match, sha256_bytes, sha256_text, truncate

SHELL_METACHARS = (";", "|", "&", ">", "<", "`", "$(", "${", "\n")
WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
INTERPRETER_ALIASES = {"python", "python3"}
# 让子进程的输出可复现、且不在工作区留下缓存目录（缓存目录会干扰工作区摘要）
FIXED_CHILD_ENV = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
GROUP_EMPTY_DEADLINE_S = 5.0
PREVIEW_LIMIT = 2000  # 写进审批单与审计的预览长度上限；命令行 approvals --full 给审批人看的那一份不截断
MATCH_LINE_CHARS = 200  # 搜索结果里每条匹配最多显示的字符数：更长的行只显示匹配位置附近的一段
MATCH_CONTEXT_BEFORE = 40  # 长行的这一段里，匹配位置之前保留多少字符
# 读工具的输出达到统一上限（policy.sandbox.max_output_chars）时给模型的说明
READ_CAP_NOTE = "…[输出达到上限（{limit} 字符）：下次从 start_line={next} 继续读取]"
LONG_LINE_NOTE = "…[输出达到上限（{limit} 字符）：第 {line} 行共 {length} 字符，只显示了它的开头；后面的行从 start_line={next} 开始读]"
LAST_LINE_NOTE = "…[输出达到上限（{limit} 字符）：第 {line} 行共 {length} 字符，只显示了它的开头；它已经是最后一行]"
LIST_CAP_NOTE = "…[共 {total} 项，输出达到上限，仅显示前 {count} 项]"
SEARCH_CAP_NOTE = "…[匹配过多，输出达到上限，仅显示前 {count} 条；请缩小范围或换更具体的关键词]"
ROW_PREFIX_WIDTH = 7  # 带行号的正文里，行号与分隔符占的字符数（"    1| "：5 位行号 + "| "）
CAP_MARK = "输出达到上限"  # 读工具自己做的截断都带这句说明


class SandboxViolation(Exception):
    """越界：rule 是规则码，message 是给模型和人看的说明。"""

    def __init__(self, rule: str, message: str, *, real_path: str | None = None) -> None:
        super().__init__(message)
        self.rule = rule
        self.real_path = real_path


class CancelSignal:
    """取消信号：进程内 Event + 跨进程标记文件。两条路径都能让真实执行停下来。

    标记文件里记下"谁、什么时候、为什么"请求取消：驱动进程在安全边界读到后写进审计与状态迁移记录。
    """

    def __init__(self, marker: Path) -> None:
        self.marker = Path(marker)
        self._event = threading.Event()

    def request(self, note: str = "") -> None:
        self._event.set()
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(note, encoding="utf-8")

    def clear(self) -> None:
        self._event.clear()
        self.marker.unlink(missing_ok=True)

    def is_set(self) -> bool:
        return self._event.is_set() or self.marker.exists()

    def note(self) -> str:
        return self.marker.read_text(encoding="utf-8") if self.marker.exists() else ""


def write_marker(path: Path, text: str = "") -> None:
    """跨进程的控制标记（暂停请求等）：原子写，内容由读取方解释。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_marker(path: Path) -> str | None:
    """标记存在时返回其内容，否则 None（一次读取，不与写入方竞争）。"""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def around_match(line: str, index: int) -> str:
    """匹配所在的那一行：短行原样给出（去掉首尾空白）；长行只给出匹配位置附近的一段，并用省略号标明被省略的部分。"""
    stripped = line.strip()
    if len(stripped) <= MATCH_LINE_CHARS:
        return stripped
    start = max(0, min(index - MATCH_CONTEXT_BEFORE, len(line) - MATCH_LINE_CHARS))
    return ("…" if start else "") + line[start : start + MATCH_LINE_CHARS] + ("…" if start + MATCH_LINE_CHARS < len(line) else "")


def _listing(path: str, names: list[str], limit: int) -> str:
    """目录列表的响应文本：表头、（截断说明）、排在前面且放得下的条目，总长不超过统一上限 limit。"""
    header = f"[{path}] 共 {len(names)} 项"

    def tail(count: int) -> str:  # 没有全部显示时，表头下面跟一句说明
        return "" if count == len(names) else f"\n{LIST_CAP_NOTE.format(total=len(names), count=count)}"

    count, size = 0, len(header)
    while count < len(names) and size + 1 + len(names[count]) + len(tail(count + 1)) <= limit:
        count, size = count + 1, size + 1 + len(names[count])
    return "\n".join([header + tail(count), *names[:count]])


@dataclass(frozen=True)
class Check:
    """一次静态检查的结论：ok=False 时 rule/message 说明被哪条规则拒绝。"""

    ok: bool
    rule: str
    message: str
    real_path: str | None = None
    argv: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReadOutcome:
    path: str
    start_line: int
    end_line: int
    total_lines: int


@dataclass(frozen=True)
class WriteOutcome:
    path: str
    created: bool
    bytes_written: int
    sha256: str


@dataclass(frozen=True)
class CommandResult:
    """命令的完整结果。timed_out / cancelled 时 exit_code 为 None：没有得到完整结果，不能当作通过证据。"""

    argv: tuple[str, ...]
    exit_code: int | None
    timed_out: bool
    cancelled: bool
    duration_s: float
    stdout: str
    stderr: str
    truncated: bool

    @property
    def command_text(self) -> str:
        """命令的展示形式：解释器还原成别名。回给模型、记进证据的是它，不带着宿主机的绝对路径。"""
        shown = ("python", *self.argv[1:]) if self.argv and self.argv[0] == sys.executable else self.argv
        return " ".join(shlex.quote(part) for part in shown)


class Sandbox:
    def __init__(self, root: Path, policy: SandboxPolicy, *, writable: Sequence[str], cancel: CancelSignal | None = None) -> None:
        self.root = Path(root).resolve()
        self.policy = policy
        self.writable = tuple(writable)  # 任务给出的允许写入范围（写拒绝优先于它）
        self.cancel = cancel

    # ---------- 路径 ----------

    def check_path(self, path: Any, *, write: bool) -> Check:
        """静态检查，不抛异常；Gate 用它决定放行还是拒绝。"""
        try:
            real = self.resolve_path(path, write=write)
        except SandboxViolation as exc:
            return Check(False, exc.rule, str(exc), exc.real_path)
        rule = "PATH_WRITABLE" if write else "PATH_READABLE"
        return Check(True, rule, "路径在工作区允许范围内", real.relative_to(self.root).as_posix())

    def resolve_path(self, path: Any, *, write: bool) -> Path:
        """解析到真实落点并校验，越界抛 SandboxViolation。返回解析符号链接之后的真实路径。"""
        if not isinstance(path, str) or not path.strip():
            raise SandboxViolation("PATH_INVALID", "路径必须是非空字符串")
        given = path.strip()
        if PurePosixPath(given).is_absolute() or given.startswith("~") or WINDOWS_DRIVE.match(given):
            raise SandboxViolation("PATH_NOT_RELATIVE", f"路径必须是工作区相对路径: {path!r}")

        # 第一层：字面归一化后必须仍在工作区内（拦住 artifacts/../../.env）
        lexical = Path(os.path.normpath(self.root / given))
        if not lexical.is_relative_to(self.root):
            raise SandboxViolation("PATH_OUT_OF_WORKSPACE", f"路径逃逸出工作区: {path!r}")

        # 第二层：真实落点。最近存在的祖先做 realpath，再接回不存在的余下部分（拦住符号链接逃逸）
        real = self._canonical(lexical)
        if not real.is_relative_to(self.root):
            raise SandboxViolation("PATH_OUT_OF_WORKSPACE", f"符号链接指向工作区之外: {path!r} -> {real}", real_path=str(real))

        rel = real.relative_to(self.root).as_posix()
        protected = glob_match(rel, self.policy.protected_paths)
        if protected is not None:
            action = "写入" if write else "读取"
            raise SandboxViolation("PATH_PROTECTED", f"受保护路径，禁止{action}: {path!r}（命中规则 {protected}）")
        if write and glob_match(rel, self.writable) is None:
            allowed = ", ".join(self.writable)
            raise SandboxViolation("PATH_WRITE_DENIED", f"该路径不在允许写入的范围内: {path!r}（允许: {allowed}）")
        return real

    def _canonical(self, path: Path) -> Path:
        missing: list[str] = []
        current = path
        while not current.exists() and not current.is_symlink() and current != current.parent:
            missing.append(current.name)
            current = current.parent
        return Path(os.path.realpath(current)).joinpath(*reversed(missing))

    def is_ignored(self, relative_path: str) -> bool:
        return glob_match(relative_path, self.policy.ignored_paths) is not None

    # ---------- 工作区视图（摘要、哈希） ----------

    def _walk_files(self):
        """遍历工作区内可见的普通文件，产出 (真实路径, 相对路径)。被忽略、受保护或越界的文件不出现。"""
        protected = self.policy.protected_paths
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            here = Path(dirpath)
            prefix = "" if here == self.root else here.relative_to(self.root).as_posix() + "/"

            def visible(name: str) -> bool:
                rel = prefix + name
                return not self.is_ignored(rel) and glob_match(rel, protected) is None

            dirnames[:] = sorted(name for name in dirnames if visible(name))
            for name in sorted(filenames):
                if not visible(name):
                    continue
                real = self._canonical(here / name)
                if not real.is_relative_to(self.root):
                    continue
                if glob_match(real.relative_to(self.root).as_posix(), protected) is not None:
                    continue
                yield real, prefix + name

    def file_hashes(self, include: Sequence[str] | None = None) -> dict[str, str]:
        """工作区（或指定范围）内每个文件的内容哈希：工作区摘要与变更范围都基于它。"""
        hashes: dict[str, str] = {}
        for real, rel in self._walk_files():
            if include is not None and glob_match(rel, include) is None:
                continue
            try:
                hashes[rel] = sha256_bytes(real.read_bytes())
            except OSError:
                continue  # 读取期间被删除等瞬时情况：下一次计算会反映出来
        return hashes

    def digest(self, include: Sequence[str] | None = None) -> str:
        return sha256_text(canonical_json(sorted(self.file_hashes(include).items())))

    def workspace_digest(self) -> str:
        return self.digest()

    def changed_paths(self, baseline: dict[str, str]) -> list[str]:
        """相对运行开始时的新增与修改文件（删除不算：本作业没有删除工具）。"""
        current = self.file_hashes()
        return sorted(rel for rel, digest in current.items() if baseline.get(rel) != digest)

    # ---------- 读 ----------

    def read_lines(self, path: str, *, start_line: int = 1, max_lines: int = 200) -> tuple[str, ReadOutcome]:
        """按行读取。行数受 start_line / max_lines 约束，整条响应的长度受统一输出上限约束（见 _render_lines）。"""
        real = self.resolve_path(path, write=False)
        rel = real.relative_to(self.root).as_posix()
        if real.is_dir():
            raise SandboxViolation("PATH_IS_DIRECTORY", f"{path!r} 是目录，请用 list_dir 查看", real_path=rel)
        if not real.is_file():
            raise SandboxViolation("PATH_NOT_FOUND", f"文件不存在: {path!r}", real_path=rel)
        data = real.read_bytes()
        if b"\0" in data[:8000]:
            raise SandboxViolation("BINARY_FILE", f"{path!r} 是二进制文件，无法按文本读取", real_path=rel)
        lines = data.decode("utf-8", errors="replace").splitlines()
        start = max(start_line, 1)
        window = list(enumerate(lines[start - 1 : start - 1 + max_lines], start=start))
        text, shown_until = self._render_lines(rel, total=len(lines), start=start, window=window)
        return text, ReadOutcome(path=rel, start_line=start, end_line=shown_until, total_lines=len(lines))

    def _render_lines(self, rel: str, *, total: int, start: int, window: list[tuple[int, str]]) -> tuple[str, int]:
        """把要显示的那一段行渲染成带行号的文本。返回 (文本, 实际显示到的行号；一行都没显示时等于 start)。

        表头、正文、说明加起来不超过统一输出上限（policy.sandbox.max_output_chars）：
        - 装不下的行完整地留给下一次读取，末尾说明从哪一行接着读；
        - 窗口的第一行就整行放不下（超长行，或者放得下整行却放不下说明）：只显示它的开头，并说明这一行有多长。
          不这样做的话，模型按提示从同一行重读会得到一模一样的结果。
        上限小到连表头带说明都放不下时，已经截不出有意义的内容，由 Gate 的统一边界兜底。
        """
        if not window:
            return f"[{rel} | 共 {total} 行，没有第 {start} 行：文件已经读完]", start
        limit = self.policy.max_output_chars

        def header(shown_until: int) -> str:
            return f"[{rel} | 共 {total} 行，显示第 {start}-{shown_until} 行]"

        size = len(header(window[-1][0])) + 1  # 表头先按最宽的情况（行号最大时）占位，另加它后面的换行符
        rows: list[str] = []
        shown_until = start
        cut: tuple[int, str] | None = None  # 第一行放不下的内容行
        for index, (number, line) in enumerate(window):
            row = f"{number:>5}| {line}"
            # 接收这一行的前提：它后面如果还要跟一句"到此为止，从下一行接着读"，那句话也放得下
            tail = 0 if index == len(window) - 1 else 1 + len(READ_CAP_NOTE.format(limit=limit, next=number + 1))
            if size + len(row) + tail > limit:
                cut = (number, line)
                break
            rows.append(row)
            shown_until, size = number, size + len(row) + 1
        if cut is None:
            return "\n".join([header(shown_until), *rows]), shown_until
        number, line = cut
        if rows:  # 前面的行已经占了一部分：这一行完整地留给下一次读取
            return "\n".join([header(shown_until), *rows, READ_CAP_NOTE.format(limit=limit, next=number)]), shown_until
        footer = (LAST_LINE_NOTE if number == total else LONG_LINE_NOTE).format(limit=limit, line=number, length=len(line), next=number + 1)
        room = limit - size - 1 - len(footer) - ROW_PREFIX_WIDTH  # 扣掉表头、换行、说明和行号之后，这一行还能显示多少字符
        if room > 0:
            rows.append(f"{number:>5}| {line[:room]}")
            shown_until = number
        return "\n".join([header(shown_until), *rows, footer]), shown_until

    def list_dir(self, path: str = ".") -> str:
        """列目录。条目过多时只显示排在前面的一部分（按名称排序），并在表头下方标明。"""
        real = self.resolve_path(path, write=False)
        if not real.is_dir():
            raise SandboxViolation("PATH_NOT_DIRECTORY", f"{path!r} 不是目录", real_path=real.relative_to(self.root).as_posix())
        entries = sorted(real.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
        names: list[str] = []
        for entry in entries:
            rel = entry.relative_to(self.root).as_posix()
            if self.is_ignored(rel) or glob_match(rel, self.policy.protected_paths) is not None:
                continue
            names.append(entry.name + ("/" if entry.is_dir() else ""))
        return _listing(path, names, self.policy.max_output_chars)

    def _iter_matches(self, query: str, pattern: str) -> Iterator[str]:
        """全部匹配，按 文件:行号: 内容 的形式逐条产出；只搜可见文件。"""
        for real, rel in self._walk_files():
            if not fnmatch.fnmatchcase(rel, pattern) or real.stat().st_size > 1_000_000:
                continue
            try:
                text = real.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                index = line.find(query)
                if index >= 0:
                    yield f"{rel}:{number}: {around_match(line, index)}"

    def search(self, query: str, pattern: str = "*") -> list[str]:
        """按子串逐行搜索（区分大小写）。全部匹配加起来不超过统一输出上限，匹配过多时截断并标明。"""
        limit = self.policy.max_output_chars
        matches: list[str] = []
        size = 0  # 已收下的匹配的长度之和（每条另计一个换行符）
        for match in self._iter_matches(query, pattern):
            if size + len(match) + 1 + len(SEARCH_CAP_NOTE.format(count=len(matches) + 1)) > limit:
                return [*matches, SEARCH_CAP_NOTE.format(count=len(matches))]  # 再收这一条，之后就连说明都放不下了
            matches.append(match)
            size += len(match) + 1
        return matches

    # ---------- 写 ----------

    def write_preview(self, path: str, content: str, *, limit: int | None = PREVIEW_LIMIT) -> str:
        """给审批人看的变更预览：已有文件给出 unified diff，新文件给出带 + 号的全文——两种情况都看得到实际要写入的内容。

        limit 限制预览长度：写进审批单与审计的那一份要短；命令行给审批人看的那一份传 None，不截断。
        """

        def shown(text: str) -> str:
            return text if limit is None else truncate(text, limit)

        try:
            real = self.resolve_path(path, write=True)
        except SandboxViolation:
            return f"写入 {path}（{len(content.splitlines())} 行）"
        lines = content.splitlines()
        if not real.is_file():
            body = "".join(f"+{line}\n" for line in lines)
            return shown(f"新建文件 {path}（{len(lines)} 行）：\n{body}".rstrip("\n"))
        before = real.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        after = content.splitlines(keepends=True)
        diff = "".join(difflib.unified_diff(before, after, fromfile=f"a/{path}", tofile=f"b/{path}", n=2))
        return shown(diff.strip() or "（内容无变化）")

    def write_text(self, path: str, content: str) -> WriteOutcome:
        real = self.resolve_path(path, write=True)  # 执行时再做一次真实落点校验
        if real.exists() and real.is_dir():
            raise SandboxViolation("PATH_IS_DIRECTORY", f"{path!r} 是目录，不能当作文件写入")
        real.parent.mkdir(parents=True, exist_ok=True)
        created = not real.exists()
        data = content.encode("utf-8")
        # O_NOFOLLOW：目标位置若被换成符号链接，打开直接失败而不是写穿到别处
        descriptor = os.open(real, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())  # 先落盘再向上报告成功：报告成功时内容一定已在磁盘上
        return WriteOutcome(path=real.relative_to(self.root).as_posix(), created=created, bytes_written=len(data), sha256=sha256_bytes(data))

    # ---------- 命令 ----------

    def check_command(self, command: Any) -> Check:
        """静态检查，不抛异常；Gate 用它决定放行还是拒绝。"""
        try:
            argv = self.parse_command(command)
        except SandboxViolation as exc:
            return Check(False, exc.rule, str(exc))
        return Check(True, "COMMAND_ALLOWED", "命令在白名单内", argv=argv)

    def parse_command(self, command: Any) -> tuple[str, ...]:
        """命令字符串 → argv。不经过 shell；白名单外的命令抛 SandboxViolation。"""
        if not isinstance(command, str) or not command.strip():
            raise SandboxViolation("COMMAND_INVALID", "命令必须是非空字符串")
        if "\n" in command or "\r" in command:
            # 换行在 shlex 里等同于空格：不拒绝的话，"允许的命令 + 换行 + 另一条命令"会按前缀匹配被放行
            raise SandboxViolation("COMMAND_SHELL_SYNTAX", "命令必须是单行（这里不经过 shell 执行）")
        try:
            argv = tuple(shlex.split(command))
        except ValueError as exc:
            raise SandboxViolation("COMMAND_MALFORMED", f"命令无法解析: {exc}") from exc
        if not argv:
            raise SandboxViolation("COMMAND_INVALID", "命令为空")
        for token in argv:
            if any(metachar in token for metachar in SHELL_METACHARS):
                raise SandboxViolation("COMMAND_SHELL_SYNTAX", f"不允许 shell 语法（这里不经过 shell 执行）: {token!r}")
        for token in argv[1:]:
            if token.startswith("/") or "../" in token or token == "..":
                raise SandboxViolation("COMMAND_PATH_OUTSIDE", f"命令参数不能引用工作区之外的路径: {token!r}")
        for rule in self.policy.commands:
            prefix = tuple(rule.argv_prefix)
            if argv[: len(prefix)] == prefix:
                return self._pin_interpreter(argv)
        allowed = "; ".join(" ".join(rule.argv_prefix) for rule in self.policy.commands) or "（未配置）"
        raise SandboxViolation("COMMAND_NOT_ALLOWED", f"命令不在白名单内: {command!r}。允许的命令前缀: {allowed}")

    @staticmethod
    def _pin_interpreter(argv: tuple[str, ...]) -> tuple[str, ...]:
        # 把 python/python3 固定到当前解释器：不依赖子进程的 PATH
        if argv[0] in INTERPRETER_ALIASES:
            return (sys.executable, *argv[1:])
        return argv

    def child_env(self) -> dict[str, str]:
        """子进程环境：只继承白名单变量。宿主里的 API key、token 等一律不透传。"""
        env = {name: os.environ[name] for name in self.policy.env_allowlist if name in os.environ}
        return {**env, **FIXED_CHILD_ENV}

    def run_command(self, command: str) -> CommandResult:
        """统一执行入口：执行前再过一次白名单，然后在新进程组里运行。"""
        argv = self.parse_command(command)
        return self._spawn(argv, self.policy.command_timeout_s)

    def _spawn(self, argv: tuple[str, ...], timeout_s: float) -> CommandResult:
        cap = self.policy.max_output_chars * 4  # 按字节截断，解码后再按字符裁剪
        stdout, stderr = bytearray(), bytearray()
        # start_new_session=True：新建进程组（setsid），之后可以整组发信号，连同子孙进程一起终止
        process = subprocess.Popen(
            argv,
            cwd=self.root,
            env=self.child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        readers = [
            threading.Thread(target=self._drain, args=(stream, buffer, cap), daemon=True)
            for stream, buffer in ((process.stdout, stdout), (process.stderr, stderr))
        ]
        for reader in readers:
            reader.start()

        started = time.monotonic()
        deadline = started + timeout_s
        timed_out = cancelled = False
        try:
            while process.poll() is None:
                if self.cancel is not None and self.cancel.is_set():
                    cancelled = True
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                time.sleep(0.05)  # 轮询：让取消与超时都能及时作用到真实进程
        except BaseException:
            # 等待途中被硬中断（例如 KeyboardInterrupt）：先把整个进程组真正终止，再把异常原样抛出
            self._terminate_group(process)
            raise

        if timed_out or cancelled:
            self._terminate_group(process)
        process.wait()
        for reader in readers:
            reader.join(timeout=GROUP_EMPTY_DEADLINE_S)

        out, out_truncated = clip(stdout.decode("utf-8", errors="replace"), self.policy.max_output_chars)
        err, err_truncated = clip(stderr.decode("utf-8", errors="replace"), self.policy.max_output_chars)
        return CommandResult(
            argv=argv,
            exit_code=None if (timed_out or cancelled) else process.returncode,
            timed_out=timed_out,
            cancelled=cancelled,
            duration_s=round(time.monotonic() - started, 3),
            stdout=out,
            stderr=err,
            truncated=out_truncated or err_truncated or len(stdout) >= cap or len(stderr) >= cap,
        )

    @staticmethod
    def _drain(stream, buffer: bytearray, cap: int) -> None:
        # 持续读走输出，避免管道写满导致子进程阻塞；超过上限的部分丢弃
        while True:
            chunk = stream.read(65536)
            if not chunk:
                return
            room = cap - len(buffer)
            if room > 0:
                buffer.extend(chunk[:room])

    def _terminate_group(self, process: subprocess.Popen) -> None:
        """真实终止整个进程组：先 SIGTERM，宽限期后 SIGKILL，最后确认组内已无存活进程。

        只停止等待是不够的：子进程及其派生的孙进程必须真的结束，否则测试还在跑、文件还在被写。
        """
        pgid = process.pid  # 新会话的组长就是它自己
        self._signal_group(pgid, signal.SIGTERM)
        try:
            process.wait(timeout=self.policy.kill_grace_s)
        except subprocess.TimeoutExpired:
            pass
        # 组长退了也不代表组清空了：忽略 SIGTERM 的孙进程还在，整组 SIGKILL 兜底
        self._signal_group(pgid, signal.SIGKILL)
        process.wait()
        deadline = time.monotonic() + GROUP_EMPTY_DEADLINE_S
        while time.monotonic() < deadline:
            try:
                os.killpg(pgid, 0)  # 信号 0：只探测组内是否还有进程
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            time.sleep(0.02)
        raise SandboxViolation("PROCESS_GROUP_ALIVE", f"进程组 {pgid} 在终止后仍存活")

    @staticmethod
    def _signal_group(pgid: int, signum: int) -> None:
        try:
            os.killpg(pgid, signum)
        except ProcessLookupError:
            pass

