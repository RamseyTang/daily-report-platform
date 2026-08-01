"""
钉钉多 webhook 回归测试

覆盖点：
  - 单个 secret 复用到多个 webhook
  - 多个 webhook 会逐个发送
  - 多个 secret 按顺序和 webhook 配对
"""

import os
import sys


def _ensure_legacy_path():
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    legacy_dir = os.path.join(backend_dir, "legacy")
    if legacy_dir not in sys.path:
        sys.path.insert(0, legacy_dir)


class TestDingTalkMultiWebhook:

    def test_single_secret_reused_for_multiple_webhooks(self):
        _ensure_legacy_path()
        from notifier.dingtalk import DingTalkNotifier

        notifier = DingTalkNotifier(
            webhook="https://example.test/a\nhttps://example.test/b",
            secret="SEC-ONLY-ONE",
        )

        assert notifier.has_targets is True
        assert len(notifier.targets) == 2
        assert notifier.targets[0]["secret"] == "SEC-ONLY-ONE"
        assert notifier.targets[1]["secret"] == "SEC-ONLY-ONE"

    def test_multiple_webhooks_sent_one_by_one(self, monkeypatch):
        _ensure_legacy_path()
        from notifier.dingtalk import DingTalkNotifier

        calls = []

        class _Resp:
            def json(self):
                return {"errcode": 0}

        def _post(url, headers=None, data=None, timeout=None):
            calls.append({"url": url, "headers": headers, "data": data, "timeout": timeout})
            return _Resp()

        monkeypatch.setattr("notifier.dingtalk.requests.post", _post)
        monkeypatch.setattr("notifier.dingtalk.time.sleep", lambda *_args, **_kwargs: None)

        notifier = DingTalkNotifier(
            webhook="https://example.test/a\nhttps://example.test/b",
            secret="",
        )

        delivered = notifier._send_markdown("标题", "内容")
        assert delivered == 2
        assert len(calls) == 2
        assert calls[0]["url"] == "https://example.test/a"
        assert calls[1]["url"] == "https://example.test/b"

    def test_multiple_secrets_pair_by_order(self, monkeypatch):
        _ensure_legacy_path()
        from notifier.dingtalk import DingTalkNotifier

        monkeypatch.setattr("notifier.dingtalk.time.time", lambda: 1234.567)

        notifier = DingTalkNotifier(
            webhook="https://example.test/a\nhttps://example.test/b",
            secret="SEC-A\nSEC-B",
        )

        url1 = notifier._signed_url(notifier.targets[0]["webhook"], notifier.targets[0]["secret"])
        url2 = notifier._signed_url(notifier.targets[1]["webhook"], notifier.targets[1]["secret"])

        assert "timestamp=" in url1 and "sign=" in url1
        assert "timestamp=" in url2 and "sign=" in url2
        assert url1 != url2

    def test_blank_secret_row_keeps_alignment(self):
        _ensure_legacy_path()
        from notifier.dingtalk import DingTalkNotifier

        notifier = DingTalkNotifier(
            webhook="https://example.test/a\nhttps://example.test/b",
            secret="\nSEC-B",
        )

        assert len(notifier.targets) == 2
        assert notifier.targets[0]["secret"] == ""
        assert notifier.targets[1]["secret"] == "SEC-B"

    def test_recommendation_message_marks_non_trading_day(self):
        _ensure_legacy_path()
        from notifier.dingtalk import DingTalkNotifier

        notifier = DingTalkNotifier(webhook="https://example.test/a", secret="")
        msg = notifier._build_recommendations_msg(
            [{
                "code": "300001",
                "name": "测试候选",
                "action": "buy",
                "position_pct": 10,
                "reason": "测试",
                "trigger_condition": "放量突破",
                "invalidate_condition": "跌破支撑",
                "ref_price": 12.3,
            }],
            {},
            "2026-06-14",
            is_td=False,
            next_td="2026-06-15",
        )

        assert "今日非交易日" in msg
        assert "不会成交" in msg
        assert "2026-06-15" in msg

    def test_daily_report_exposes_partial_multi_webhook_delivery(self, monkeypatch):
        _ensure_legacy_path()
        from notifier.dingtalk import DingTalkNotifier

        notifier = DingTalkNotifier(
            webhook="https://example.test/a\nhttps://example.test/b",
            secret="",
        )
        monkeypatch.setattr("notifier.dingtalk.time.sleep", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            notifier,
            "_do_send",
            lambda **kwargs: kwargs["target_idx"] == 1,
        )

        delivery = notifier.send_daily_report(
            rec_result={}, open_positions=[], review_result={}, operations=[],
            tracker_stats={}, report_date="2026-07-28",
        )

        assert delivery == {"delivered": 1, "expected": 2, "failed": 1}
