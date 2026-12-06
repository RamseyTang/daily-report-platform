"""Manual collection only. Default dry-run does not import application services."""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path


def collect_only(collector, cache):
    """Reuse raw-news persistence, with no analysis run or downstream callback."""
    news = collector.collect()
    values = dict(raw_news=news, news_source_health=collector.last_health,
                  raw_news_collected_at=datetime.now().timestamp())
    for key in ('window_start', 'window_end'):
        value = getattr(collector, key, None)
        if isinstance(value, datetime):
            values['raw_news_' + key] = value.isoformat(timespec='seconds')
    cache.publish_raw_news(values)
    return {'mode': 'collect-only', 'count': len(news)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--execute', action='store_true', help='Explicitly collect real sources and persist raw news')
    args = parser.parse_args(argv)
    if not args.execute:
        print(json.dumps({'mode': 'dry-run', 'collect': False, 'write': False,
                          'storage': 'StageCache.raw_news', 'downstream': False}))
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from collectors.news_collector import NewsCollector
    from app.services.pipeline.cache import StageCache, collect_only_cache_path
    # Separate namespace: never overwrite a pipeline run or create a scoring task.
    path = collect_only_cache_path()
    result = collect_only(NewsCollector(), StageCache(str(path)))
    result['path'] = str(path)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
