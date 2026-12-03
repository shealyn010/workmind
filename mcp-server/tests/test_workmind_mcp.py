"""Tests against a fake backend (httpx.MockTransport) through a real in-process MCP client. No DB, no network."""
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


class FakeBackend:
    """Mimics WorkOrderController: R{code,message,data}, BizException -> R with its code (HTTP 200)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.orders = {"abc123": dict(ORDER)}
        self.allowed = {"pending": {"assigned"}, "assigned": {"accepted", "pending"}}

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
            return self.ok([{"month": "2026-05", "orders": 10, "revenue": 5000, "profit": 800.123, "avg_rate": 6.7}])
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
    assert set(tools) == {"work_orders_list", "work_order_stats", "work_order_set_status", "work_order_create"}
    assert tools["work_orders_list"].annotations.read_only_hint is True
    assert tools["work_order_stats"].annotations.read_only_hint is True
    assert not tools["work_order_set_status"].annotations.read_only_hint
    assert not tools["work_order_create"].annotations.read_only_hint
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
