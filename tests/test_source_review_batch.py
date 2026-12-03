import json
import time

import pytest

from flwu import history as h, review_batch as inbox, source_gate as gate
from flwu import source_review_batch as batch, update, workflow as w
from flwu import workflow_report as report
from flwu.workflow_short import maintenance, unresolved
from tests.test_inline_review_integration import ROOT, checked_next, invoke
from tests.test_opinion_discovery import Server


def prepare(root, count=4):
    root.mkdir()
    db, run = root / 'history.sqlite', root / 'run'
    registry = dict(schema_version=1, stream='weekly', review_protocol=gate.PROTOCOL,
                    sources=[dict(id=gate.source_id(url), url=url)
                             for url in (f'https://court.gov/profile-{n}' for n in range(count))])
    pinned = root / 'registry.json'
    w.write(pinned, registry)
    server = Server([])

    def fetch(version):
        day = {'before': 16, 'after': 22, 'replacement': 23}[version]

        def response(url):
            meta, data = server(url)
            if url.startswith('https://court.gov/profile-'):
                number = url.rsplit('-', 1)[1]
                return dict(meta, content_type='text/html', retrieved_at=f'2026-10-{day}T14:00:00+00:00'), (
                    f'<title>Fixture {number}</title><p data-revision="{version}">Profile {number} office hours</p>'
                ).encode()
            return meta, data
        return response

    with h.database(db) as conn:
        h.record(conn, stream='weekly', mode='manual_research', scope={}, run_id='initial',
                 payload=dict(status='incomplete', contract={}, checks=[], findings=[], drafts=[]), artifacts={})
        gate.run(conn, registry, 'prior', fetch=fetch('before'))
    w.initialize(run, db, pinned, 'trial', start='2026-10-15', end='2026-10-22')
    with h.database(db) as conn:
        update.run(conn, registry, 'trial', run, start='2026-10-15', end='2026-10-22', fetch=fetch('after'))
    w.inspect(run, emit=True)
    return run, db, registry, fetch


def receipt(conn, card):
    template = w.read(card['receipt_template'])
    obs = w.read(card['packet'])['inputs']['observation']
    support = {}
    for side, prefix in (('current', ''), ('previous', 'previous_')):
        digest = obs[prefix + 'text_sha256']
        support[side] = [dict(sha256=obs[prefix + 'sha256'], text_sha256=digest,
                              quote=gate.blob(conn, digest).decode(), locator='Fixture profile')]
    template.update(reviewer='Fixture reviewer', summary='Office hours match both extracts.',
                    review_scope='Fixture office hours and original paragraph attribute.', outcome='no_relevant_change')
    template['support'].update(support, reason='Only the revision attribute changes on the office-hours paragraph.')
    review = template['raw_change_review']
    review['method'] = 'Compare both acquired HTML paragraphs and their exact text.'
    for group in review['groups']:
        group.update(observed_change='The data-revision value changed from before to after.',
                     impact='The fixture paragraph and its displayed office hours match.', unresolved=False)
    return template


def answers(db, state):
    with h.database(db) as conn:
        return {card['task_handle']: receipt(conn, card) for card in state['cards']}


def saved(db, run):
    with h.database(db) as conn:
        return {value['task']['identity']: value['receipt'] for value in w.accepted(conn, w.load(run)).values()}


def test_four_source_batch_matches_sequential_and_refreshes_once(tmp_path, monkeypatch):
    serial_run, serial_db, _, _ = prepare(tmp_path / 'serial')
    run, db, _, _ = prepare(tmp_path / 'batch')
    real_refresh = update.refresh
    refresh_calls = []

    def counted(*args, **kwargs):
        started = time.perf_counter()
        value = real_refresh(*args, **kwargs)
        refresh_calls.append(time.perf_counter() - started)
        return value

    monkeypatch.setattr(inbox, '_kick', lambda *a, **kw: None)
    serial_config = w.load(serial_run)
    with h.database(serial_db) as conn:
        cases = [entry['packet'] for entry in unresolved(conn, serial_config).values()
                 if entry['task_kind'] == 'source_review']
    assert len(cases) == 4
    monkeypatch.setattr(update, 'refresh', counted)
    serial_started = time.perf_counter()
    for packet in cases:
        card = maintenance(serial_run, packet)
        with h.database(serial_db) as conn:
            value = receipt(conn, card)
        w.write(card['save_receipt'], value)
        w.submit_and_next(serial_run, packet, card['save_receipt'])
    serial_elapsed = time.perf_counter() - serial_started
    assert len(refresh_calls) == 12
    serial_refresh = sum(refresh_calls)
    refresh_calls.clear()
    batch_started = time.perf_counter()
    first = batch.next_batch(run)
    assert len(first['cards']) == 4
    assert len(refresh_calls) == 1
    submitted = answers(db, first)
    raw = json.dumps(submitted, indent=2).encode()
    assert batch.submit(run, first['task_handle'], raw)['pending_acceptance'] == 4
    assert len(refresh_calls) == 1
    with inbox._inbox(run, source=True) as local:
        assert local.execute('SELECT original FROM submissions').fetchone()[0] == raw
    batch.process(run)
    batch_elapsed = time.perf_counter() - batch_started
    assert len(refresh_calls) == 2
    assert batch.submit(run, first['task_handle'], raw)['submission']['replayed']
    assert saved(db, run) == saved(serial_db, serial_run)
    for history, run_directory in ((serial_db, serial_run), (db, run)):
        with h.database(history) as conn:
            assert not unresolved(conn, w.load(run_directory))
    print(f'Four-card fixture: serial {serial_elapsed:.3f}s ({serial_refresh:.3f}s refresh), '
          f'batch {batch_elapsed:.3f}s ({sum(refresh_calls):.3f}s refresh)')


