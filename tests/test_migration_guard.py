"""静态守卫：`app/migrations/` 里的 apply(conn) 不能提前提交外层事务。

`Database.run_migrations` 逐个迁移持有显式写事务。迁移函数直接接收原生连接时，
嵌套的 `with conn` 会提前提交事务；`conn.executescript(...)` 在 sqlite3
的 legacy 事务模式下执行前会先隐式 COMMIT，效果一样。两者都必须靠 AST 检查——
下面会看到，v42、v57 的注释里就写了 "`with conn` would commit it early" 这种
提醒别人的话，纯文本搜索会把注释也当成命中。
"""

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

# v39 及之前的已上线迁移按 AGENTS.md 保留；从 v40 开始检查事务约束。
GUARDED_FROM_VERSION = 40

_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "app" / "migrations"
_VERSION_PREFIX = re.compile(r"^v(\d+)_")


@dataclass(frozen=True)
class GuardViolation:
    """一条违规记录：哪一行、为什么不行。"""

    line: int
    reason: str


def find_transaction_guard_violations(source: str) -> list[GuardViolation]:
    """用 AST 扫描一段迁移源码，找出提前提交事务的写法。

    检查两类写法：
    - `with conn:`（或 `apply` 第一个形参的同名变量）：会把外层事务提前提交；
    - 任意 `.executescript(...)` 调用：legacy 事务模式下执行前会隐式 COMMIT。
    只认真正的语法节点，注释和字符串字面量里出现同样的文字不算数。
    """
    tree = ast.parse(source)
    param_name = _apply_first_param_name(tree)
    violations: list[GuardViolation] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if _is_name(item.context_expr, param_name):
                    violations.append(
                        GuardViolation(
                            line=node.lineno,
                            reason=(
                                f"`with {param_name}` 会把 Database.run_migrations "
                                "持有的外层事务提前提交"
                            ),
                        )
                    )
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "executescript":
                violations.append(
                    GuardViolation(
                        line=node.lineno,
                        reason="`executescript` 在 legacy 事务模式下执行前会隐式 COMMIT",
                    )
                )
    return violations


def _apply_first_param_name(tree: ast.Module) -> str:
    """找 `def apply(...)` 的第一个形参名；没有的话退回默认约定 `conn`。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "apply" and node.args.args:
            return node.args.args[0].arg
    return "conn"


def _is_name(expr: ast.expr, name: str) -> bool:
    return isinstance(expr, ast.Name) and expr.id == name


def _guarded_migration_files() -> list[Path]:
    files = []
    for path in _MIGRATIONS_DIR.glob("*.py"):
        match = _VERSION_PREFIX.match(path.stem)
        if not match:
            continue
        if int(match.group(1)) >= GUARDED_FROM_VERSION:
            files.append(path)
    return sorted(files)


def test_migration_numbers_are_unique():
    versions = {}
    for path in _MIGRATIONS_DIR.glob("v*_*.py"):
        number = int(path.name[1:].split("_", 1)[0])
        assert number not in versions, (versions.get(number), path.name)
        versions[number] = path.name


def test_migrations_from_v40_do_not_commit_transaction_early():
    messages = []
    for path in _guarded_migration_files():
        source = path.read_text(encoding="utf-8")
        for violation in find_transaction_guard_violations(source):
            messages.append(
                f"{path.name}:{violation.line} {violation.reason}"
            )
    assert not messages, "以下迁移会提前提交外层事务，违反了 apply(conn) 的约定：\n" + "\n".join(
        messages
    )


@pytest.mark.parametrize(
    ("source", "expect_hit"),
    [
        pytest.param(
            "import sqlite3\n\n"
            "def apply(conn: sqlite3.Connection) -> None:\n"
            "    with conn:\n"
            "        conn.execute('SELECT 1')\n",
            True,
            id="with-conn-should-be-caught",
        ),
        pytest.param(
            "import sqlite3\n\n"
            "def apply(conn: sqlite3.Connection) -> None:\n"
            "    conn.executescript('CREATE TABLE t(x)')\n",
            True,
            id="executescript-should-be-caught",
        ),
        pytest.param(
            "import sqlite3\n\n"
            "def apply(conn: sqlite3.Connection) -> None:\n"
            "    # Database.run_migrations owns the transaction; a nested\n"
            "    # \"with conn\" would commit it early, so don't add one.\n"
            "    note = 'conn.executescript(...) is also banned, see docstring'\n"
            "    conn.execute('SELECT 1')\n",
            False,
            id="comment-and-string-mentions-should-not-be-flagged",
        ),
    ],
)
def test_guard_only_matches_real_syntax_not_comments_or_strings(source, expect_hit):
    violations = find_transaction_guard_violations(source)
    assert bool(violations) is expect_hit


def test_interrupted_legacy_migration_rolls_back_ddl_and_can_resume(monkeypatch):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from app import migrations

    fail = True

    def first(db):
        db.execute("INSERT INTO schema_migration VALUES ('v101_first')")

    def second(db):
        with db:
            db.executescript("CREATE TABLE sample(value); INSERT INTO sample VALUES ('a;b');")
        db.execute("INSERT INTO schema_migration VALUES ('v102_second')")
        if fail:
            raise RuntimeError("interrupted")

    monkeypatch.setattr(migrations, "discover", lambda: [
        (101, "v101_first", SimpleNamespace(apply=first)),
        (102, "v102_second", SimpleNamespace(apply=second)),
    ])
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE schema_migration(version TEXT PRIMARY KEY)")
        with pytest.raises(RuntimeError, match="interrupted"):
            migrations.run_post_v15_migrations(db, ())
        assert db.execute("SELECT version FROM schema_migration").fetchall() == [("v101_first",)]
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='sample'").fetchone()
        fail = False
        migrations.run_post_v15_migrations(db, ())
        assert db.execute("SELECT value FROM sample").fetchall() == [("a;b",)]
