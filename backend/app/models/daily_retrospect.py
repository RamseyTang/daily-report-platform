"""
每日收盘后复盘模型（Phase C）

每个交易日 15:30 后由 phase_c_service 生成一行：
  - 用 SQL 算出今日板块兑现度 / 持仓涨跌 / 推荐成本偏离 等结构化指标
  - 调一次 AI 生成 verdict / highlights / lessons / tomorrow_focus 四段文本
  - 同一日期重复触发 = 覆盖更新（date 唯一）

设计原则：
- 完全基于已有数据（StockSnapshot / Recommendation / LiveAdvice / AnalyzedNews）
- 不再调外部接口，纯 SQL + 1 次 AI
- 失败重跑无副作用（按 date upsert）
"""

from sqlalchemy import Column, Integer, String, Date, DateTime, Text, UniqueConstraint
from sqlalchemy.sql import func
from app.database import Base


class DailyRetrospect(Base):
    __tablename__ = "daily_retrospects"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # ── 主键时间 ──
    date   = Column(Date, nullable=False, unique=True, index=True)
    run_id = Column(Integer, index=True)   # 关联早盘 pipeline run（如果有）

    # ── AI 生成的四段文本（前端展示用）──
    verdict        = Column(Text)          # 总判断（≤80字）
    highlights     = Column(Text)          # JSON list[str]：表现亮点
    lessons        = Column(Text)          # JSON list[str]：被打脸的判断
    tomorrow_focus = Column(Text)          # JSON list[str]：明天关注事件

    # ── 结构化指标（前端可深挖）──
    # JSON 字典，含：sector_actual / position_pnl / advice_validation / rec_drift
    metrics_json = Column(Text)

    # ── 元数据 ──
    ai_model_name = Column(String(80))     # 触发时模型
    ai_input_size = Column(Integer)        # prompt 字符数（成本归因）
    created_at    = Column(DateTime, server_default=func.now())
    updated_at    = Column(DateTime, server_default=func.now(), onupdate=func.now())
