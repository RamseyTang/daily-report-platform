"""Independent forward research journal. Never writes accounts or market tables."""

import gzip
import json
import logging
import sqlite3
import threading
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

from app.services.research_workspace import digest, _reject_links
from app.utils.time_utils import local_now

ROOT = Path(__file__).resolve().parents[2] / 'data' / 'research_observations.sqlite3'
_stop = threading.Event()
_thread = None
_lock = threading.Lock()
_last_attempt = None
_last_error = None
_last_capture = None
_interval_seconds = 300
_next_attempt = None
_quote_cursor = 0
MAX_QUOTE_CODES = 1600
logger = logging.getLogger(__name__)


def fetch_research_quotes(codes, *, indices=False):
    """Reuse provider parsing, not the trading monitor's mutable fetch diagnostics."""
    from app.utils.legacy_bridge import init_legacy_path
    from app.services.trigger_monitor import _fetch_tencent_candidate_quotes, _parse_tencent_quote_text
    init_legacy_path()
    from utils.no_proxy_http import no_proxy_session
    with no_proxy_session() as session:
        if not indices:
            return _fetch_tencent_candidate_quotes(session, codes)
        response = session.get('https://qt.gtimg.cn/q=sh000001,sz399001,sz399006', timeout=8)
        response.raise_for_status()
        response.encoding = 'gbk'
        names = {'000001': '\u4e0a\u8bc1\u6307\u6570', '399001': '\u6df1\u8bc1\u6210\u6307',
                 '399006': '\u521b\u4e1a\u677f\u6307'}
        return {names[code]: value for code, value in _parse_tencent_quote_text(response.text).items()
                if code in names}


