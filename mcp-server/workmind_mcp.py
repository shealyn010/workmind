"""WorkMind 工单系统的 MCP 服务器（stdio）。

把 finance-transaction 的 /api/work-order 接口包装成 MCP 工具，供 Wise 等 MCP 客户端调用。
后端（状态机、参数校验、利润计算）始终是权威，这里只做转发和精简结果。

配置（环境变量）：
  WORKMIND_URL      后端地址，默认 http://localhost:8082（直连 finance-transaction，不经网关）
  WORKMIND_USER_ID  以哪个用户的身份查询/创建工单，默认 5（库里的 admin 账号，现有工单都属于它）
  WORKMIND_TIMEOUT  单次请求超时秒数，默认 60（两百万行的统计首次查询要几秒）

运行：.venv/bin/python workmind_mcp.py
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

logging.getLogger("httpx").setLevel(logging.WARNING)  # no per-request INFO lines on stderr

MAX_PAGE_SIZE = 50
DESC_MAX = 80

ServiceType = Literal["安装", "维修", "巡检", "保养", "定制"]
Status = Literal["pending", "assigned", "accepted", "arrived", "in_progress", "parts_needed",
                 "completed", "confirmed", "settled", "closed"]
STATUS_LABELS = {
    "pending": "待分派", "assigned": "已分派", "accepted": "技术员已接单", "arrived": "已到场",
    "in_progress": "维修中", "parts_needed": "待配件", "completed": "已完成", "confirmed": "客户已确认",
    "settled": "已结算", "closed": "已关单",
}

server = MCPServer(
    "workmind",
    instructions="WorkMind 工单系统：查询工单和经营统计，修改工单状态，新建工单。"
                 "状态流转由后端状态机校验：pending→assigned→accepted→arrived→in_progress→completed"
                 "→confirmed→settled→closed（in_progress⇄parts_needed，可退回上一步的只有 assigned→pending、"
                 "accepted→assigned，closed 七天内可撤回 completed）。",
)

# Tests replace this with httpx.MockTransport.
_transport: httpx.AsyncBaseTransport | None = None


class WorkMindError(ToolError):
    """An error meant for the person reading the tool result.

    Must be a ToolError: the SDK hides the text of any other exception ("Error executing tool X" only).
    """


def _base_url() -> str:
    return os.environ.get("WORKMIND_URL", "http://localhost:8082").rstrip("/")


def _user_id() -> int:
    raw = os.environ.get("WORKMIND_USER_ID", "5")
    try:
        return int(raw)
    except ValueError:
        raise WorkMindError(f"WORKMIND_USER_ID 必须是整数，现在是 {raw!r}") from None


def _timeout() -> float:
    try:
        return float(os.environ.get("WORKMIND_TIMEOUT", "60"))
    except ValueError:
        return 60.0


async def _call(method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                not_found: str | None = None) -> Any:
    """Call the backend and unwrap R{code,message,data}; any failure becomes a WorkMindError with a readable text."""
    url = _base_url()
    try:
        async with httpx.AsyncClient(base_url=url, timeout=_timeout(), transport=_transport) as client:
            resp = await client.request(method, path, params=params, json=body)
    except httpx.TimeoutException:
        raise WorkMindError(f"WorkMind 后端 {url} 在 {_timeout():.0f} 秒内没有响应") from None
    except httpx.HTTPError as e:
        raise WorkMindError(f"无法连接 WorkMind 后端 {url}：{e.__class__.__name__}（后端没启动？）") from None
    try:
        payload = resp.json()
    except ValueError:
        raise WorkMindError(f"WorkMind 后端返回了非 JSON 内容（HTTP {resp.status_code}）") from None
    if not isinstance(payload, dict) or "code" not in payload:
        raise WorkMindError(f"WorkMind 后端返回格式异常（HTTP {resp.status_code}）")
    code, message = payload.get("code"), payload.get("message") or ""
    if code == 200:
        return payload.get("data")
    if code == 404 and not_found:
        raise WorkMindError(not_found)
    raise WorkMindError(f"WorkMind 拒绝了请求（{code}）：{message or '未知错误'}")


def _num(v: Any) -> float | int | None:
    if v is None:
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return v
    return int(d) if d == d.to_integral_value() and abs(d) < 10**15 else float(round(d, 2))


def _time(v: Any) -> str | None:
    """Backend LocalDateTime ('2026-05-31T23:41:52' or a [y,m,d,h,mi,s] array) -> '2026-05-31 23:41'."""
    if v is None:
        return None
    if isinstance(v, list) and len(v) >= 3:
        parts = list(v) + [0, 0]
        return f"{parts[0]:04d}-{parts[1]:02d}-{parts[2]:02d} {parts[3]:02d}:{parts[4]:02d}"
    s = str(v).replace("T", " ")
    return s[:16]


def _order(o: dict) -> dict:
    desc = o.get("serviceDesc") or ""
    out = {
        "id": o.get("orderId"),
        "customer": o.get("customer"),
        "service_type": o.get("serviceType"),
        "status": o.get("status"),
        "status_label": STATUS_LABELS.get(o.get("status") or "", o.get("status")),
        "order_time": _time(o.get("orderTime")),
        "revenue": _num(o.get("totalRevenue")),
        "cost": _num(o.get("totalCost")),
        "profit": _num(o.get("profit")),
        "profit_rate": _num(o.get("profitRate")),
        "location": o.get("location"),
        "technician": o.get("technician"),
        "desc": desc[:DESC_MAX] + ("…" if len(desc) > DESC_MAX else ""),
        "created_at": _time(o.get("createdAt")),
    }
    return {k: v for k, v in out.items() if v not in (None, "")}


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$")


def _check_date(name: str, v: str) -> str:
    v = v.strip()
    if not (_DATE.match(v) or _DATETIME.match(v)):
        raise WorkMindError(f"{name} 要写成 YYYY-MM-DD（或 YYYY-MM-DD HH:MM），现在是 {v!r}")
    return v


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def work_orders_list(
    status: Annotated[Status | None, Field(description="只看这个状态的工单，不填为全部")] = None,
    service_type: Annotated[ServiceType | None, Field(description="只看这类服务，不填为全部")] = None,
    page: Annotated[int, Field(ge=1, description="页码，从 1 开始")] = 1,
    size: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE, description="每页条数，最多 50")] = 20,
) -> str:
    """按状态和服务类型分页列出工单（只读，按工单时间倒序）。"""
    params: dict[str, Any] = {"userId": _user_id(), "page": page, "size": min(size, MAX_PAGE_SIZE)}
    if status:
        params["status"] = status
    if service_type:
        params["serviceType"] = service_type
    data = await _call("GET", "/api/work-order", params=params) or {}
    records = data.get("records") or []
    total = data.get("total") or 0
    return _dump({"total": total, "page": page, "size": params["size"],
                  "has_more": page * params["size"] < total, "orders": [_order(o) for o in records]})


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def work_order_stats(
    kind: Annotated[Literal["by_type", "monthly", "profit_by_location"],
                    Field(description="by_type=按服务类型汇总，monthly=按月汇总，profit_by_location=按地点汇总利润")],
    start: Annotated[str | None, Field(description="仅 profit_by_location：开始日期 YYYY-MM-DD，默认今年 1 月 1 日")] = None,
    end: Annotated[str | None, Field(description="仅 profit_by_location：结束日期 YYYY-MM-DD（含当天），默认今天")] = None,
    limit: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE, description="最多返回几行，最多 50")] = 20,
) -> str:
    """查询工单经营统计：按服务类型、按月或按地点汇总单量、收入和利润（只读）。"""
    uid = _user_id()
    if kind == "by_type":
        rows = await _call("GET", "/api/work-order/stats-by-type", params={"userId": uid})
        extra: dict[str, Any] = {}
    elif kind == "monthly":
        rows = await _call("GET", "/api/work-order/monthly-stats", params={"userId": uid})
        extra = {}
    else:
        today = date.today()
        s = _check_date("start", start) if start else f"{today.year}-01-01"
        e = _check_date("end", end) if end else today.isoformat()
        if _DATE.match(s):
            s += " 00:00:00"
        if _DATE.match(e):
            e += " 23:59:59"  # BETWEEN on a DATETIME column: include the whole end day
        rows = await _call("GET", "/api/work-order/profit-by-location",
                           params={"userId": uid, "start": s, "end": e})
        extra = {"start": s, "end": e}
    rows = rows or []
    out = [{k: _num(v) if isinstance(v, (int, float, str)) and k not in
            ("service_type", "month", "location") else v for k, v in r.items()} for r in rows[:limit]]
    return _dump({"kind": kind, **extra, "rows_total": len(rows), "rows": out})


@server.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
async def work_order_set_status(
    order_id: Annotated[str, Field(min_length=1, max_length=64, description="工单 id（work_orders_list 返回的 id）")],
    status: Annotated[Status, Field(description="目标状态，后端状态机会校验这一步是否允许")],
) -> str:
    """把一张工单改到下一个状态（写入，后端状态机校验流转是否合法）。"""
    order_id = order_id.strip()
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", order_id):
        raise WorkMindError(f"工单 id 格式不对：{order_id!r}")
    data = await _call("PUT", f"/api/work-order/{order_id}/status", params={"status": status},
                       not_found=f"工单 {order_id} 不存在")
    if not data:
        raise WorkMindError(f"工单 {order_id} 不存在")
    return _dump({"ok": True, "order": _order(data)})


@server.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
async def work_order_create(
    customer: Annotated[str, Field(min_length=1, max_length=100, description="客户名称")],
    total_revenue: Annotated[float, Field(ge=0, description="工单收入（元）")],
    service_type: Annotated[ServiceType, Field(description="服务类型")] = "维修",
    service_desc: Annotated[str, Field(max_length=500, description="服务内容描述")] = "",
    location: Annotated[str, Field(max_length=100, description="服务地点")] = "",
    technician: Annotated[str, Field(max_length=50, description="技术员")] = "",
    labor_hours: Annotated[float | None, Field(ge=0, description="工时（小时）")] = None,
    labor_cost: Annotated[float | None, Field(ge=0, description="人工费（元）")] = None,
    material_cost: Annotated[float | None, Field(ge=0, description="材料费（元）")] = None,
    other_cost: Annotated[float | None, Field(ge=0, description="其他费用（元）")] = None,
    order_time: Annotated[str | None, Field(description="工单时间 YYYY-MM-DD 或 YYYY-MM-DD HH:MM，默认现在")] = None,
) -> str:
    """新建一张工单，初始状态为待分派，成本和利润由后端计算（写入）。"""
    if not customer.strip():
        raise WorkMindError("客户名称不能为空")
    if order_time:
        t = _check_date("order_time", order_time).replace(" ", "T")
        if _DATE.match(t):
            t += "T00:00:00"
        elif len(t) == 16:
            t += ":00"
    else:
        t = datetime.now().replace(microsecond=0).isoformat()
    body: dict[str, Any] = {
        "userId": _user_id(), "customer": customer.strip(), "serviceType": service_type,
        "serviceDesc": service_desc, "totalRevenue": total_revenue, "orderTime": t,
    }
    for key, val in (("location", location), ("technician", technician)):
        if val:
            body[key] = val
    for key, val in (("laborHours", labor_hours), ("laborCost", labor_cost),
                     ("materialCost", material_cost), ("otherCost", other_cost)):
        if val is not None:
            body[key] = val
    try:
        data = await _call("POST", "/api/work-order", body=body)
    except WorkMindError as e:
        if "（500）" in str(e):  # the backend hides the cause; the usual one is a user id that doesn't exist (FK)
            raise WorkMindError(f"{e}（常见原因：WORKMIND_USER_ID={body['userId']} 不是已存在的用户）") from None
        raise
    if not data:
        raise WorkMindError("WorkMind 没有返回新工单")
    return _dump({"ok": True, "order": _order(data)})


if __name__ == "__main__":
    server.run()
