"""代码理解任务的文档核对：说明文档是不是"对着代码写出来的"，由程序拿真实代码来核对。

核对的事实全部从样例仓库的源码里读出来，这里不另抄一份：
1. 文件：src/demo_auth 下每个源文件都被提到；文档里引用的 .py / .md 路径都真实存在。
2. 函数：每个顶层函数都以"模块.函数"的形式被提到；文档里写的"模块.xxx"必须在那个模块里真实存在。
3. 调用链：代码里"模块内函数 A 调用模块内函数 B"的每一条边，文档里都要有一行按 A、B 的顺序提到两者。
4. 数字：代码里定义并被使用的数值常量、以及与 len(...) 比较的数值，文档里都要出现。
5. 错误信息：代码里 raise 的每条错误信息，文档里都要原样出现。
6. 边界比较：函数 return 里的比较表达式，原文要出现在文档里。
7. 测试：文档里提到的每个 test_* 都必须真实存在。

集成测试与 scripts/make_records.py 的离线演练共用这一份核对。
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

PACKAGE = Path("src") / "demo_auth"
TESTS = Path("tests")
PATH_LIKE = re.compile(r"[A-Za-z0-9_./\-]+\.(?:py|md)")
Number = int | float


@dataclass(frozen=True)
class CodeFacts:
    """说明文档必须讲对的事实。"""

    files: tuple[str, ...]  # 源文件的工作区相对路径
    functions: dict[str, tuple[str, ...]]  # 模块 → 顶层函数
    members: dict[str, frozenset[str]]  # 模块 → 顶层名称（函数、类、常量）
    locals: dict[str, frozenset[str]]  # 模块 → 模块里出现过的其他名字（参数、局部变量、对象属性）
    calls: frozenset[tuple[str, str]]  # (调用方函数, 被调用的模块内函数)
    numbers: tuple[Number, ...]
    messages: tuple[str, ...]  # raise 的错误信息
    comparisons: tuple[str, ...]  # return 里的比较表达式原文
    tests: frozenset[str]


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


def _assignments(tree: ast.Module) -> dict[str, ast.expr]:
    """模块级的"名称 = 表达式"。"""
    assigned: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            assigned[node.target.id] = node.value
    return assigned


def _readable_number(node: ast.expr) -> Number | None:
    """常量表达式里给人读的那个数：100_000 是 100000；30 * 60 是 30（文档里写的是"30 分钟"）。"""
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        return _readable_number(node.left)
    return None


def _called_name(call: ast.Call) -> str | None:
    """被调用函数的简单名字：verify_password(...) 与 session.issue_session(...) 都记作函数名。"""
    if isinstance(call.func, ast.Name):
        return call.func.id
    return call.func.attr if isinstance(call.func, ast.Attribute) else None


def _test_names(workspace: Path) -> frozenset[str]:
    return frozenset(
        node.name
        for path in sorted((workspace / TESTS).rglob("test_*.py"))
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef)
    )


def _local_names(tree: ast.Module) -> frozenset[str]:
    """模块里除顶层名称之外出现的名字：参数、局部变量、对象的属性。
    文档里的 session.expires_at 里，session 是 is_active 的参数而不是模块，不能当成"模块里不存在的成员"。"""
    stored = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    arguments = {node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    return frozenset(stored | arguments | attributes)


def read_facts(workspace: Path) -> CodeFacts:
    """从样例仓库的源码里读出说明文档必须讲对的事实。"""
    paths = sorted(path for path in (workspace / PACKAGE).glob("*.py") if path.stem != "__init__")
    trees = {path.stem: ast.parse(path.read_text(encoding="utf-8")) for path in paths}
    functions = {module: _functions(tree) for module, tree in trees.items()}
    inner = set().union(*functions.values())  # 这几个模块自己定义的函数
    calls, numbers, messages, comparisons = set(), set(), set(), set()
    for module, tree in trees.items():
        used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        for name, value in _assignments(tree).items():
            if name.isupper() and name in used:  # 定义了却没有用到的常量，文档不必提
                number = _readable_number(value)
                if number is not None:
                    numbers.add(number)
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                sides = [node.left, *node.comparators]
                if any(isinstance(side, ast.Call) and _called_name(side) == "len" for side in sides):
                    numbers.update(side.value for side in sides if isinstance(side, ast.Constant) and type(side.value) in (int, float))
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args:
                message = node.exc.args[0]
                if isinstance(message, ast.Constant) and isinstance(message.value, str):
                    messages.add(message.value)
        for function in functions[module].values():
            for node in ast.walk(function):
                if isinstance(node, ast.Call):
                    name = _called_name(node)
                    if name in inner and name != function.name:
                        calls.add((function.name, name))
                if isinstance(node, ast.Return) and isinstance(node.value, ast.Compare):
                    comparisons.add(ast.unparse(node.value))
    members = {
        module: frozenset({*_functions(tree), *_assignments(tree), *(node.name for node in tree.body if isinstance(node, ast.ClassDef))})
        for module, tree in trees.items()
    }
    return CodeFacts(
        files=tuple(path.relative_to(workspace).as_posix() for path in paths),
        functions={module: tuple(sorted(names)) for module, names in functions.items()},
        members=members,
        locals={module: _local_names(tree) for module, tree in trees.items()},
        calls=frozenset(calls),
        numbers=tuple(sorted(numbers)),
        messages=tuple(sorted(messages)),
        comparisons=tuple(sorted(comparisons)),
        tests=_test_names(workspace),
    )


def _mentions_number(text: str, number: Number) -> bool:
    digits = str(number)
    pattern = r"(?<![\d_])" + r"_?".join(re.escape(digit) for digit in digits) + r"(?![\d_])"  # 100000 与 100_000 都算
    return re.search(pattern, text) is not None


def flow_document_checks(text: str, workspace: Path) -> list[str]:
    """返回说明文档与真实代码不一致或缺漏的地方；空列表表示核对通过。"""
    facts = read_facts(workspace)
    problems: list[str] = []
    problems += [f"没有提到源文件 {path}" for path in facts.files if path not in text and Path(path).name not in text]
    known_names = {path.name for path in workspace.rglob("*") if path.is_file()}
    references = sorted(set(PATH_LIKE.findall(text)))
    problems += [f"引用了不存在的文件 {match}" for match in references if not (workspace / match).is_file() and Path(match).name not in known_names]
    prose = PATH_LIKE.sub(" ", text)  # 去掉文件名：password.py 里的 .py 不是"模块的成员"
    for module, names in facts.functions.items():
        problems += [f"没有提到函数 {module}.{name}" for name in names if f"{module}.{name}" not in prose]
        used = set(re.findall(rf"(?<![\w.]){re.escape(module)}\.(\w+)", prose))
        problems += [f"{module}.{name} 在代码里不存在" for name in sorted(used - facts.members[module] - facts.locals[module])]
    for caller, callee in sorted(facts.calls):
        if not any(caller in line and callee in line[line.index(caller) :] for line in text.splitlines()):
            problems.append(f"调用链没有讲对：代码里 {caller} 调用了 {callee}，需要有一行按这个顺序提到两者")
    problems += [f"没有提到代码里的数值 {number}" for number in facts.numbers if not _mentions_number(text, number)]
    problems += [f"没有原样写出错误信息 {message!r}" for message in facts.messages if message not in text]
    problems += [f"没有写出边界比较 {comparison}" for comparison in facts.comparisons if comparison not in text]
    problems += [f"测试 {name} 不存在" for name in sorted(set(re.findall(r"\btest_\w+", prose)) - facts.tests)]  # 用去掉路径之后的文本：tests/test_session.py 不是测试名
    return problems
