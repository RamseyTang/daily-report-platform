"""Persistent automation control. Call mutation/execution checks under the account lock."""
from app.models.live_trading import LiveAccount, LiveAutomationAudit
from app.utils.time_utils import local_now


def automation_payload(account):
    return {
        "paused": account.auto_execution_paused is not False,
        "version": int(account.auto_execution_version or 0),
        "updated_at": str(account.auto_execution_updated_at) if account.auto_execution_updated_at else None,
        "reason": account.auto_execution_reason or "默认暂停自动执行，需管理员明确启用",
        "scope": "live_automatic_and_advice_execution",
        "manual_orders_allowed": True,
        "tracker_affected": False,
    }


def fresh_automation_account(db, account_id):
    # populate_existing defeats a pre-lock identity-map read. All live writers use
    # the same cross-process lock through commit, so pause and execution serialize.
    return db.query(LiveAccount).populate_existing().filter(LiveAccount.id == account_id).first()


def automation_block_reason(db, account_id):
    account = fresh_automation_account(db, account_id)
    if account is None:
        return "实盘账户不存在"
    if account.auto_execution_paused is not False:
        return "实盘自动执行已暂停；人工下单和 tracker 监控/止损不受影响"
    from app.services.trading_mode import is_paper
    if is_paper(db):
        return "trading.mode=paper：模拟盘模式，实盘自动执行被阻断"
    return ""


def record_automation_change(db, account, *, paused, reason, actor):
    account.auto_execution_paused = paused
    account.auto_execution_version = int(account.auto_execution_version or 0) + 1
    account.auto_execution_updated_at = local_now()
    account.auto_execution_reason = reason
    db.add(LiveAutomationAudit(
        account_id=account.id, version=account.auto_execution_version,
        paused=paused, reason=reason, actor=actor,
    ))
