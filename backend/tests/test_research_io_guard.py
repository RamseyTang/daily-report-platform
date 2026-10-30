import importlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
guard = importlib.import_module('research_io_guard')


def rollout(tmp_path, size=1000, age=0, identity='test-context'):
    path = tmp_path / 'rollout.jsonl'
    events = [ {'type':'session_meta', 'payload':{'id':identity}},
        {'type':'event_msg', 'timestamp':(datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(),
         'payload':{'type':'token_count','info':{'last_token_usage':{'input_tokens':size}}}} ]
    path.write_text('\n'.join(json.dumps(e) for e in events) + '\n', encoding='utf-8')
    return SimpleNamespace(rollout=path, context_thread='test-context')


@pytest.mark.parametrize('size,age,identity', [(100000,0,'test-context'), (183991,0,'test-context'),
    (1000,901,'test-context'), (1000,0,'other'), (None,0,'test-context')])
def test_context_fail_closed(tmp_path, monkeypatch, size, age, identity):
    monkeypatch.delenv('CODEX_THREAD_ID', raising=False)
    with pytest.raises(ValueError):
        guard.require_context(rollout(tmp_path,size,age,identity))


def test_context_fresh_and_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv('CODEX_THREAD_ID', raising=False)
    guard.require_context(rollout(tmp_path))
    guard.require_context(rollout(tmp_path,60000))
    assert 'warning' in capsys.readouterr().err


def test_authorized_in_place_keeps_identity_and_freshness(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv('CODEX_THREAD_ID', raising=False)
    args = rollout(tmp_path, 150000)
    args.continue_in_place = True
    guard.require_context(args)
    assert 'checkpoint' in capsys.readouterr().err
    for age, identity in [(901, 'test-context'), (0, 'other')]:
        args = rollout(tmp_path, 150000, age, identity)
        args.continue_in_place = True
        with pytest.raises(ValueError):
            guard.require_context(args)


def test_environment_identity_cannot_be_overridden(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_THREAD_ID','real-context')
    with pytest.raises(ValueError):
        guard.require_context(rollout(tmp_path))


def test_missing_context_blocks(monkeypatch):
    monkeypatch.delenv('CODEX_THREAD_ID',raising=False)
    with pytest.raises(ValueError):
        guard.require_context(SimpleNamespace(rollout=None,context_thread=None))


def test_nested_large_result_saved_losslessly(tmp_path, capsys):
    value = {'result_ref': {'items':[{'text':'evidence' * 5000}]}}
    guard.emit_bounded(value,root=tmp_path)
    out = capsys.readouterr().out
    assert len(out) <= 12000 and 'evidence' * 10 not in out
    result = json.loads(out)
    assert not result['data_emitted']
    assert json.loads(Path(result['artifact']).read_text(encoding='utf-8')) == value
    page = guard.read_artifact(result['artifact'],'/result_ref/items/0/text',0,100)
    assert page['next_offset'] == 100 and not page['reading_recorded']


def test_small_output_preserved_and_budget_cannot_expand(tmp_path,capsys):
    guard.emit_bounded({'ok':True},root=tmp_path)
    assert json.loads(capsys.readouterr().out) == {'ok':True}
    guard.emit_bounded('x' * 13000,max_chars=1000000,root=tmp_path)
    assert len(capsys.readouterr().out) <= 12000


def test_manual_read_guard_blocks_before_http(monkeypatch,capsys):
    reader = importlib.import_module('manual_task_read')
    monkeypatch.delenv('CODEX_THREAD_ID',raising=False)
    monkeypatch.setattr(sys,'argv',['read','section','--task','1','--section','news','--sha256','a'*64])
    monkeypatch.setattr(reader.requests,'get',lambda *a,**k: pytest.fail('HTTP must not run'))
    with pytest.raises(SystemExit) as exc:
        reader.main()
    assert exc.value.code == 2 and 'blocked' in capsys.readouterr().err


@pytest.mark.parametrize('module,args', [
    ('research_workspace',['page','--bundle','must-not-be-loaded.json']),
    ('research_handoff',['read','--root','unused','--bundle','must-not-be-loaded.json'])])
def test_other_entrypoints_block_before_loading(module,args,monkeypatch,capsys):
    cli = importlib.import_module(module)
    monkeypatch.delenv('CODEX_THREAD_ID',raising=False)
    monkeypatch.setattr(sys,'argv',[module,*args])
    monkeypatch.setattr(cli,'load_bundle',lambda _: pytest.fail('No evidence may load'))
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert 'must-not-be-loaded' not in capsys.readouterr().err


def test_artifact_fragment_coverage_and_tamper(tmp_path,capsys):
    value = 'abc' * 6000
    guard.emit_bounded({'long':value},root=tmp_path)
    path = Path(json.loads(capsys.readouterr().out)['artifact'])
    offset, chunks = 0, []
    while offset is not None:
        result = guard.read_artifact(path,'/long',offset,4000)
        chunks.append(result['data'])
        offset = result['next_offset']
    assert ''.join(chunks) == value
    path.write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError,match='hash_mismatch'):
        guard.read_artifact(path)


def test_closed_gate_leaves_checkpoint_command_available(monkeypatch,capsys):
    cli = importlib.import_module('research_workspace')
    monkeypatch.setattr(sys,'argv',['workspace','render','--input','mock'])
    monkeypatch.setattr(cli,'require_context',lambda _: pytest.fail('Saving is not evidence expansion'))
    monkeypatch.setattr(cli,'load',lambda _: {})
    monkeypatch.setattr(cli.research,'render_report',lambda _: None)
    monkeypatch.setattr(cli.research,'save_artifact',lambda *a: 'local-report')
    monkeypatch.setattr(cli.research,'save_markdown',lambda *a: 'local-md')
    cli.main()
    assert json.loads(capsys.readouterr().out)['sent'] is False
