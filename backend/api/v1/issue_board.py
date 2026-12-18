"""Issue 看板 API：实时读取 GitHub 仓库 issue（只读）。

数据全部来自 GitHub Search API，不落库。统计口径：
- 总数：仓库当前 open / closed 的 issue 总数（Search API 的 total_count）
- 周期新增 / 关闭：最近 ``days`` 天内创建 / 关闭的 issue
- 趋势：按自然周（周一为起点）统计周期内的新增与关闭数量
- 标签分布：周期内新增 issue 的标签分布；另有「本周」「当天」两个口径，
  未打标签的 issue 归入「未添加标签」并固定排在第一位

性能：
- overview 一次要发十几次搜索请求，必须串行拉取：并发会被 GitHub 二级限流直接 403
- 结果按 ``days`` 缓存 ``CACHE_TTL_SECONDS``，缓存写在数据库里，多 worker 共享
- 每个查询最多翻 ``MAX_PAGES`` 页（Search API 最多只能取到第 1000 条）
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from fastapi import APIRouter, Query

from api.deps import CurrentUser, DbSession
from infrastructure.clients.github_http import GitHubAsyncClient
from infrastructure.core.config import settings
from infrastructure.core.github_credentials import global_github_credential
from infrastructure.persistence.models import IssueBoardOverviewCache

router = APIRouter()
logger = logging.getLogger(__name__)

MAX_PAGES = 10  # 每个查询最多翻 10 页，即 1000 条
PAGE_SIZE = 100
# Search API 有二级限流（认证 30 次/分钟 + 并发限制），翻页必须串行并留间隔；
# 间隔 1 秒把瞬时速率压到限额附近，连续多次冷启动也不容易触发 403
PAGE_INTERVAL_SECONDS = 1.0
# 触发限流后的退避重试间隔（秒）
RATE_LIMIT_BACKOFF_SECONDS = (5, 15)
CACHE_TTL_SECONDS = 300
# scheduler 定时预热的统计周期。只预热前端默认的 30 天：一次预热要发十几次
# 搜索请求，再加周期会顶到 GitHub 搜索接口 30 次/分钟的限额
WARMUP_DAYS = (30,)

# 同进程内并发请求同一个 days 时只算一次；跨进程靠数据库缓存去重
_overview_lock = asyncio.Lock()


def _repository() -> str:
    return f"{settings.GITHUB_OWNER or 'vllm-project'}/{settings.GITHUB_REPO or 'vllm-ascend'}"


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _issue_row(item: dict[str, Any]) -> dict[str, Any]:
    """把 GitHub issue 原始结构裁剪成前端需要的字段。"""
    user = item.get("user") or {}
    return {
        "number": item.get("number"),
        "title": item.get("title") or "",
        "state": item.get("state"),
        "html_url": item.get("html_url"),
        "author": user.get("login"),
        "labels": [
            {"name": label.get("name"), "color": label.get("color")}
            for label in item.get("labels") or []
            if isinstance(label, dict)
        ],
        "assignees": [
            assignee.get("login")
            for assignee in item.get("assignees") or []
            if isinstance(assignee, dict)
        ],
        "comments": item.get("comments", 0),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "closed_at": item.get("closed_at"),
    }


UNLABELED_NAME = "未添加标签"


def _label_distribution(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按标签统计 issue 数量，并附带其中仍未关闭（state=open）的数量。

    没打任何标签的 issue 归入「未添加标签」，并固定排在第一位（不管数量多少）。
    """
    counter: Counter[str] = Counter()
    open_counter: Counter[str] = Counter()
    colors: dict[str, str | None] = {}
    unlabeled = 0
    unlabeled_open = 0
    for item in items:
        is_open = item.get("state") == "open"
        names = [
            (str(label["name"]), label.get("color"))
            for label in item.get("labels") or []
            if isinstance(label, dict) and label.get("name")
        ]
        if not names:
            unlabeled += 1
            if is_open:
                unlabeled_open += 1
            continue
        for name, color in names:
            counter[name] += 1
            colors.setdefault(name, color)
            if is_open:
                open_counter[name] += 1

    rows: list[dict[str, Any]] = []
    if unlabeled:
        rows.append(
            {
                "name": UNLABELED_NAME,
                "count": unlabeled,
                "open_count": unlabeled_open,
                "color": None,
            }
        )
    rows.extend(
        {
            "name": name,
            "count": count,
            "open_count": open_counter.get(name, 0),
            "color": colors.get(name),
        }
        for name, count in counter.most_common(12)
    )
    return rows


