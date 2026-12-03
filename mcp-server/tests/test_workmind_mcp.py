"""Tests against a fake backend (httpx.MockTransport) through a real in-process MCP client. No DB, no network."""
import importlib
import json
import sys
from pathlib import Path

import httpx
import pytest
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workmind_mcp as wm  # noqa: E402

pytestmark = pytest.mark.anyio

ORDER = {
    "orderId": "abc123", "userId": 5, "customer": "华东电器", "serviceType": "维修",
    "serviceDesc": "空调不制冷" * 30, "laborHours": 2.5, "laborCost": 300.00, "materialCost": 120.50,
    "otherCost": 0, "totalRevenue": 800.00, "totalCost": 420.50, "profit": 379.50, "profitRate": 47.4400,
    "location": "上海", "technician": "张三", "orderTime": "2026-05-31T23:41:52", "status": "pending",
    "aiCategory": "未分类", "aiAnalyzed": 0, "createdAt": "2026-05-31T23:41:52",
}


DISABLED = "AI 查询已停用：还没有配置只读数据库账号，请先运行 scripts/create-ai-readonly-user.sh"


class FakeBackend:
    """Mimics WorkOrderController: R{code,message,data}, BizException -> R with its code (HTTP 200)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.orders = {"abc123": dict(ORDER)}
        self.allowed = {"pending": {"assigned"}, "assigned": {"accepted", "pending"}}
        self.ai_key = False      # like the real backend started without DEEPSEEK_API_KEY
        self.ai_sql_blocked = False
        self.ai_db = "ok"         # "ok" | "disabled" (no read-only account) | "down" (account can't connect)
        self.monthly_fast = True  # work_order_report (materialized view) has rows for this user
        self.tagged = []

    @staticmethod
    def ok(data):
        return httpx.Response(200, json={"code": 200, "message": "success", "data": data})

    @staticmethod
    def fail(code, msg):
        return httpx.Response(200, json={"code": code, "message": msg, "data": None})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        p, q = request.url.path, request.url.params
        if request.method == "GET" and p == "/api/work-order":
            rows = [o for o in self.orders.values()
                    if (not q.get("status") or o["status"] == q["status"])
                    and (not q.get("serviceType") or o["serviceType"] == q["serviceType"])]
            return self.ok({"records": rows, "total": len(rows), "size": int(q["size"]), "current": int(q["page"])})
        if p == "/api/work-order/stats-by-type":
            return self.ok([{"service_type": "维修", "orders": 3, "revenue": 1200.5, "profit": 300}])
        if p == "/api/work-order/monthly-stats":
            row = {"month": "2026-05", "orders": 10, "revenue": 5000, "profit": 800.123, "avg_rate": 6.7}
            return self.ok([row if self.monthly_fast else {**row, "loss_orders": 2}])
        if p == "/api/inventory":
            return self.ok([{"part_id": "PART001", "part_name": "压缩机电容 35μF", "stock": 50, "reserved": 0,
                             "version": 11, "price": 35.00, "updated_at": "2026-05-28T08:32:18", "redis_stock": 50},
                            {"part_id": "PART006", "part_name": "限时优惠券", "stock": 0, "reserved": 0,
                             "version": 62, "price": 0, "updated_at": "2026-05-28T08:32:18", "redis_stock": 3}])
        if p == "/api/health/jvm":
            return self.ok({"used_mb": 120, "total_mb": 256, "max_mb": 2048, "threads": 60, "cpus": 4})
        if p == "/api/bench/limiter-status":
            return self.ok("并发:10/10, 熔断:关, 连续失败:0")
        if p == "/api/agent/knowledge-topics":
            return self.ok(["轴承 6205", "空调不制冷"])
        if request.method == "POST" and p.startswith("/api/agent/analyze/"):
            self.tagged.append(p.rsplit("/", 1)[1])
            return self.ok("分析完成")
        if request.method == "POST" and p == "/api/agent/query":
            form = dict(httpx.QueryParams(request.content.decode()))
            if self.ai_db == "disabled":  # AgentController refuses before routing / calling the LLM
                return self.ok({"reply": DISABLED, "role": "assistant", "dataContext": "AI查询已停用",
                                "engine": "disabled", "disabled": True})
            if not self.ai_key:  # router falls back to sql, SqlAgentService swallows the 401 into reply
                return self.ok({"reply": "抱歉，查询失败: 401 Unauthorized from POST https://api.deepseek.com/v1/chat/completions",
                                "role": "assistant", "dataContext": "SQL生成或执行出错", "engine": "sql",
                                "route": "sql", "route_reason": "路由失败降级"})
            if self.ai_db == "down":
                return self.ok({"reply": "AI 查询的只读数据库账号连接失败（检查 WORKMIND_AI_DB_PASSWORD 和 workmind_ai 账号）："
                                         "Access denied for user 'workmind_ai'@'localhost'",
                                "sql": "SELECT COUNT(*) FROM work_order", "dbError": True, "engine": "sql", "route": "sql"})
            if self.ai_sql_blocked:
                return self.ok({"reply": "AI 生成的 SQL 未通过安全检查，已拒绝执行：只允许查询 work_order，不允许访问 user",
                                "sql": "SELECT * FROM user", "blocked": True, "engine": "sql", "route": "sql"})
            return self.ok({"reply": f"答：{form['message']}", "sql": "SELECT 1", "dataContext": "SQL: SELECT 1",
                            "engine": "sql", "route": "sql", "route_reason": "问数据"})
        if request.method == "POST" and p == "/api/agent/chat":
            if not self.ai_key:
                return self.ok({"reply": "抱歉，我暂时无法处理您的查询。", "role": "assistant", "dataContext": "暂无数据"})
            return self.ok({"reply": "利润不错", "role": "assistant", "dataContext": "总览: 10单"})
        if p == "/api/work-order/profit-by-location":
            return self.ok([{"location": f"城市{i}", "orders": i, "total_profit": i * 10.0, "avg_rate": 5}
                            for i in range(60)])
        if request.method == "PUT" and p.endswith("/status"):
            oid = p.split("/")[3]
            o = self.orders.get(oid)
            if not o:
                return self.fail(404, "工单不存在")
            to = q["status"]
            if to not in self.allowed.get(o["status"], set()):
                return self.fail(400, f"状态流转不合法: [{o['status']}] → [{to}]，允许: {sorted(self.allowed.get(o['status'], []))}")
            o["status"] = to
            return self.ok(o)
        if request.method == "POST" and p == "/api/work-order":
            body = json.loads(request.content)
            if not body.get("customer"):
                return self.fail(400, "客户名称不能为空")
            cost = sum(body.get(k) or 0 for k in ("laborCost", "materialCost", "otherCost"))
            o = {**body, "orderId": "new1", "status": "pending", "totalCost": cost,
                 "profit": body["totalRevenue"] - cost, "createdAt": "2026-12-02T10:00:00"}
            self.orders["new1"] = o
            return self.ok(o)
        return self.fail(500, "服务器内部错误")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def backend(monkeypatch):
    fake = FakeBackend()
    monkeypatch.setattr(wm, "_transport", httpx.MockTransport(fake))
    monkeypatch.setenv("WORKMIND_URL", "http://fake:8082")
    monkeypatch.setenv("WORKMIND_USER_ID", "5")
    return fake


async def call(name, args=None):
    async with Client(wm.server) as client:
        r = await client.call_tool(name, args or {})
    text = "\n".join(b.text for b in r.content if getattr(b, "type", "") == "text")
    return text, bool(r.is_error)


async def test_tools_listed_with_read_hints():
    async with Client(wm.server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    reads = {"work_orders_list", "work_order_stats", "inventory_list", "system_status_get", "knowledge_topics_list",
             "project_docs_list", "project_doc_get", "ai_chat", "ai_ask"}
    writes = {"work_order_set_status", "work_order_create", "work_order_ai_tag"}
    assert set(tools) == reads | writes
    for name in reads:
        assert tools[name].annotations.read_only_hint is True, name
    for name in writes:
        assert not tools[name].annotations.read_only_hint, name
    assert not tools["ai_ask"].annotations.destructive_hint  # backend enforces read-only SQL (SqlGuard)
    size = tools["work_orders_list"].input_schema["properties"]["size"]
    assert size["maximum"] == 50


async def test_list_passes_filters_and_returns_compact_json(backend):
    text, err = await call("work_orders_list", {"status": "pending", "service_type": "维修", "size": 10})
    assert not err, text
    data = json.loads(text)
    assert data["total"] == 1 and data["has_more"] is False
    o = data["orders"][0]
    assert o["id"] == "abc123" and o["customer"] == "华东电器" and o["status_label"] == "待分派"
    assert o["order_time"] == "2026-05-31 23:41" and o["profit"] == 379.5
    assert len(o["desc"]) <= wm.DESC_MAX + 1
    q = backend.requests[-1].url.params
    assert q["userId"] == "5" and q["status"] == "pending" and q["serviceType"] == "维修" and q["size"] == "10"


async def test_list_rejects_oversized_page(backend):
    text, err = await call("work_orders_list", {"size": 500})
    assert err
    assert not backend.requests


async def test_stats_kinds(backend):
    text, err = await call("work_order_stats", {"kind": "by_type"})
    assert not err and json.loads(text)["rows"][0]["service_type"] == "维修"
    text, err = await call("work_order_stats", {"kind": "monthly"})
    assert json.loads(text)["rows"][0]["profit"] == 800.12
    text, err = await call("work_order_stats", {"kind": "profit_by_location", "start": "2026-01-01",
                                                "end": "2026-03-31", "limit": 5})
    data = json.loads(text)
    assert not err and data["rows_total"] == 60 and len(data["rows"]) == 5
    q = backend.requests[-1].url.params
    assert q["start"] == "2026-01-01 00:00:00" and q["end"] == "2026-03-31 23:59:59"


async def test_stats_bad_date(backend):
    text, err = await call("work_order_stats", {"kind": "profit_by_location", "start": "上个月"})
    assert err and "YYYY-MM-DD" in text


async def test_set_status_ok_and_state_machine_errors(backend):
    text, err = await call("work_order_set_status", {"order_id": "abc123", "status": "assigned"})
    assert not err and json.loads(text)["order"]["status"] == "assigned"
    text, err = await call("work_order_set_status", {"order_id": "abc123", "status": "settled"})
    assert err and "状态流转不合法" in text and "accepted" in text
    text, err = await call("work_order_set_status", {"order_id": "nope", "status": "assigned"})
    assert err and "工单 nope 不存在" in text


async def test_set_status_rejects_path_tricks(backend):
    text, err = await call("work_order_set_status", {"order_id": "../x", "status": "assigned"})
    assert err and not backend.requests


async def test_create_sends_body_and_returns_order(backend):
    text, err = await call("work_order_create", {"customer": "测试客户", "total_revenue": 500, "service_type": "安装",
                                                 "labor_cost": 100, "order_time": "2026-12-01 09:30"})
    assert not err, text
    o = json.loads(text)["order"]
    assert o["id"] == "new1" and o["status"] == "pending" and o["profit"] == 400
    body = json.loads(backend.requests[-1].content)
    assert body["userId"] == 5 and body["orderTime"] == "2026-12-01T09:30:00" and "materialCost" not in body


async def test_create_validation(backend):
    text, err = await call("work_order_create", {"customer": "x", "total_revenue": -1})
    assert err and not backend.requests


async def test_backend_down(monkeypatch):
    def boom(request):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(wm, "_transport", httpx.MockTransport(boom))
    text, err = await call("work_orders_list")
    assert err and "无法连接 WorkMind 后端" in text


async def test_non_json_response(monkeypatch):
    monkeypatch.setattr(wm, "_transport", httpx.MockTransport(lambda r: httpx.Response(502, text="Bad gateway")))
    text, err = await call("work_order_stats", {"kind": "monthly"})
    assert err and "非 JSON" in text


async def test_list_page_cap(backend):
    text, err = await call("work_orders_list", {"page": 1001})
    assert err and not backend.requests


async def test_monthly_reports_source(backend):
    data = json.loads((await call("work_order_stats", {"kind": "monthly"}))[0])
    assert "物化视图" in data["source"]
    backend.monthly_fast = False
    data = json.loads((await call("work_order_stats", {"kind": "monthly"}))[0])
    assert "实时聚合" in data["source"] and data["rows"][0]["loss_orders"] == 2


async def test_profit_by_location_slow_note(backend, monkeypatch):
    monkeypatch.setattr(wm, "SLOW_SECONDS", 0.0)
    data = json.loads((await call("work_order_stats", {"kind": "profit_by_location", "start": "2026-01-01"}))[0])
    assert "实时" in data["note"] and "elapsed_s" in data
    text, err = await call("work_order_stats", {"kind": "profit_by_location", "start": "2026-05-01", "end": "2026-01-01"})
    assert err and "晚于" in text


async def test_inventory_flags_redis_mismatch(backend):
    data = json.loads((await call("inventory_list"))[0])
    assert data["total"] == 2 and data["items"][0]["stock_redis"] == 50
    assert "PART006" in data["note"] and "PART001" not in data["note"]


async def test_system_status(backend):
    data = json.loads((await call("system_status_get"))[0])
    assert data["jvm"]["max_mb"] == 2048 and "熔断" in data["ai_limiter"] and data["orders"]["total"] == 1


async def test_knowledge_topics(backend):
    assert json.loads((await call("knowledge_topics_list"))[0])["topics"][0] == "轴承 6205"


@pytest.fixture
def docs(tmp_path, monkeypatch):
    (tmp_path / "高并发实战记录.md").write_text("# 记录\n## 数据生成\n10万条\n### 细节\n34秒\n## 问题记录\nMQ\n",
                                          encoding="utf-8")
    (tmp_path / "简历.txt").write_text("private", encoding="utf-8")
    monkeypatch.setenv("WORKMIND_DOCS_DIR", str(tmp_path))
    return tmp_path


async def test_docs_list_and_get(docs):
    data = json.loads((await call("project_docs_list"))[0])
    assert [d["name"] for d in data["docs"]] == ["高并发实战记录"]  # only .md files
    assert "数据生成" in data["docs"][0]["headings"]
    sec = json.loads((await call("project_doc_get", {"name": "高并发实战记录", "section": "数据生成"}))[0])
    assert "34秒" in sec["text"] and "MQ" not in sec["text"]
    text, err = await call("project_doc_get", {"name": "简历"})
    assert err and "高并发实战记录" in text
    text, err = await call("project_doc_get", {"name": "../secret"})
    assert err
    text, err = await call("project_doc_get", {"name": "高并发实战记录", "section": "不存在"})
    assert err and "没有标题" in text


async def test_ai_tag_writes(backend):
    text, err = await call("work_order_ai_tag", {"order_id": "abc123"})
    assert not err and backend.tagged == ["abc123"]
    text, err = await call("work_order_ai_tag", {"order_id": "a/b"})
    assert err and backend.tagged == ["abc123"]


async def test_ai_tools_without_key_fail_cleanly(backend):
    text, err = await call("ai_ask", {"question": "上个月利润多少"})
    assert err and "没配置 key" in text
    text, err = await call("ai_chat", {"message": "利润怎么样"})
    assert err and "没配置 DeepSeek key" in text
    text, err = await call("work_orders_list")  # non-AI tools unaffected
    assert not err


async def test_ai_tools_with_key(backend):
    backend.ai_key = True
    data = json.loads((await call("ai_ask", {"question": "上个月利润多少", "context": "用户: 你好"}))[0])
    assert data["reply"] == "答：上个月利润多少" and data["sql"] == "SELECT 1"
    req = backend.requests[-1]
    assert req.headers["content-type"].startswith("application/x-www-form-urlencoded")
    assert "message" not in req.url.params  # question goes in the form body, not the URL
    data = json.loads((await call("ai_chat", {"message": "利润怎么样"}))[0])
    assert data["reply"] == "利润不错"


async def test_ai_off_hides_ai_tools(monkeypatch):
    monkeypatch.setenv("WORKMIND_AI", "off")
    try:
        mod = importlib.reload(wm)
        async with Client(mod.server) as client:
            names = {t.name for t in (await client.list_tools()).tools}
        assert "ai_ask" not in names and "ai_chat" not in names and "work_orders_list" in names
    finally:
        monkeypatch.delenv("WORKMIND_AI")
        importlib.reload(wm)


async def test_ai_ask_blocked_sql_is_an_error(backend):
    backend.ai_key = True
    backend.ai_sql_blocked = True
    text, err = await call("ai_ask", {"question": "列出所有用户的密码"})
    assert err and "未通过安全检查" in text and "SELECT * FROM user" in text


async def test_ai_ask_without_readonly_account_passes_the_refusal_through(backend):
    backend.ai_key = True
    backend.ai_db = "disabled"
    text, err = await call("ai_ask", {"question": "上个月利润多少"})
    assert err and text.endswith(DISABLED)
    # non-AI tools are unaffected
    assert not (await call("work_orders_list", {}))[1]


async def test_ai_ask_readonly_account_failure_is_an_error_not_a_fallback(backend):
    backend.ai_key = True
    backend.ai_db = "down"
    text, err = await call("ai_ask", {"question": "工单总数"})
    assert err and "只读数据库账号连接失败" in text and "workmind_ai" in text