def test_source_batch_recovery_and_independent_rejection(tmp_path, monkeypatch):
    run, db, _, _ = prepare(tmp_path / 'batch')
    monkeypatch.setattr(inbox, '_kick', lambda *a, **kw: None)
    first = batch.next_batch(run)
    values = answers(db, first)
    bad = first['cards'][-1]['task_handle']
    values[bad]['raw_change_review']['groups'][0]['unresolved'] = True
    batch.submit(run, first['task_handle'], json.dumps(values).encode())
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise RuntimeError('Interrupted after domain validation')

        patch.setattr(w, 'save_decision', interrupt)
        with pytest.raises(RuntimeError, match='Interrupted'):
            batch.process(run)
    assert batch.next_batch(run)['pending_acceptance'] == 4
    with pytest.raises(ValueError, match='Finish the source batches'):
        report.prepare(run)
    batch.process(run)
    following = batch.next_batch(run)
    assert following['phase'] == 'source_batch_issues'
    assert following['accepted'] == 3
    assert len(following['issues']) == 1 and following['issues'][0]['task_handle'] == bad
    correction = batch.correction(run, bad)
    assert correction['cards'] == [first['cards'][-1]]
    batch.submit(run, correction['task_handle'], json.dumps({bad: None}).encode())
    batch.process(run)
    assert not batch.active(run)
    assert len(saved(db, run)) == 3
    config = w.load(run)
    with h.database(db) as conn:
        assert len(gate.reviews(conn, 'weekly')) == 3
        assert len(unresolved(conn, config)) == 1
    assert [notice['kind'] for notice in inbox.events(run, source=True)['events']] == [
        'worker_failed', 'card_flagged', 'card_flagged']


def test_source_batch_cli_reissues_stale_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(w, 'ROOT', ROOT)
    run, db, registry, fetch = prepare(tmp_path / 'batch')
    first = batch.next_batch(run)
    assert checked_next(run, tmp_path)['task_handle'] == first['task_handle']
    with h.database(db) as conn:
        gate.run(conn, registry, 'replacement', fetch=fetch('replacement'))
    reply = invoke(first, answers(db, first), tmp_path)
    assert reply.returncode == 0, reply.stderr.decode()
    assert json.loads(reply.stdout)['submission']['saved']
    batch.process(run)
    next_state = batch.next_batch(run)
    assert len(next_state['issues']) == 4
    assert all(issue['status'] == 'stale' for issue in next_state['issues'])
    assert next_state['task_handle'] != first['task_handle']
    assert saved(db, run) == {}


def test_source_batch_reissues_card_after_shared_finding_changes(tmp_path, monkeypatch):
    run, db, _, _ = prepare(tmp_path / 'batch')
    monkeypatch.setattr(inbox, '_kick', lambda *a, **kw: None)
    state = batch.next_batch(run)
    first, second = state['cards'][:2]
    values = answers(db, state)
    cites = []
    for card in (first, second):
        observed = w.read(card['packet'])['inputs']['observation']
        cites.append(dict(url=observed['url'], retrieved_at=observed['retrieved_at'],
                          **values[card['task_handle']]['support']['current'][0]))
    first_value = values[first['task_handle']]
    first_value.update(outcome='updated_findings', findings=[
        dict(key='shared-office-hours', kind='source_change', facts={'summary': first_value['summary']},
             expected_version=None, citations=cites)
    ])
    batch.submit(run, state['task_handle'], json.dumps(values).encode())
    batch.process(run)
    following = batch.next_batch(run)
    assert following['accepted'] == 3
    [issue] = following['issues']
    assert issue['identity'] == second['identity'] and issue['status'] == 'stale'
    assert 'related finding changed' in issue['error']
    [reissued] = following['cards']
    assert reissued['identity'] == second['identity'] and reissued['task_handle'] != second['task_handle']
    [finding] = w.read(reissued['review_guide'])['inputs']['prior_findings_index']
    assert finding['key'] == 'shared-office-hours' and finding['expected_version']


def test_source_lookahead_and_partial_replies(tmp_path, monkeypatch):
    run, db, _, _ = prepare(tmp_path / 'batch', count=8)
    monkeypatch.setattr(inbox, '_kick', lambda *args, **kwargs: None)
    first = batch.next_batch(run)
    values = answers(db, first)
    handle = next(iter(values))
    reply = batch.submit(run, first['task_handle'], json.dumps({handle: values.pop(handle)}).encode())
    assert {card['task_handle'] for card in reply['cards']} == set(values)
    with monkeypatch.context() as patch:
        patch.setattr(w, 'latest_queue', lambda *args, **kwargs: pytest.fail('Unexpected queue refresh'))
        batch.process(run)
        assert batch.next_batch(run)['accepted'] == 1
        second = batch.submit(run, first['task_handle'], json.dumps(values).encode())
        assert second['task_handle'] != first['task_handle']
        batch.process(run)
        assert batch.next_batch(run)['accepted'] == len(first['cards'])
    assert not {c['identity'] for c in first['cards']} & {c['identity'] for c in second['cards']}
