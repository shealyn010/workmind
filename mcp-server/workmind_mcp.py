"""WorkMind 工单系统的 MCP 服务器（stdio）。

把 finance-transaction 的接口包装成 MCP 工具，供 Wise 等 MCP 客户端调用：工单（/api/work-order）、
AI 功能（/api/agent）、库存（/api/inventory）、运行状态（/api/health、/api/bench/limiter-status），
再加上仓库 docs/ 里的高并发与架构文档。后端（状态机、参数校验、利润计算）始终是权威，这里只做转发和精简结果。

AI 不是必需的：后端没配 DeepSeek key 时照常启动，非 AI 工具全部可用，AI 工具返回明确的错误；
WORKMIND_AI=off 时 AI 工具（ai_ask、ai_chat）干脆不注册。

配置（环境变量）：
  WORKMIND_URL         后端地址，默认 http://localhost:8082（直连 finance-transaction，不经网关）
  WORKMIND_USER_ID     以哪个用户的身份查询/创建工单，默认 5（库里的 admin 账号，现有工单都属于它）
  WORKMIND_TIMEOUT     普通请求超时秒数，默认 60（210 万行的实时聚合约 10 秒）
  WORKMIND_AI          on（默认）/ off：是否提供会调用大模型的 AI 工具
  WORKMIND_AI_TIMEOUT  AI 请求超时秒数，默认 90（一次问答后端最多调 4 次大模型）
  WORKMIND_DOCS_DIR    文档目录，默认本文件上一级的 docs/

运行：.venv/bin/python workmind_mcp.py
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

logging.getLogger("httpx").setLevel(logging.WARNING)  # no per-request INFO lines on stderr

MAX_PAGE_SIZE = 50
MAX_PAGE = 1000  # offset paging: deep pages scan and discard every earlier row
SLOW_SECONDS = 3.0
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
    instructions="WorkMind 工单系统（210 万条工单）：查询工单和经营统计，修改工单状态，新建工单；"
                 "库存与运行状态；高并发/架构文档；可选的 AI 问答（会消耗大模型 token）。"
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


def _ai_enabled() -> bool:
    return os.environ.get("WORKMIND_AI", "on").strip().lower() not in ("off", "0", "false", "no")


def _ai_timeout() -> float:
    try:
        return float(os.environ.get("WORKMIND_AI_TIMEOUT", "90"))
    except ValueError:
        return 90.0


def _docs_dir() -> Path:
    return Path(os.environ.get("WORKMIND_DOCS_DIR") or Path(__file__).resolve().parent.parent / "docs")


async def _call(method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                form: dict | None = None, not_found: str | None = None, timeout: float | None = None) -> Any:
    """Call the backend and unwrap R{code,message,data}; any failure becomes a WorkMindError with a readable text."""
    url = _base_url()
    timeout = timeout or _timeout()
    try:
        async with httpx.AsyncClient(base_url=url, timeout=timeout, transport=_transport) as client:
            resp = await client.request(method, path, params=params, json=body, data=form)
    except httpx.TimeoutException:
        raise WorkMindError(f"WorkMind 后端 {url} 在 {timeout:.0f} 秒内没有响应") from None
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
    page: Annotated[int, Field(ge=1, le=MAX_PAGE, description="页码，从 1 开始，最多 1000（更深请加筛选条件）")] = 1,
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
                  "has_more": page * params["size"] < total, "orders": [_order(o) for o in records],
                  "note": "total 来自后端 60 秒的 COUNT 缓存，刚新建的工单可能稍后才计入"})


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def work_order_stats(
    kind: Annotated[Literal["by_type", "monthly", "profit_by_location"],
                    Field(description="by_type=按服务类型汇总，monthly=按月汇总（走物化视图），"
                                      "profit_by_location=按地点汇总利润（实时聚合，约 10 秒）")],
    start: Annotated[str | None, Field(description="仅 profit_by_location：开始日期 YYYY-MM-DD，默认今年 1 月 1 日")] = None,
    end: Annotated[str | None, Field(description="仅 profit_by_location：结束日期 YYYY-MM-DD（含当天），默认今天")] = None,
    limit: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE, description="最多返回几行，最多 50")] = 20,
) -> str:
    """查询工单经营统计：按服务类型、按月或按地点汇总单量、收入和利润（只读）。"""
    uid = _user_id()
    started = time.monotonic()
    extra: dict[str, Any] = {}
    if kind == "by_type":
        rows = await _call("GET", "/api/work-order/stats-by-type", params={"userId": uid})
        extra["source"] = "实时聚合（覆盖索引 idx_user_stats），后端 Redis 缓存 30 分钟"
    elif kind == "monthly":
        rows = await _call("GET", "/api/work-order/monthly-stats", params={"userId": uid})
        if rows and "loss_orders" not in rows[0]:
            extra["source"] = ("物化视图 work_order_report（预计算快照，毫秒级；不含快照之后新增或改动的工单，"
                               "没有亏损单数），后端 Redis 缓存 30 分钟")
        else:
            extra["source"] = "实时聚合（该用户没有物化视图数据），后端 Redis 缓存 30 分钟"
    else:
        today = date.today()
        s = _check_date("start", start) if start else f"{today.year}-01-01"
        e = _check_date("end", end) if end else today.isoformat()
        if _DATE.match(s):
            s += " 00:00:00"
        if _DATE.match(e):
            e += " 23:59:59"  # BETWEEN on a DATETIME column: include the whole end day
        if s > e:
            raise WorkMindError(f"开始时间 {s} 晚于结束时间 {e}")
        rows = await _call("GET", "/api/work-order/profit-by-location",
                           params={"userId": uid, "start": s, "end": e})
        extra = {"start": s, "end": e, "source": "实时聚合（没有物化视图，也没有缓存）"}
    elapsed = time.monotonic() - started
    if elapsed >= SLOW_SECONDS:
        extra["note"] = (f"这次查询用了 {elapsed:.1f} 秒：按地点统计每次都实时扫描，2026 年数据最密（每月约 41 万单），"
                         "区间落在 2026 年时约 10 秒，请避免反复调用")
    rows = rows or []
    out = [{k: _num(v) if isinstance(v, (int, float, str)) and k not in
            ("service_type", "month", "location") else v for k, v in r.items()} for r in rows[:limit]]
    return _dump({"kind": kind, **extra, "elapsed_s": round(elapsed, 2), "rows_total": len(rows), "rows": out})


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


# ---- 库存、运行状态、知识库（只读，不调用大模型） ---------------------------------------------------


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def inventory_list() -> str:
    """列出配件/优惠券库存，对比 MySQL 库存和 Redis 秒杀库存（只读）。"""
    rows = await _call("GET", "/api/inventory") or []
    items, mismatched = [], []
    for r in rows:
        db, rs = _num(r.get("stock")), _num(r.get("redis_stock"))
        items.append({k: v for k, v in {
            "part_id": r.get("part_id"), "name": r.get("part_name"), "stock_db": db, "stock_redis": rs,
            "reserved": _num(r.get("reserved")), "price": _num(r.get("price")), "version": r.get("version"),
            "updated_at": _time(r.get("updated_at")),
        }.items() if v is not None})
        if db != rs:
            mismatched.append(r.get("part_id"))
    out: dict[str, Any] = {"total": len(items), "items": items}
    if mismatched:
        out["note"] = (f"{', '.join(map(str, mismatched))} 的 Redis 库存与 MySQL 不一致：秒杀扣减先走 Redis Lua 原子脚本，"
                       "Redis 没加载（为 0）或被压测改过时就会这样；以 MySQL 为准")
    return _dump(out)


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def system_status_get() -> str:
    """查看 WorkMind 后端运行状态：JVM 内存线程、AI 限流熔断器、当前用户工单总量（只读）。"""
    out: dict[str, Any] = {"backend": _base_url(), "user_id": _user_id(), "ai_tools": _ai_enabled()}
    for key, path, params in (("jvm", "/api/health/jvm", None),
                              ("ai_limiter", "/api/bench/limiter-status", None),
                              ("orders", "/api/work-order", {"userId": _user_id(), "page": 1, "size": 1})):
        try:
            data = await _call("GET", path, params=params)
        except WorkMindError as e:
            if "无法连接" in str(e):
                raise
            out[key] = {"error": str(e)}
            continue
        out[key] = {"total": (data or {}).get("total")} if key == "orders" else data
    return _dump(out)


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def knowledge_topics_list() -> str:
    """列出 WorkMind 维修知识库（RAG）里的条目标题（只读）。"""
    return _dump({"topics": await _call("GET", "/api/agent/knowledge-topics") or []})


# ---- 项目文档（直接读仓库 docs/，不经后端） -------------------------------------------------------------

DOC_MAX = 15_000


def _docs() -> dict[str, Path]:
    d = _docs_dir()
    if not d.is_dir():
        raise WorkMindError(f"找不到文档目录 {d}（可用 WORKMIND_DOCS_DIR 指定）")
    return {p.stem: p for p in sorted(d.glob("*.md")) if p.is_file()}


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def project_docs_list() -> str:
    """列出 WorkMind 的项目文档（高并发压测、架构、事务一致性、需求等）及各自的章节标题（只读）。"""
    out = []
    for name, p in _docs().items():
        text = p.read_text(encoding="utf-8", errors="replace")
        heads = [ln.lstrip("#").strip() for ln in text.splitlines() if re.match(r"^#{1,3} ", ln)]
        out.append({"name": name, "chars": len(text), "headings": heads[:30]})
    return _dump({"docs": out})


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def project_doc_get(
    name: Annotated[str, Field(min_length=1, max_length=100, description="文档名（project_docs_list 里的 name，不带 .md）")],
    section: Annotated[str | None, Field(max_length=100, description="只看标题包含这段文字的章节，不填为全文")] = None,
) -> str:
    """读取一篇 WorkMind 项目文档的全文或其中一个章节（只读）。"""
    docs = _docs()
    p = docs.get(name.strip().removesuffix(".md"))
    if p is None:
        raise WorkMindError(f"没有叫 {name} 的文档，可选：{', '.join(docs)}")
    text = p.read_text(encoding="utf-8", errors="replace")
    if section:
        lines, start, level = text.splitlines(), None, 0
        for i, ln in enumerate(lines):
            m = re.match(r"^(#{1,6}) (.*)", ln)
            if not m:
                continue
            if start is None and section.strip() in m.group(2):
                start, level = i, len(m.group(1))
            elif start is not None and len(m.group(1)) <= level:
                lines = lines[start:i]
                break
        else:
            lines = lines[start:] if start is not None else None
        if start is None:
            raise WorkMindError(f"《{p.stem}》里没有标题包含“{section}”的章节")
        text = "\n".join(lines)
    truncated = len(text) > DOC_MAX
    return _dump({"name": p.stem, "section": section, "truncated": truncated, "text": text[:DOC_MAX]})


# ---- AI ------------------------------------------------------------------------------------------------

NO_KEY = ("WorkMind 的 AI 功能没配置 key（或 key 无效）：后端调用 DeepSeek 被拒绝。"
          "非 AI 工具不受影响；要用 AI，请在启动后端时设置 DEEPSEEK_API_KEY")
_AUTH_FAIL = re.compile(r"401|403|Unauthorized|Forbidden|api[ _-]?key", re.I)


@server.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
async def work_order_ai_tag(
    order_id: Annotated[str, Field(min_length=1, max_length=64, description="工单 id（work_orders_list 返回的 id）")],
) -> str:
    """按利润率给一张工单打 AI 分析标签（高利润/常规/亏损），写回 ai_category（写入，按规则计算，不消耗 token）。"""
    order_id = order_id.strip()
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", order_id):
        raise WorkMindError(f"工单 id 格式不对：{order_id!r}")
    await _call("POST", f"/api/agent/analyze/{order_id}", not_found=f"工单 {order_id} 不存在")
    return _dump({"ok": True, "order_id": order_id,
                  "note": "后端对不存在的工单也返回成功；规则：利润率 >40% 高利润，<10% 亏损，其余常规"})


async def ai_ask(
    question: Annotated[str, Field(min_length=1, max_length=1000, description="要问 WorkMind AI 的问题")],
    context: Annotated[str, Field(max_length=4000, description="可选：之前的对话，帮助理解指代")] = "",
) -> str:
    """让 WorkMind 的 AI 路由回答问题：知识类查维修知识库，数据类由大模型生成 SQL、经后端安全检查后用专用只读账号查库再解读（消耗 token）。
    后端没配置只读数据库账号（workmind_ai）时此工具直接报“AI 查询已停用”，不调用大模型。"""
    data = await _call("POST", "/api/agent/query", form={"userId": _user_id(), "message": question,
                                                         "context": context}, timeout=_ai_timeout()) or {}
    reply = str(data.get("reply") or "")
    engine = data.get("engine")
    if data.get("disabled") or data.get("dbError"):
        # fail closed: no read-only DB account configured, or it can't connect -> backend refuses, no fallback
        raise WorkMindError(reply or "WorkMind AI 查询不可用（后端没有给出原因）")
    if data.get("blocked"):  # backend SqlGuard refused the LLM's SQL; nothing was executed
        raise WorkMindError(f"{reply}（SQL：{str(data.get('sql') or '')[:300]}）")
    if engine in ("sql", "advice") and not data.get("sql") and "查询失败" in reply:
        if _AUTH_FAIL.search(reply):
            raise WorkMindError(NO_KEY)
        raise WorkMindError(f"WorkMind AI 查询失败：{reply[:300]}")
    out = {"engine": engine, "route_reason": data.get("route_reason"), "reply": reply}
    if data.get("sql"):
        out["sql"] = data["sql"]
    if data.get("dataContext"):
        out["data_preview"] = str(data["dataContext"])[:1500]
    return _dump(out)


async def ai_chat(
    message: Annotated[str, Field(min_length=1, max_length=1000, description="要问 WorkMind 助手“小福”的话")],
) -> str:
    """让 WorkMind 助手“小福”基于工单汇总数据回答经营问题（只读数据库，消耗 token）。"""
    data = await _call("POST", "/api/agent/chat", form={"userId": _user_id(), "message": message},
                       timeout=_ai_timeout()) or {}
    reply = str(data.get("reply") or "")
    if reply.startswith("抱歉，我暂时无法处理") and data.get("dataContext") == "暂无数据":
        # AgentChatService swallows the cause; without a key every call ends here.
        raise WorkMindError("WorkMind AI 对话失败，后端没有给出原因；最常见的是没配置 DeepSeek key 或 key 无效"
                            "（ai_ask 会给出具体错误）。非 AI 工具不受影响")
    return _dump({"reply": reply, "data_preview": str(data.get("dataContext") or "")[:1500]})


if _ai_enabled():
    # Backend now enforces read-only (SqlGuard + read-only transaction / read-only account), so ai_ask is a read;
    # it still spends tokens, so Wise keeps it on "ask".
    server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))(ai_ask)
    server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))(ai_chat)

if __name__ == "__main__":
    server.run()