async def _search(
    client: GitHubAsyncClient,
    query: str,
    *,
    page: int = 1,
    per_page: int = PAGE_SIZE,
    sort: str = "created",
    order: str = "desc",
) -> dict[str, Any]:
    params = {
        "q": query,
        "sort": sort,
        "order": order,
        "per_page": per_page,
        "page": page,
    }
    response = await client.get("/search/issues", params=params)
    # 触发二级限流（403/429）时退避重试；配额用尽或权限问题重试也没用，会在下面抛出
    for delay in RATE_LIMIT_BACKOFF_SECONDS:
        if response.status_code not in (403, 429):
            break
        logger.warning("Issue 看板触发 GitHub 限流，%s 秒后重试", delay)
        await asyncio.sleep(delay)
        response = await client.get("/search/issues", params=params)
    response.raise_for_status()
    return response.json()


async def _search_all(
    client: GitHubAsyncClient, query: str
) -> tuple[list[dict[str, Any]], int, bool]:
    """翻页拉取全部命中项，返回 (条目, total_count, 是否被截断)。

    先取第 1 页拿到 ``total_count``，据此算出总页数，再逐页拉取。

    这里必须串行并留间隔：GitHub 对搜索接口有二级限流，并发拉取会被直接 403
    （实测 4 路并发就会触发，即使配额还剩很多）。
    """
    first = await _search(client, query, page=1)
    total = int(first.get("total_count") or 0)
    items = list(first.get("items") or [])

    pages = min((total + PAGE_SIZE - 1) // PAGE_SIZE, MAX_PAGES)
    for page in range(2, pages + 1):
        await asyncio.sleep(PAGE_INTERVAL_SECONDS)
        data = await _search(client, query, page=page)
        items.extend(data.get("items") or [])

    return items, total, total > len(items)


def _week_start(moment: datetime) -> datetime:
    """所在自然周的周一 00:00（UTC）。"""
    start = moment - timedelta(days=moment.weekday())
    return start.replace(hour=0, minute=0, second=0, microsecond=0)


async def _build_overview(days: int) -> dict[str, Any]:
    credential = global_github_credential()
    repository = _repository()
    if not credential:
        return {
            "available": False,
            "reason": "未配置 GITHUB_TOKEN，无法调用 GitHub API。请在系统配置中设置后再试。",
            "repository": repository,
            "days": days,
        }

    now = datetime.now(UTC)
    start = now - timedelta(days=days)
    start_date = start.date().isoformat()
    week_start_date = _week_start(now).date().isoformat()
    today = now.date().isoformat()
    base = f"repo:{repository} is:issue"

    try:
        async with GitHubAsyncClient(
            audit_source="issue_board",
            credential=credential,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"{repository}-dashboard",
            },
            timeout=30.0,
        ) as client:
            open_result = await _search(client, f"{base} is:open", per_page=1)
            closed_result = await _search(client, f"{base} is:closed", per_page=1)
            created_items, created_total, created_truncated = await _search_all(
                client, f"{base} created:>={start_date}"
            )
            closed_items, closed_total, closed_truncated = await _search_all(
                client, f"{base} is:closed closed:>={start_date}"
            )
            # 本周（自然周，周一起）与当天（UTC 自然日）新增的 issue，单独查询，
            # 这样统计口径不受 days 影响
            weekly_items, _, weekly_truncated = await _search_all(
                client, f"{base} created:>={week_start_date}"
            )
            daily_items, _, daily_truncated = await _search_all(
                client, f"{base} created:>={today}"
            )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.error("Issue 看板请求 GitHub 失败：HTTP %s", status)
        reason = (
            "GitHub API 限流，请稍后再试。"
            if status in (403, 429)
            else f"GitHub API 返回 HTTP {status}。"
        )
        return {"available": False, "reason": reason, "repository": repository, "days": days}
    except Exception as exc:  # noqa: BLE001 - 统一转成页面可读的提示
        logger.error("Issue 看板请求 GitHub 失败：%s", type(exc).__name__)
        return {
            "available": False,
            "reason": "请求 GitHub API 失败，请稍后再试。",
            "repository": repository,
            "days": days,
        }

    # 趋势：周期覆盖到的每个自然周都补一个桶，避免前端出现断档
    buckets: dict[str, dict[str, int]] = {}
    cursor = _week_start(start)
    while cursor <= now:
        buckets[cursor.date().isoformat()] = {"created": 0, "closed": 0}
        cursor += timedelta(days=7)

    label_counter: Counter[str] = Counter()
    label_open_counter: Counter[str] = Counter()
    label_colors: dict[str, str | None] = {}

    for item in created_items:
        created_at = _parse_time(item.get("created_at"))
        if created_at:
            key = _week_start(created_at).date().isoformat()
            if key in buckets:
                buckets[key]["created"] += 1
        is_open = item.get("state") == "open"
        for label in item.get("labels") or []:
            if not isinstance(label, dict) or not label.get("name"):
                continue
            name = str(label["name"])
            label_counter[name] += 1
            if is_open:
                label_open_counter[name] += 1
            label_colors.setdefault(name, label.get("color"))

    close_durations: list[float] = []
    for item in closed_items:
        closed_at = _parse_time(item.get("closed_at"))
        created_at = _parse_time(item.get("created_at"))
        if closed_at:
            key = _week_start(closed_at).date().isoformat()
            if key in buckets:
                buckets[key]["closed"] += 1
        if closed_at and created_at and closed_at >= created_at:
            close_durations.append((closed_at - created_at).total_seconds() / 86400)

    avg_close_days = (
        round(sum(close_durations) / len(close_durations), 1) if close_durations else None
    )

    return {
        "available": True,
        "repository": repository,
        "days": days,
        "generated_at": now.isoformat(),
        "cached": False,
        # 命中数超过 1000 时趋势与分布只统计到前 1000 条
        "truncated": created_truncated or closed_truncated,
        "totals": {
            "open": int(open_result.get("total_count") or 0),
            "closed": int(closed_result.get("total_count") or 0),
        },
        "period": {
            "start": start_date,
            "created": created_total,
            "closed": closed_total,
            "avg_close_days": avg_close_days,
            "close_sample": len(close_durations),
        },
        "trend": [
            {"week": week, "created": counts["created"], "closed": counts["closed"]}
            for week, counts in sorted(buckets.items())
        ],
        "labels": [
            {
                "name": name,
                "count": count,
                "open_count": label_open_counter.get(name, 0),
                "color": label_colors.get(name),
            }
            for name, count in label_counter.most_common(12)
        ],
        # 本周 / 当天新增 issue 的标签分布，「未添加标签」固定排第一
        "week_start": week_start_date,
        "today": today,
        "labels_weekly": _label_distribution(weekly_items),
        "labels_daily": _label_distribution(daily_items),
    }