def _value(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def record_observation(path, kind, key, payload, observed_at):
    """Deduplicate exact revisions; the first observed time is never backdated."""
    if kind not in {'feature', 'close', 'index', 'capture_health'}:
        raise ValueError('Unknown research observation')
    path = Path(path).absolute()
    _reject_links(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    identity = digest({'kind': kind, 'key': key, 'payload': payload})
    encoded = gzip.compress(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                       allow_nan=False).encode('utf-8'), mtime=0)
    with sqlite3.connect(path, timeout=10) as journal:
        journal.execute('CREATE TABLE IF NOT EXISTS observations ('
                        'identity TEXT PRIMARY KEY, kind TEXT NOT NULL, source_key TEXT NOT NULL, '
                        'observed_at TEXT NOT NULL, payload BLOB NOT NULL)')
        journal.execute('CREATE INDEX IF NOT EXISTS ix_observation_kind_time '
                        'ON observations(kind, observed_at)')
        result = journal.execute('INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?, ?)',
                                 (identity, kind, str(key), observed_at.isoformat(), encoded))
        return bool(result.rowcount)


def journal_status(path=None):
    path = Path(path or ROOT).absolute()
    _reject_links(path)
    if not path.exists():
        return {'status': 'not_started', 'counts': {}, 'execution_claimed': False}
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as journal:
        counts = dict(journal.execute('SELECT kind, count(*) FROM observations GROUP BY kind'))
        last = journal.execute('SELECT max(observed_at) FROM observations').fetchone()[0]
    return {'status': 'recorded', 'counts': counts, 'last_observed_at': last,
            'execution_claimed': False, 'production_promotion': False}


def observer_status():
    with _lock:
        state = {'running': bool(_thread and _thread.is_alive()),
                 'last_attempt': _last_attempt, 'last_error': _last_error,
                 'last_capture': _last_capture, 'interval_seconds': _interval_seconds,
                 'next_attempt_at': _next_attempt if _thread and _thread.is_alive() else None}
    return {**journal_status(), **state}


def capture_once(db, *, path=ROOT, now=None, quote_fetcher=None, calendar=None, index_fetcher=None):
    global _quote_cursor
    from app.models.strategy_metrics import CandidateFeatureSnapshot as Feature
    from app.models.snapshot import StockSnapshot, DailyIndex
    from app.services.timing_shadow_experiments import verified_trading_day, _price, _local
    from types import SimpleNamespace

    clock = (lambda: _local(now)) if now is not None else (lambda: _local(local_now()))
    now = clock()
    calendar = calendar or verified_trading_day
    cutoff = now.date() - timedelta(days=30)
    written = {'feature': 0, 'close': 0, 'index': 0}
    # Commit-free session reads; rows retain their original dates and source timestamps.
    with db.no_autoflush:
        features = db.query(Feature).filter(Feature.market_date >= cutoff,
                                            Feature.market_date <= now.date()).all()
        for row in features:
            payload = {col.name: _value(getattr(row, col.name)) for col in Feature.__table__.columns}
            payload['eligibility_note'] = 'First observed time, not historical decision availability.'
            written['feature'] += record_observation(path, 'feature', f'{row.run_id}:{row.code}', payload, clock())
        for model, kind in [(StockSnapshot, 'close'), (DailyIndex, 'index')]:
            for row in db.query(model).filter(model.date == now.date()).all():
                payload = {col.name: _value(getattr(row, col.name)) for col in model.__table__.columns}
                payload['origin'] = 'existing_snapshot_table'
                key = row.code if kind == 'close' else row.index_name
                written[kind] += record_observation(path, kind, f'{now.date()}:{key}', payload, clock())

    trading, reason = calendar(now.date())
    # The experiment includes the frozen candidate set, not just the final shortlist.
    codes = {row.code for row in features if row.code}
    # Keep collecting the whole forward path even if an old source market_date
    # ages out while its genuinely new first-observed cohort is still maturing.
    recent = []
    if Path(path).exists():
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as journal:
            recent = journal.execute("SELECT source_key FROM observations WHERE kind='feature' "
                                     "GROUP BY source_key HAVING min(observed_at) >= ?",
                                     (cutoff.isoformat(),)).fetchall()
    codes.update(key.split(':', 1)[1] for (key,) in recent if ':' in key)
    codes = sorted(code for code in codes if len(code) == 6 and code.isascii() and code.isdigit())
    # Bound upstream calls and rotate coverage when the set exceeds one tick.
    with _lock:
        offset = _quote_cursor % len(codes) if codes else 0
        capture_codes = (codes[offset:] + codes[:offset])[:MAX_QUOTE_CODES]
    fetched = accepted = 0
    rejections = {}
    # Retry throughout the same day. _price still requires this day's exact
    # 15:00 minute provider timestamp; late capture never means a late quote.
    if trading is True and time(15) <= now.time():
        with _lock:
            _quote_cursor += len(capture_codes)
        if quote_fetcher is None:
            quote_fetcher = fetch_research_quotes
            index_fetcher = index_fetcher or (lambda: fetch_research_quotes([], indices=True))
        batches = [('close', capture_codes[start:start + 80]) for start in range(0, len(capture_codes), 80)]
        if index_fetcher:
            batches.append(('index', ['\u4e0a\u8bc1\u6307\u6570', '\u6df1\u8bc1\u6210\u6307', '\u521b\u4e1a\u677f\u6307']))
        for kind, batch in batches:
            if _stop.is_set() and threading.current_thread() is _thread:
                break
            try:
                quotes = index_fetcher() if kind == 'index' else quote_fetcher(batch)
            except Exception:
                rejections['provider_failure'] = rejections.get('provider_failure', 0) + len(batch)
                continue
            fetched += len(quotes)
            for code in batch:
                quote = quotes.get(code)
                if not quote:
                    rejections['missing_quote'] = rejections.get('missing_quote', 0) + 1
                    continue
                if kind == 'close' and quote.get('code', code) != code:
                    rejections['quote_identity_mismatch'] = rejections.get('quote_identity_mismatch', 0) + 1
                    continue
                try:
                    quote_at = datetime.fromisoformat(quote.get('ts') or '')
                    row = SimpleNamespace(date=now.date(), is_final=True,
                                          source=quote.get('quote_source'), quote_at=quote_at,
                                          price=quote.get('price'), volume=quote.get('volume'))
                    _, invalid = _price([row], now)
                except (ValueError, TypeError):
                    invalid = 'invalid_quote'
                if invalid:
                    rejections[invalid] = rejections.get(invalid, 0) + 1
                    continue
                payload = {**quote, 'date': str(now.date()), 'quote_at': quote_at.isoformat(),
                           'is_final': True, 'origin': 'independent_research_capture',
                           'execution_claimed': False}
                if kind == 'index':
                    payload['index_name'] = code
                written[kind] += record_observation(path, kind, f'{now.date()}:{code}', payload, clock())
                accepted += 1
    status = {'date': str(now.date()), 'trading_day': trading, 'calendar_reason': reason,
              'candidate_codes': len(codes), 'quotes_fetched': fetched, 'quotes_accepted': accepted,
              'codes_in_this_tick': len(capture_codes), 'max_codes_per_tick': MAX_QUOTE_CODES,
              'rotating_coverage': len(codes) > len(capture_codes),
              'collection_state': ('calendar_blocked' if trading is None else 'non_trading_day'
                                   if trading is False else 'waiting_close' if now.time() < time(15)
                                   else 'retrying' if rejections else 'captured'),
              'retry_policy': 'same-day after 15:00; strict same-day 15:00-minute quote; no historical backdating',
              'rejections': rejections, 'benchmark_policy': 'verified_close_only; missing_not_filled',
              'writes_to_production': False, 'execution_claimed': False}
    record_observation(path, 'capture_health', str(now.date()), status, clock())
    return {**status, 'new_observations': written}


def start_research_observer(interval_seconds=300):
    global _thread, _interval_seconds
    with _lock:
        if _thread and _thread.is_alive():
            return False
        _stop.clear()
        _interval_seconds = max(30, interval_seconds)
        def loop():
            global _last_attempt, _last_error, _last_capture, _next_attempt
            from app.database import SessionLocal
            while not _stop.is_set():
                with _lock:
                    _last_attempt = local_now().isoformat()
                    _next_attempt = None
                try:
                    with SessionLocal() as db:
                        result = capture_once(db)
                    with _lock:
                        _last_error = None
                        _last_capture = result
                except Exception as exc:
                    with _lock:
                        _last_error = type(exc).__name__
                    logger.warning('Research observer failed (%s); no trading action', type(exc).__name__)
                with _lock:
                    _next_attempt = (local_now() + timedelta(seconds=_interval_seconds)).isoformat()
                if _stop.wait(max(30, interval_seconds)):
                    break
        _thread = threading.Thread(target=loop, name='research-observer', daemon=True)
        _thread.start()
        return True


def stop_research_observer():
    global _next_attempt
    _stop.set()
    if _thread:
        _thread.join(timeout=20)
    with _lock:
        _next_attempt = None
