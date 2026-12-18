"""Issue 看板的缓存模型。

看板 overview 需要向 GitHub 发十几次搜索请求，冷启动要十几秒。接口本身是
只读的实时查询，结果只跟统计周期有关，因此把算好的结果按 ``days`` 落库，
多个 worker 进程共享同一份缓存，用户访问时直接命中。
"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, Integer
from sqlalchemy.types import JSON as JSONType

from infrastructure.persistence.models import Base


def _utcnow() -> datetime:
    """MySQL DATETIME 不带时区，统一存不带时区的 UTC 时间。"""
    return datetime.now(UTC).replace(tzinfo=None)


class IssueBoardOverviewCache(Base):
    """Issue 看板 overview 结果缓存，每个统计周期一行。"""

    __tablename__ = "issue_board_overview_cache"

    # 统计周期天数（7~365），与接口的 days 参数一致
    days = Column(Integer, primary_key=True, autoincrement=False)
    # overview 接口的完整响应体
    payload = Column(JSONType, nullable=False)
    # 这份数据在 GitHub 侧的生成时间，用于判断是否过期
    generated_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)
