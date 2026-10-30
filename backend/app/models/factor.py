"""股票结构化因子快照。

这个表存的是给 AI 使用的压缩因子，不替代原始行情/财报数据源。
"""

from sqlalchemy import Column, Integer, BigInteger, String, Date, Float, DateTime, Text, UniqueConstraint

from app.database import Base
from app.utils.time_utils import local_now


class StockFactor(Base):
    __tablename__ = "stock_factors"

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True, autoincrement=True,
    )
    date = Column(Date, nullable=False, index=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))

    price = Column(Float)
    change_pct = Column(Float)
    turnover = Column(Float)
    pe = Column(Float)
    pb = Column(Float)
    mkt_cap = Column(Float)

    macd = Column(Float)
    macd_signal = Column(Float)
    macd_hist = Column(Float)
    rsi_14 = Column(Float)
    kdj_k = Column(Float)
    kdj_d = Column(Float)
    kdj_j = Column(Float)
    ma5 = Column(Float)
    ma10 = Column(Float)
    ma20 = Column(Float)
    volume_ratio = Column(Float)

    main_net_inflow = Column(Float)       # 个股主力净流入，单位：万元/接口原始单位归一后
    main_net_inflow_pct = Column(Float)
    roe = Column(Float)
    gross_margin = Column(Float)
    revenue_yoy = Column(Float)
    net_profit_yoy = Column(Float)
    debt_to_asset = Column(Float)

    technical_score = Column(Float)
    money_flow_score = Column(Float)
    valuation_score = Column(Float)
    quality_score = Column(Float)
    composite_score = Column(Float)
    data_confidence = Column(Float, default=100.0)

    source = Column(String(50), default="")
    technical_as_of = Column(Date)
    money_flow_as_of = Column(Date)
    finance_as_of = Column(Date)
    roe_as_of = Column(Date)
    data_quality = Column(String(20), default="partial")
    flags_json = Column(Text, default="[]")
    created_at = Column(DateTime, default=local_now)
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)

    __table_args__ = (UniqueConstraint("date", "code", name="uix_factor_date_code"),)


class FactorSourceReceipt(Base):
    """Actual acquisition attempts; never evidence of availability at an earlier decision."""
    __tablename__ = "factor_source_receipts"
    id = Column(Integer, primary_key=True, autoincrement=True)
    target_date = Column(Date, nullable=False, index=True)
    collected_at = Column(DateTime, nullable=False, default=local_now)
    payload_json = Column(Text, nullable=False)
