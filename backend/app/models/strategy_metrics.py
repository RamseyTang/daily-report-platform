"""Forward-only tracker performance and candidate-feature audit models."""

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from app.database import Base
from app.utils.time_utils import local_now


class TrackerDailyNav(Base):
    __tablename__ = "tracker_daily_nav"

    id = Column(Integer, primary_key=True, autoincrement=True)
    trade_date = Column(Date, nullable=False, index=True)
    run_id = Column(Integer, index=True)
    strategy_version = Column(String(120), nullable=False, index=True)
    metric_version = Column(String(30), nullable=False)
    cost_policy = Column(String(50), nullable=False)
    benchmark_policy = Column(String(50), nullable=False)
    gross_nav = Column(Float, nullable=False, default=100.0)
    net_nav = Column(Float, nullable=False, default=100.0)
    benchmark_nav = Column(Float)
    gross_contribution_pct = Column(Float, nullable=False, default=0.0)
    estimated_cost_pct = Column(Float, nullable=False, default=0.0)
    net_contribution_pct = Column(Float, nullable=False, default=0.0)
    daily_return_pct = Column(Float)
    benchmark_daily_return_pct = Column(Float)
    excess_daily_return_pct = Column(Float)
    peak_nav = Column(Float, nullable=False, default=100.0)
    drawdown_pct = Column(Float, nullable=False, default=0.0)
    open_position_weight_pct = Column(Float, nullable=False, default=0.0)
    cash_weight_pct = Column(Float, nullable=False, default=100.0)
    open_count = Column(Integer, nullable=False, default=0)
    closed_count = Column(Integer, nullable=False, default=0)
    price_coverage_count = Column(Integer, nullable=False, default=0)
    price_missing_count = Column(Integer, nullable=False, default=0)
    benchmark_coverage_count = Column(Integer, nullable=False, default=0)
    benchmark_missing_count = Column(Integer, nullable=False, default=0)
    data_quality = Column(String(20), nullable=False, default="unknown")
    assumptions_json = Column(Text)
    evidence_json = Column(Text)
    created_at = Column(DateTime, default=local_now)
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)

    __table_args__ = (
        UniqueConstraint("trade_date", "strategy_version", name="uq_tracker_nav_date_version"),
    )


class CandidateFeatureBatch(Base):
    __tablename__ = "candidate_feature_batches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, nullable=False, unique=True, index=True)
    market_date = Column(Date, index=True)
    strategy_base_version = Column(String(80))
    feature_set_version = Column(String(50), nullable=False, index=True)
    ranking_mode = Column(String(50), nullable=False)
    candidate_count = Column(Integer, nullable=False, default=0)
    factor_full_count = Column(Integer, nullable=False, default=0)
    remote_complete_count = Column(Integer, nullable=False, default=0)
    data_quality = Column(String(20), nullable=False, default="unknown")
    health_json = Column(Text)
    created_at = Column(DateTime, default=local_now)
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)


class CandidateFeatureSnapshot(Base):
    __tablename__ = "candidate_feature_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, nullable=False, index=True)
    market_date = Column(Date, index=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    rank = Column(Integer, nullable=False)
    candidate_score = Column(Float)
    selected_for_decision = Column(Boolean, nullable=False, default=True)
    forced = Column(Boolean, nullable=False, default=False)
    eligibility_status = Column(String(30), nullable=False)
    feature_set_version = Column(String(50), nullable=False, index=True)
    ranking_mode = Column(String(50), nullable=False)
    data_quality = Column(String(20), nullable=False, default="unknown")
    snapshot_json = Column(Text)
    factor_json = Column(Text)
    reasons_json = Column(Text)
    created_at = Column(DateTime, default=local_now)
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)

    __table_args__ = (
        UniqueConstraint("run_id", "code", name="uq_candidate_feature_run_code"),
    )


class CandidateShadowScore(Base):
    __tablename__ = "candidate_shadow_scores"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, nullable=False, index=True)
    market_date = Column(Date, nullable=False, index=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    variant = Column(String(40), nullable=False, index=True)
    score = Column(Float, nullable=False)
    rank = Column(Integer, nullable=False)
    actual_rank = Column(Integer, nullable=False)
    forced = Column(Boolean, nullable=False, default=False)
    feature_set_version = Column(String(50), nullable=False)
    config_json = Column(Text)
    components_json = Column(Text)
    created_at = Column(DateTime, default=local_now)
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)

    __table_args__ = (
        UniqueConstraint(
            "run_id", "code", "variant", name="uq_candidate_shadow_run_code_variant"
        ),
    )


class CandidateCounterfactualOutcome(Base):
    __tablename__ = "candidate_counterfactual_outcomes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, nullable=False, index=True)
    market_date = Column(Date, nullable=False, index=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    entry_price = Column(Float)
    entry_price_source = Column(String(40), nullable=False)
    benchmark_name = Column(String(30))
    benchmark_quality = Column(String(20))
    price_1d = Column(Float)
    price_3d = Column(Float)
    price_5d = Column(Float)
    price_10d = Column(Float)
    pnl_1d = Column(Float)
    pnl_3d = Column(Float)
    pnl_5d = Column(Float)
    pnl_10d = Column(Float)
    benchmark_1d = Column(Float)
    benchmark_3d = Column(Float)
    benchmark_5d = Column(Float)
    benchmark_10d = Column(Float)
    excess_1d = Column(Float)
    excess_3d = Column(Float)
    excess_5d = Column(Float)
    excess_10d = Column(Float)
    data_quality = Column(String(20), nullable=False, default="pending")
    note = Column(Text)
    last_calc_at = Column(DateTime)
    created_at = Column(DateTime, default=local_now)
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)

    __table_args__ = (
        UniqueConstraint("run_id", "code", name="uq_candidate_counterfactual_run_code"),
    )
