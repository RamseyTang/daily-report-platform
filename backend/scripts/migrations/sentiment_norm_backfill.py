r"""p6：analyzed_news 情绪规范化（保留原值）。

- 新增列 analyzed_news.sentiment_norm（规范值 利好/利空/中性/风险；未知/空 = NULL），原 sentiment 不改。
- 触发器 trg_analyzed_news_sentiment_norm_ins / _upd：新写入或修改 sentiment 时自动填规范值。
- 回填全部历史行，并打印每个 run 的规范化前（原值可直接识别为利好/利空的条数）与规范化后统计。
用法（backend 目录）：.venv\Scripts\python.exe scripts\migrations\sentiment_norm_backfill.py [--dry-run]
回滚：drop trigger 两个；列保留无害（或从 D:\A\backups\20261031_audit_fix_pre 恢复数据库）。
"""
import json, os, sqlite3, sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, HERE)
from app.services.sentiment import sql_case  # noqa: E402

DB = os.path.join(HERE, "data", "daily_report.db")


def main():
    dry = "--dry-run" in sys.argv
    con = sqlite3.connect(DB)
    cols = [r[1] for r in con.execute("pragma table_info(analyzed_news)")]
    case = sql_case("sentiment")
    before = {r[0]: r[1:] for r in con.execute(
        "select run_id, count(*), sum(score>=6.5 and sentiment='利好'), sum(score>=6.5 and sentiment in ('利空','negative','bearish')) "
        "from analyzed_news group by run_id")}
    after = {r[0]: r[1:] for r in con.execute(
        f"select run_id, sum(score>=6.5 and ({case})='利好'), sum(score>=6.5 and ({case}) in ('利空','风险')), "
        f"sum(({case}) is null) from analyzed_news group by run_id")}
    unknown = con.execute(f"select sentiment, count(*) from analyzed_news where ({case}) is null and coalesce(sentiment,'')<>'' "
                          "group by 1 order by 2 desc limit 20").fetchall()
    report = []
    for rid in sorted(before):
        n, bp, bn = before[rid]
        ap, an, un = after[rid]
        if (bp or 0) != (ap or 0) or (bn or 0) != (an or 0) or (rid or 0) >= 140:
            report.append(dict(run_id=rid, rows=n, pos65_before=bp or 0, neg65_before=bn or 0,
                               pos65_after=ap or 0, veto65_after=an or 0, unlabeled_after=un or 0))
    print(json.dumps({"changed_or_recent_runs": report, "unknown_nonempty_labels": unknown}, ensure_ascii=False, indent=0))
    if dry:
        print("dry-run：未写入")
        return
    with con:
        if "sentiment_norm" not in cols:
            con.execute("alter table analyzed_news add column sentiment_norm varchar(8)")
        con.execute("drop trigger if exists trg_analyzed_news_sentiment_norm_ins")
        con.execute("drop trigger if exists trg_analyzed_news_sentiment_norm_upd")
        con.execute(f"create trigger trg_analyzed_news_sentiment_norm_ins after insert on analyzed_news begin "
                    f"update analyzed_news set sentiment_norm = ({sql_case('new.sentiment')}) where id = new.id; end")
        con.execute(f"create trigger trg_analyzed_news_sentiment_norm_upd after update of sentiment on analyzed_news begin "
                    f"update analyzed_news set sentiment_norm = ({sql_case('new.sentiment')}) where id = new.id; end")
        cur = con.execute(f"update analyzed_news set sentiment_norm = ({case})")
        print(f"backfilled rows: {cur.rowcount}")
        con.execute("create index if not exists ix_analyzed_news_sentnorm on analyzed_news(sentiment_norm, score)")


if __name__ == "__main__":
    main()