def _utcnow_naive() -> datetime:
    """与缓存表的 DATETIME 列对齐：不带时区的 UTC 时间。"""
    return datetime.now(UTC).replace(tzinfo=None)


async def _read_cache(db: DbSession, days: int) -> dict[str, Any] | None:
    """读数据库缓存；不存在、已过期或读取失败都当作未命中。"""
    try:
        row = await db.get(IssueBoardOverviewCache, days)
    except Exception as exc:  # noqa: BLE001 - 缓存读不到不应该影响主流程
        logger.warning("Issue 看板缓存读取失败：%s", type(exc).__name__)
        await db.rollback()
        return None
    if row is None or not isinstance(row.payload, dict):
        return None
    if _utcnow_naive() - row.generated_at > timedelta(seconds=CACHE_TTL_SECONDS):
        return None
    return row.payload


async def _write_cache(db: DbSession, days: int, result: dict[str, Any]) -> None:
    """把算好的 overview 写进缓存表，同一 days 覆盖更新。"""
    try:
        generated = _parse_time(result.get("generated_at")) or datetime.now(UTC)
        row = await db.get(IssueBoardOverviewCache, days)
        if row is None:
            row = IssueBoardOverviewCache(days=days)
            db.add(row)
        row.payload = result
        row.generated_at = generated.replace(tzinfo=None)
        await db.commit()
    except Exception as exc:  # noqa: BLE001 - 缓存写不进去不影响本次返回
        logger.warning("Issue 看板缓存写入失败：%s", type(exc).__name__)
        await db.rollback()


