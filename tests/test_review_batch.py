import json
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from flwu import history as h, opinion_discovery as opinions, review_batch as batches, workflow as w
from flwu import source_gate as gate
from flwu import workflow_report as report
from flwu.review_transport import _reply_lock
from tests.test_inline_review_integration import ROOT, checked_next, invoke
from tests.test_opinion_discovery import opinion, pdf_bytes
from tests.test_workflow import answer, environment


def review(tmp_path, count):
    run, db, _, _ = environment(tmp_path, entries=[opinion(n) for n in range(1, count + 1)])
    while (source := w.inspect(run, emit=True))['phase'] == 'source_review':
        answer(run, db, source)
    assert source['phase'] == 'opinion_review'
    return run, db


def answers(state):
    return {c['task_handle']: dict(relevance='relevant', summary='Commercial outcome.',
                                 holding='Commercial holding.', disposition='Affirmed.',
                                 authors=['Example'], evidence=['C1']) for c in state['cards']}


def no_statewide_refresh(*args, **kwargs):
    pytest.fail('Ordinary batch intake/acceptance must not rebuild the statewide queue')


def test_lookahead_reply_and_independent_rejection(tmp_path, monkeypatch):
    run, db = review(tmp_path, 9)
    monkeypatch.setattr(batches, '_kick', lambda *_: None)
    first = batches.next_batch(run)
    assert len(first['cards']) == 4
    monkeypatch.setattr(w, 'latest_queue', no_statewide_refresh)
    monkeypatch.setattr(opinions, 'review_queue', no_statewide_refresh)
    batches.process(run)
    with batches._inbox(run) as inbox:
        assert dict(inbox.execute('SELECT state,count(*) FROM batches GROUP BY state')) == {'open': 1, 'ready': 1}

    submitted = answers(first)
    bad_handle = first['cards'][0]['task_handle']
    submitted[bad_handle]['evidence'] = ['missing']
    partial = batches.submit(run, first['task_handle'], json.dumps({bad_handle: submitted.pop(bad_handle)}).encode())
    assert partial['task_handle'] == first['task_handle'] and partial['pending_acceptance'] == 1
    assert {c['task_handle'] for c in partial['cards']} == set(submitted)
    raw = json.dumps(submitted, indent=2).encode()
    second = batches.submit(run, first['task_handle'], raw)
    assert second['accepted'] == 0 and second['pending_acceptance'] == 4
    assert second['submission']['saved'] and len(second['cards']) == 4
    assert second['task_handle'] != first['task_handle']
    assert batches.submit(run, first['task_handle'], raw)['submission']['replayed']
    with batches._inbox(run) as inbox:
        assert inbox.execute('SELECT original FROM submissions WHERE digest=?', (h.sha(raw),)).fetchone()[0] == raw
    batches.process(run)
    resumed = batches.next_batch(run)
    assert resumed['task_handle'] == second['task_handle']
    assert resumed['accepted'] == 3 and resumed['pending_acceptance'] == 0
    issue, = resumed['issues']
    assert issue['task_handle'] == bad_handle and 'evidence IDs' in issue['error']
    notices = batches.events(run)
    flagged, = notices['events']
    assert flagged['kind'] == 'card_flagged' and flagged['task_handle'] == bad_handle
    assert flagged['status'] == 'rejected'
    assert batches.events(run, after=notices['next_cursor'])['events'] == []
    correction = batches.correction(run, bad_handle)
    assert correction['cards'] == [first['cards'][0]]

    tail = batches.submit(run, second['task_handle'], json.dumps(answers(second)).encode())
    assert len(tail['cards']) == 1
    waiting = batches.submit(run, tail['task_handle'], json.dumps(answers(tail)).encode())
    assert waiting['phase'] == 'review_batch_pending'
    batches.process(run)
    assert batches.next_batch(run)['phase'] == 'review_batch_issues'
    corrected = {bad_handle: answers(first)[bad_handle]}
    batches.submit(run, correction['task_handle'], json.dumps(corrected).encode())
    batches.process(run)
    with h.database(db) as conn:
        opinions_saved = [d for d in w.accepted(conn, w.load(run)).values() if d['task']['kind'] == 'opinion_review']
        assert len(opinions_saved) == 9
        assert all(d['receipt']['citations'][0]['quote'] in
                   gate.blob(conn, d['receipt']['citations'][0]['text_sha256']).decode()
                   for d in opinions_saved)


