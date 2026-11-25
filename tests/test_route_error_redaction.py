"""app/routes 下把异常原文塞进 HTTPException 前，必须先过 redact_sensitive。

三层校验：
1. 静态扫描 app/routes/*.py 的源码，禁止再出现 ``HTTPException(..., str(x))``
   这种把异常原样回传的写法（位置参数或 ``detail=`` 关键字参数都算）。
2. 自检这套 AST 扫描本身：给几个已知会/不会命中的样例源码，确认扫描器抓得住、
   不会误伤 ``redacted_http_error(...)`` 或写死的中文文案。
3. 行为测试：真的让某个路由的底层调用抛出一个带敏感字段的异常，断言响应
   ``detail`` 里已经看不到原文。
"""

import ast
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

import app.main as main

ROUTES_DIR = Path(__file__).resolve().parents[1] / "app" / "routes"


def _is_str_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "str"
    )


def _find_raw_str_http_exceptions(source: str) -> list[int]:
    """返回 ``source`` 里所有把 ``str(...)`` 直接塞进 HTTPException 的行号。"""
    tree = ast.parse(source)
    violations: list[int] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "HTTPException"
        ):
            continue
        if any(_is_str_call(arg) for arg in node.args):
            violations.append(node.lineno)
            continue
        for keyword in node.keywords:
            if keyword.arg == "detail" and _is_str_call(keyword.value):
                violations.append(node.lineno)
                break
    return violations


def test_no_route_passes_raw_exception_text_into_http_exception():
    """25 处历史违规修完之后，这条守着不再有新的漏网之鱼。"""
    offenders: list[str] = []
    for path in sorted(ROUTES_DIR.glob("*.py")):
        violations = _find_raw_str_http_exceptions(path.read_text(encoding="utf-8"))
        offenders.extend(f"{path}:{lineno}" for lineno in violations)
    assert not offenders, "以下位置把异常原文直接回传给了前端，请改用 redacted_http_error：\n" + "\n".join(offenders)


def test_ast_scan_catches_positional_and_keyword_str_calls():
    source = (
        "from fastapi import HTTPException\n"
        "def handler(exc):\n"
        "    raise HTTPException(400, str(exc)) from None\n"
    )
    assert _find_raw_str_http_exceptions(source) == [3]


def test_ast_scan_catches_detail_keyword_form():
    source = (
        "from fastapi import HTTPException\n"
        "def handler(exc):\n"
        "    raise HTTPException(400, detail=str(exc)) from None\n"
    )
    assert _find_raw_str_http_exceptions(source) == [3]


def test_ast_scan_does_not_flag_redacted_helper_or_fixed_text():
    source = (
        "from app.api_utils import redacted_http_error\n"
        "from fastapi import HTTPException\n"
        "def handler(exc):\n"
        "    if True:\n"
        "        raise redacted_http_error(400, exc) from None\n"
        "    raise HTTPException(404, \"固定文案\")\n"
    )
    assert _find_raw_str_http_exceptions(source) == []


def _client(monkeypatch):
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    client = TestClient(main.app)
    client.__enter__()
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "automedia", "password": "correct-horse-battery-staple"},
    )
    return client, {"X-CSRF-Token": login.json()["csrfToken"]}


def test_job_track_error_detail_is_redacted_before_leaving_the_route(monkeypatch):
    """挑 /api/v1/jobs/track：底层 ValueError 一 mock 就能带出敏感片段。"""
    client, _headers = _client(monkeypatch)
    try:
        def _boom(job_ids: Any) -> None:
            raise ValueError("拒绝追踪，token=abc123secret 已失效")

        monkeypatch.setattr(main.services.job_read_model, "track", _boom)
        response = client.get("/api/v1/jobs/track")
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "abc123secret" not in detail
        assert "token=[REDACTED]" in detail
    finally:
        client.__exit__(None, None, None)