async def refresh_overview_cache(db: DbSession, days: int) -> dict[str, Any]:
    """重新计算 overview 并写入缓存表。

    API 缓存未命中时和 scheduler 定时预热共用这一个入口。
    """
    result = await _build_overview(days)
    if result.get("available"):
        await _write_cache(db, days, result)
    return result


@router.get("/overview")
async def get_overview(
    db: DbSession,
    _: CurrentUser,
    days: int = Query(default=90, ge=7, le=365, description="统计周期天数"),
) -> dict[str, Any]:
    """Issue 总览：总数、周期新增/关闭、平均关闭时长、周趋势、标签分布。

    结果按 days 缓存 ``CACHE_TTL_SECONDS``，缓存写在数据库里，多 worker 共享；
    scheduler 会定时预热 ``WARMUP_DAYS``，页面访问通常直接命中。
    """
    cached = await _read_cache(db, days)
    if cached:
        return {**cached, "cached": True}

    async with _overview_lock:
        # 等锁期间可能已经有别的请求写好了缓存
        cached = await _read_cache(db, days)
        if cached:
            return {**cached, "cached": True}
        return await refresh_overview_cache(db, days)


@router.get("/issues")
async def list_issues(
    _: CurrentUser,
    state: str = Query(default="all", pattern="^(all|open|closed)$"),
    label: str | None = Query(default=None, max_length=100),
    author: str | None = Query(default=None, max_length=100),
    keyword: str | None = Query(default=None, max_length=200),
    sort: str = Query(default="created", pattern="^(created|updated|comments)$"),
    created_from: date | None = Query(default=None, description="创建时间起（含），YYYY-MM-DD"),
    created_to: date | None = Query(default=None, description="创建时间止（含），YYYY-MM-DD"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    """Issue 列表（分页 + 筛选）。Search API 最多只能翻到第 1000 条。"""
    credential = global_github_credential()
    repository = _repository()
    if not credential:
        return {
            "available": False,
            "reason": "未配置 GITHUB_TOKEN，无法调用 GitHub API。请在系统配置中设置后再试。",
            "items": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
        }

    query = f"repo:{repository} is:issue"
    if state in ("open", "closed"):
        query += f" is:{state}"
    if label:
        query += f' label:"{label}"'
    if author:
        query += f" author:{author}"
    if keyword:
        query += f" {keyword}"

    # 起止日期写反时自动对调，避免查不到任何结果
    if created_from and created_to and created_from > created_to:
        created_from, created_to = created_to, created_from
    # 同一个 created: 限定符出现两次会被 GitHub 整条忽略，必须用区间语法
    if created_from and created_to:
        query += f" created:{created_from.isoformat()}..{created_to.isoformat()}"
    elif created_from:
        query += f" created:>={created_from.isoformat()}"
    elif created_to:
        query += f" created:<={created_to.isoformat()}"

    # Search API 只允许取到第 1000 条，再往后翻会返回 422
    if page * page_size > 1000:
        return {
            "available": False,
            "reason": "GitHub 搜索接口最多只能翻到第 1000 条，请用状态、标签、作者或关键词缩小范围。",
            "items": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
        }

    try:
        async with GitHubAsyncClient(
            audit_source="issue_board",
            credential=credential,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"{repository}-dashboard",
            },
            timeout=30.0,
        ) as client:
            data = await _search(
                client, query, page=page, per_page=page_size, sort=sort, order="desc"
            )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.error("Issue 列表请求 GitHub 失败：HTTP %s", status)
        reason = (
            "GitHub API 限流，请稍后再试。"
            if status in (403, 429)
            else f"GitHub API 返回 HTTP {status}。"
        )
        return {
            "available": False,
            "reason": reason,
            "items": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
        }
    except Exception as exc:  # noqa: BLE001 - 统一转成页面可读的提示
        logger.error("Issue 列表请求 GitHub 失败：%s", type(exc).__name__)
        return {
            "available": False,
            "reason": "请求 GitHub API 失败，请稍后再试。",
            "items": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
        }

    total = int(data.get("total_count") or 0)
    return {
        "available": True,
        "repository": repository,
        "items": [_issue_row(item) for item in data.get("items") or []],
        "total": total,
        "page": page,
        "page_size": page_size,
        # Search API 最多只能取到第 1000 条，超过部分翻页会返回 422
        "truncated": total > 1000,
    }