def test_worker_recovers_after_domain_commit(tmp_path, monkeypatch):
    run, db = review(tmp_path, 1)
    monkeypatch.setattr(batches, '_kick', lambda *_: None)
    first = batches.next_batch(run)
    batches.submit(run, first['task_handle'], json.dumps(answers(first)).encode())

    def interrupted(*args):
        raise RuntimeError('interrupted before workflow decision')

    with monkeypatch.context() as patch:
        patch.setattr(w, 'save_decision', interrupted)
        with pytest.raises(RuntimeError, match='interrupted'):
            batches.process(run)
    waiting = batches.next_batch(run)
    assert waiting['pending_acceptance'] == 1 and 'interrupted' in waiting['background_error']
    assert [event['kind'] for event in batches.events(run)['events']] == ['worker_failed']
    with pytest.raises(ValueError, match='Finish the opinion batches'):
        report.prepare(run)
    batches.process(run)
    next_state = batches.next_batch(run)
    assert next_state['phase'] == 'publication_verification'
    with h.database(db) as conn:
        rows = conn.execute("SELECT count(*) FROM captures WHERE stream='weekly' AND json_type(payload,'$.opinion_review')='object'")
        assert rows.fetchone()[0] == 1
        assert sum(d['task']['kind'] == 'opinion_review' for d in w.accepted(conn, w.load(run)).values()) == 1


def test_changed_opinion_evidence_cannot_accept_prefetched_answer(tmp_path, monkeypatch):
    run, db = review(tmp_path, 5)
    monkeypatch.setattr(batches, '_kick', lambda *_: None)
    first = batches.next_batch(run)
    batches.process(run)
    with h.database(db) as conn:
        expanded = gate.load_registry(run / 'expanded-registry.json')
        pdf = first['cards'][0]['source']

        def changed(url):
            return dict(url=url, resolved_url=url, retrieved_at=h.now(), success=True, http_status=200,
                        content_type='application/pdf'), pdf_bytes('Revised opinion.')

        gate.run(conn, dict(expanded, sources=[s for s in expanded['sources'] if s['url'] == pdf]),
                 'replacement', fetch=changed)
    second = batches.submit(run, first['task_handle'], json.dumps(answers(first)).encode())
    # The returned lookahead can race a source change, so even that issued batch
    # must pass the guard before any answer can become an accepted decision.
    if second.get('review_mode') == 'inline_batch':
        batches.submit(run, second['task_handle'], json.dumps(answers(second)).encode())
    batches.process(run)
    current = batches.next_batch(run)
    assert current['phase'] == 'opinion_review' and current['review_mode'] == 'inline_answer'
    assert len(current['batch_issues']) >= 4
    assert all(issue['status'] == 'stale' for issue in current['batch_issues'])
    with h.database(db) as conn:
        assert all(d['task']['kind'] != 'opinion_review' for d in w.accepted(conn, w.load(run)).values())


def test_real_cli_saves_batch_to_sqlite_and_background_worker_accepts(tmp_path, monkeypatch):
    monkeypatch.setattr(w, 'ROOT', ROOT)
    run, db = review(tmp_path, 5)
    config = w.load(run)
    command = w.command(config, 'workflow', 'review-batch', '--run-dir', run, '--batch-size', 5)
    first = subprocess.run(shlex.split(command), cwd=tmp_path, capture_output=True, text=True, check=True)
    batch = json.loads(first.stdout)
    assert len(batch['cards']) == 5
    assert checked_next(run, tmp_path)['task_handle'] == batch['task_handle']
    feed = w.command(config, 'workflow', 'batch-events', '--run-dir', run, '--wait', '--timeout', 1)
    opened = subprocess.run(shlex.split(feed), cwd=tmp_path, capture_output=True, text=True, check=True)
    assert json.loads(opened.stdout) == {'events': [], 'next_cursor': 0, 'active': True}
    submission = subprocess.run(shlex.split(batch['command']), cwd=tmp_path, input=json.dumps(answers(batch)),
                                capture_output=True, text=True, check=True)
    assert json.loads(submission.stdout)['submission']['saved']
    # The foreground worker operation is also a deterministic resume command.
    worker = w.command(config, 'workflow', 'process-batches', '--run-dir', run)
    subprocess.run(shlex.split(worker), cwd=tmp_path, capture_output=True, text=True, check=True)
    with h.database(db) as conn:
        assert sum(d['task']['kind'] == 'opinion_review' for d in w.accepted(conn, config).values()) == 5


def test_twice_rejected_card_preserves_existing_unresolved_gate(tmp_path, monkeypatch):
    run, db = review(tmp_path, 3)
    monkeypatch.setattr(batches, '_kick', lambda *_: None)
    batch = batches.next_batch(run)
    value = answers(batch)
    bad_handle = batch['cards'][0]['task_handle']
    value[bad_handle]['evidence'] = ['invalid']
    batches.submit(run, batch['task_handle'], json.dumps(value).encode())
    batches.process(run)
    assert batches.next_batch(run)['phase'] == 'review_batch_issues'
    different = {bad_handle: dict(value[bad_handle], evidence=[])}
    batches.submit(run, batch['task_handle'], json.dumps(different).encode())
    batches.process(run)
    state = batches.next_batch(run)
    assert state['phase'] == 'review_exceptions'
    assert state['batch_issues'][0]['status'] == 'deferred'
    assert state['exceptions'][0]['category'] == 'answer_validation'
    with h.database(db) as conn:
        assert sum(d['task']['kind'] == 'opinion_review' for d in w.accepted(conn, w.load(run)).values()) == 2


def test_stall_hook_only_applies_to_pending_work_and_deduplicates(tmp_path, monkeypatch):
    run, _ = review(tmp_path, 1)
    monkeypatch.setattr(batches, '_kick', lambda *_: None)
    batch = batches.next_batch(run)

    def age_pending_work():
        with batches._inbox(run) as inbox:
            inbox.execute('UPDATE hook_clock SET progress_at=0')

    age_pending_work()
    assert batches.events(run)['events'] == []
    raw = json.dumps(answers(batch)).encode()
    batches.submit(run, batch['task_handle'], raw)
    assert batches.events(run)['events'] == []
    age_pending_work()
    assert batches.next_batch(run)['worker_stalled']
    feed = batches.events(run)
    assert [event['kind'] for event in feed['events']] == ['worker_stalled']
    assert batches.events(run, after=feed['next_cursor'])['events'] == []
    batches.process(run)
    assert batches.events(run, after=feed['next_cursor'])['events'] == []


def test_worker_watchdog_records_a_stall_while_acceptance_is_blocked(tmp_path, monkeypatch):
    run, _ = review(tmp_path, 1)
    monkeypatch.setattr(batches, '_kick', lambda *_: None)
    monkeypatch.setattr(batches, 'HOOK_POLL_SECONDS', 0.02)
    batch = batches.next_batch(run)
    batches.submit(run, batch['task_handle'], json.dumps(answers(batch)).encode())
    entered, release, notified = Event(), Event(), Event()
    original_accept, original_hook = batches._accept, batches._hook

    def blocked(*args):
        entered.set()
        assert release.wait(5)
        return original_accept(*args)

    def observed(inbox, key, kind, **details):
        original_hook(inbox, key, kind, **details)
        if kind == 'worker_stalled':
            notified.set()

    monkeypatch.setattr(batches, '_accept', blocked)
    monkeypatch.setattr(batches, '_hook', observed)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(batches.process, run)
        try:
            assert entered.wait(3)
            with batches._inbox(run) as inbox:
                inbox.execute('UPDATE hook_clock SET progress_at=0')
            assert notified.wait(3)
        finally:
            release.set()
        future.result()
    assert [event['kind'] for event in batches.events(run)['events']] == ['worker_stalled']


def test_existing_sequential_run_switches_at_a_completed_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(w, 'ROOT', ROOT)
    run, db = review(tmp_path, 5)
    legacy = checked_next(run, tmp_path)
    assert legacy['review_mode'] == 'inline_answer'
    value = next(iter(answers({'cards': [legacy]}).values()))
    reply = invoke(legacy, value, tmp_path)
    assert reply.returncode == 0, reply.stderr.decode()
    next_legacy = json.loads(reply.stdout)
    assert next_legacy['review_mode'] == 'inline_answer'
    config = w.load(run)
    with h.database(db) as conn:
        before = w.accepted(conn, config)
    monkeypatch.setattr(batches, '_kick', lambda *_: None)
    with _reply_lock(config), pytest.raises(ValueError, match='Inline review reply is active'):
        batches.next_batch(run)
    first = batches.next_batch(run)
    assert len(first['cards']) == 4
    assert legacy['review_card']['source'] not in {card['source'] for card in first['cards']}
    assert next_legacy['review_card']['source'] in {card['source'] for card in first['cards']}
    batches.submit(run, first['task_handle'], json.dumps(answers(first)).encode())
    batches.process(run)
    with h.database(db) as conn:
        after = w.accepted(conn, config)
    assert {key: after[key] for key in before} == before
    assert len(after) == len(before) + 4


@pytest.mark.parametrize('changed', [None, 'source', 'protocol'])
def test_answers_buffer_during_collection_and_match_completed_evidence(tmp_path, monkeypatch, changed):
    from flwu import update
    from tests.test_opinion_discovery import Server

    db = tmp_path/'history.sqlite'
    registry = dict(schema_version=1, stream='weekly', review_protocol=gate.PROTOCOL,
                    sources=[dict(id=gate.source_id('https://court.gov/profile'), url='https://court.gov/profile')])
    run = tmp_path/'early'
    with h.database(db) as conn:
        h.record(conn, stream='weekly', mode='manual_research', scope={}, run_id='initial',
                 payload=dict(status='incomplete', contract={}, checks=[], findings=[], drafts=[]), artifacts={})
    w.write(tmp_path/'registry.json', registry)
    w.initialize(run, db, tmp_path/'registry.json', 'early', start='2026-10-15', end='2026-10-22')
    config = w.load(run)
    monkeypatch.setattr(batches, '_kick', lambda *args: None)
    original = batches.stage_acquired_opinions
    offered = []
    def while_collecting(conn, config, expanded):
        original(conn, config, expanded)
        state = batches.next_batch(run, start=False)
        assert state['phase'] == 'opinion_review' and state['acceptance_after_acquisition']
        offered.extend(state['cards'])
        batches.submit(run, state['task_handle'], json.dumps(answers(state)).encode())
        batches.process(run)
        assert not w.accepted(conn, config)
    monkeypatch.setattr(batches, 'stage_acquired_opinions', while_collecting)
    server = Server([opinion()])
    with h.database(db) as conn:
        update.run(conn, registry, 'early', run, start=config['start'], end=config['end'],
                   fetch=server, early_review=True)
        if changed == 'protocol':
            w.set_review_protocol(run, 1, 'Fixture changes the review policy after intake.')
        if changed == 'source':
            def replacement(url):
                meta, raw = server(url)
                return meta, pdf_bytes('Substituted opinion.') if raw and raw.startswith(b'%PDF-') else raw
            gate.run(conn, gate.load_registry(run/'expanded-registry.json'), 'replacement', fetch=replacement)
    batches.process(run)
    with h.database(db) as conn, batches._inbox(run) as local:
        assert len(offered) == 1
        assert local.execute('SELECT state FROM cards').fetchone()[0] == ('stale' if changed else 'accepted')
        saved = w.accepted(conn, config)
        if changed:
            assert not saved
        else:
            decision, = saved.values()
            assert 'opinion_text_path' in decision['task']['inputs']
            assert decision['receipt']['summary'] == 'Commercial outcome.'


def test_early_inbox_drains_when_every_card_needs_sequential_evidence(tmp_path, monkeypatch):
    run, db = review(tmp_path, 2)
    config = w.load(run)
    from flwu import compact_review
    monkeypatch.setattr(compact_review, 'MAX_EVIDENCE_CHARACTERS', 1)
    with h.database(db) as conn:
        batches.stage_acquired_opinions(conn, config, gate.load_registry(run/'expanded-registry.json'))
    with batches._inbox(run) as local:
        assert dict(local.execute('SELECT state,count(*) FROM cards GROUP BY state')) == {'sequential': 2}
        assert batches._state(local, config)['phase'] == 'review_batch_drained'
