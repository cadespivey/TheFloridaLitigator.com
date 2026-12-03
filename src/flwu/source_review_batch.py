"""Durable batches of existing source maintenance receipts."""
import json
from pathlib import Path

from flwu import county_baseline_link, derived_cache, history as h
from flwu import review_batch as inbox, source_gate as gate, workflow as w
from flwu import workflow_short as short


def _active(db):
    return (inbox._needs_worker(db, source=True) or db.execute(
        "SELECT 1 FROM cards WHERE state IN ('ready','rejected') LIMIT 1"
    ).fetchone() is not None)


def active(run_dir):
    if not inbox.enabled(run_dir, source=True):
        return False
    with inbox._inbox(run_dir, source=True) as db:
        inbox._session(db, inbox._config(run_dir))
        return _active(db)


def require_drained(config):
    if active(config['run_dir']):
        raise ValueError('Finish the source batches with workflow review-source-batch before preparing the report')


def _command(config, action='review-source-batch', handle=None):
    args = ('--task', handle) if handle is not None else ()
    return w.command(config, 'workflow', action, '--run-dir', config['run_dir'], *args)


def _basis(conn, config):
    target = config['registry']['stream']
    return dict(evidence=inbox._evidence(conn, config), research=inbox._tip(conn, target),
                publication=derived_cache.dependencies(conn, ()))


def _check_current(conn, config, basis, task, receipt):
    if (not inbox._evidence_current(conn, config, basis['evidence'])
            or derived_cache.dependencies(conn, ()) != basis['publication']):
        raise inbox.StaleEvidence('Acquired evidence or baseline changed. Open a fresh source card.')
    target = config['registry']['stream']
    inputs = task['inputs']
    keys = {f['key'] for f in inputs.get('prior_findings', [])}
    findings = receipt.get('findings', []) if isinstance(receipt, dict) else []
    if isinstance(findings, list):
        keys.update(f['key'] for f in findings if isinstance(f, dict) and isinstance(f.get('key'), str))
    url = inputs['url']
    for row in conn.execute('SELECT payload FROM captures WHERE stream=? AND seq>? ORDER BY seq',
                            (target, basis['research'])):
        payload = json.loads(row[0])
        review = payload.get('source_gate_review')
        if not review or review['source_id'] == task['identity']:
            raise inbox.StaleEvidence('Source review inputs changed. Open a fresh source card.')
        if any(f['key'] in keys or any(c['url'] == url for c in f['citations'])
               for f in payload.get('findings', [])):
            raise inbox.StaleEvidence('A related finding changed. Open a fresh source card.')


def _prepare(conn, config, db, size):
    base = _basis(conn, config)
    queue = w.latest_queue(conn, config, refresh=True)
    if queue is None or not w.available_reviews(queue):
        return []
    if (any(task.get('requires_content_correction') for task in queue['source_reviews']['tasks'])
            or w.source_correction(conn, config, queue)):
        return []
    base['registry'] = queue['source_reviews']['registry_sha256']
    checkpoints = short.unresolved(conn, config)
    source_ids = {check['identity'] for check in checkpoints.values() if check['task_kind'] == 'source_review'}
    deferred = {row[0] for row in db.execute(
        "SELECT json_extract(task,'$.packet_sha256') FROM cards WHERE state='deferred'")}
    accepted = w.accepted(conn, config)
    cards = []
    for task in w.tasks(conn, config, queue):
        if task['kind'] != 'source_review':
            break
        digest = task['packet_sha256']
        if task['identity'] not in source_ids or digest in accepted or digest in deferred:
            continue
        # Missing extraction needs its existing recovery path.
        if not task['inputs']['observation'].get('text_sha256'):
            continue
        check = checkpoints.get(digest)
        exception = None
        if check:
            if check['task'] != task:
                raise ValueError('Unresolved checkpoint packet changed')
            w.verify_projections(check)
        else:
            # A related finding can change the packet while the source itself
            # still needs maintenance. Reissue using the existing review path.
            _, exception = short.view(conn, config, task, emit=False, checkpoints=checkpoints)
            if not exception:
                continue
        card = w.materialize(config, task, conn)
        if exception:
            short.checkpoint(conn, config, task, exception['reason'], exception['category'])
        card.pop('command')
        bundle = dict(basis=base, card=card)
        handle = h.sha([inbox._binding(config), task, bundle])[:32]
        cards.append((handle, h.canonical(task), h.canonical(bundle)))
        if len(cards) == 2 * size:
            break
    if (base['research'] != inbox._tip(conn, config['registry']['stream'])
            or not inbox._evidence_current(conn, config, base['evidence'])
            or base['publication'] != derived_cache.dependencies(conn, ())):
        raise ValueError('Source inputs changed during batch preparation. Request the next batch again.')
    return cards


def _store_cards(db, config, cards):
    size = inbox._session(db, config)['size']
    group = []
    used = 0
    for row in cards:
        inputs = json.loads(row[1])['inputs']
        evidence = {Path(inputs[key]) for key in ('current-text_path', 'previous-text_path',
                    'raw_comparison_path', 'raw_comparison_decoded_path') if inputs.get(key)}
        length = len(row[2].encode()) + sum(path.stat().st_size for path in evidence)
        if group and (len(group) >= size or used + length > inbox.MAX_BATCH_BYTES):
            _store_batch(db, config, group)
            group, used = [], 0
        group.append(row)
        used += length
    if group:
        _store_batch(db, config, group)


def _store_batch(db, config, cards):
    if not cards:
        return
    handle = h.sha([inbox._binding(config), [row[0] for row in cards]])[:32]
    number = db.execute("INSERT INTO batches(handle,state) VALUES (?,'ready')", (handle,)).lastrowid
    db.executemany("INSERT INTO cards(handle,task,bundle,batch,state) VALUES (?,?,?,?,'ready')",
                   ((*card, number) for card in cards))


def _state(db, config):
    with db:
        db.execute('BEGIN IMMEDIATE')
        batch = db.execute("SELECT number,handle FROM batches WHERE state IN ('ready','open') ORDER BY number LIMIT 1").fetchone()
        if batch:
            db.execute("UPDATE batches SET state='open' WHERE number=?", (batch['number'],))
        counts = dict(db.execute('SELECT state,count(*) FROM cards GROUP BY state'))
        issues = [dict(identity=row['identity'], task_handle=row['handle'], status=row['state'], error=row['error'],
                       **({'command': _command(config, handle=row['handle'])} if row['state'] == 'rejected' else {}))
                  for row in db.execute("SELECT json_extract(task,'$.identity') AS identity,handle,state,error "
                                        "FROM cards WHERE state IN ('rejected','stale','deferred') ORDER BY position")]
        session = inbox._session(db, config)
    state = dict(complete=False, resume_command=_command(config), issues=issues,
                 accepted=counts.get('accepted', 0), pending_acceptance=counts.get('pending', 0))
    if session and session['worker_error']:
        state['background_error'] = session['worker_error']
    if inbox._stall(db, source=True):
        state['worker_stalled'] = True
    if batch:
        cards = [dict(task_handle=row['handle'], **json.loads(row['bundle'])['card'])
                 for row in db.execute("SELECT handle,bundle FROM cards WHERE batch=? AND state='ready' ORDER BY position",
                                       (batch['number'],))]
        return dict(state, phase='source_review', review_mode='maintenance_batch', task_handle=batch['handle'],
                    cards=cards, command=_command(config, 'submit-source-batch', batch['handle']),
                    submission_format='Send a JSON object mapping decided card handles to their completed receipts or null to keep its checkpoint open.')
    if inbox._needs_worker(db, source=True):
        return dict(state, phase='source_batch_pending', command=_command(config))
    if counts.get('rejected'):
        return dict(state, phase='source_batch_issues')
    return dict(state, phase='source_batch_drained',
                command=w.command(config, 'workflow', 'next-task', '--run-dir', config['run_dir']))


def _resume(db, config):
    state = _state(db, config)
    if inbox._needs_worker(db, source=True):
        if error := inbox._kick(config, source=True):
            state['background_error'] = error
    return state


def next_batch(run_dir, size=inbox.DEFAULT_SIZE, *, start=True):
    if size not in (3, 4, 5):
        raise ValueError('Choose a batch size of 3, 4 or 5')
    config = inbox._config(run_dir)
    with inbox._inbox(run_dir, source=True) as db:
        inbox._session(db, config)
        if start and not _active(db):
            from flwu.review_transport import _reply_lock
            with inbox._worker_lock(run_dir, source=True) as acquired:
                if not acquired:
                    return dict(phase='source_batch_pending', complete=False, command=_command(config))
                if not _active(db):
                    session = inbox._session(db, config)
                    config = w.load(run_dir)
                    with _reply_lock(config), w.locked(config), h.database(config['database']) as conn:
                        inbox.require_drained(config)
                        county_baseline_link.ensure(conn, config)
                        cards = _prepare(conn, config, db, session['size'] if session else size)
                        with db:
                            db.execute('BEGIN IMMEDIATE')
                            if not session:
                                db.execute('INSERT INTO session VALUES (1,?,?,?,?,NULL)',
                                           (inbox._binding(config), '{}', size, 0))
                            _store_cards(db, config, cards)
                            inbox._progress(db)
        return _resume(db, config)


def correction(run_dir, handle):
    if not inbox.enabled(run_dir, source=True):
        raise ValueError('Start source maintenance with workflow review-source-batch')
    config = inbox._config(run_dir)
    with inbox._inbox(run_dir, source=True) as db:
        inbox._session(db, config)
        row = db.execute('SELECT c.bundle,c.error,b.handle FROM cards c JOIN batches b ON c.batch=b.number '
                         "WHERE c.handle=? AND c.state='rejected'", (handle,)).fetchone()
    if row is None:
        raise ValueError('Use a rejected source card handle from this run')
    return dict(phase='source_review', complete=False, review_mode='maintenance_batch_correction',
                cards=[dict(task_handle=handle, **json.loads(row['bundle'])['card'])], error=row['error'],
                task_handle=row['handle'], command=_command(config, 'submit-source-batch', row['handle']),
                submission_format='Send a JSON object mapping this card handle to its corrected receipt or null.')


def submit(run_dir, handle, original):
    if not inbox.enabled(run_dir, source=True):
        raise ValueError('Start source maintenance with workflow review-source-batch')
    config = inbox._config(run_dir)
    with inbox._inbox(run_dir, source=True) as db:
        inbox._session(db, config)
        submission = inbox._save_submission(db, handle, original, source=True)
        return dict(_resume(db, config), submission=submission)


class InvalidReceipt(ValueError):
    pass


def _accept(conn, config, registry, task, bundle, receipt, decision):
    if receipt is None:
        return 'deferred', 'Source checkpoint left open.'
    if not isinstance(receipt, dict):
        raise InvalidReceipt('Supply the completed source receipt or null to keep the checkpoint open')
    observed = task['inputs']['observation']
    if (receipt.get('source_id'), receipt.get('observation_capture_id'), receipt.get('sha256')) != (
            task['identity'], observed['capture_id'], observed['sha256']):
        raise InvalidReceipt('Receipt must match this card’s exact source and observation')
    if decision:
        if decision['task'] != task or decision['receipt'] != receipt:
            raise inbox.StaleEvidence('This source already has a different accepted decision')
        w.write(w.projection_folder(config, 'accepted') / (task['packet_sha256']+'.json'), decision, immutable=True)
        return 'accepted', None
    if w.read(task['packet_path']) != task:
        raise ValueError('Prepared source packet was modified')
    submission = dict(kind='submission', task=task, receipt=receipt)

    def check_current():
        _check_current(conn, config, bundle['basis'], task, receipt)

    # A durable submission can recover the exact domain receipt after a crash.
    if not conn.execute('SELECT 1 FROM captures WHERE stream=? AND run_id=? LIMIT 1',
                        (w.stream(config), h.sha(submission))).fetchone():
        check_current()
        w.record(conn, config, submission)
    try:
        result = gate.accept(conn, registry, receipt, check_current=check_current)
    except inbox.StaleEvidence:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise InvalidReceipt(str(exc)) from exc
    w.save_decision(conn, config, task, receipt, result)
    return 'accepted', None


def _process(db, conn, config, session):
    registry = gate.load_registry(Path(config['run_dir']) / 'expanded-registry.json')
    registry_digest = h.sha(registry)
    batch = db.execute("SELECT number FROM batches WHERE state='closed' OR number IN "
                       "(SELECT batch FROM cards WHERE state='pending') ORDER BY number LIMIT 1").fetchone()
    if not batch:
        return
    number = batch['number']
    pending = db.execute(
        "SELECT c.*,a.answer,a.number AS answer_number,"
        "(SELECT count(*) FROM answers WHERE card=c.position) AS attempts "
        "FROM cards c JOIN answers a ON a.number=(SELECT max(number) FROM answers WHERE card=c.position) "
        "WHERE c.batch=? AND c.state='pending' ORDER BY c.position", (number,)).fetchall()
    for row in pending:
        task, bundle = json.loads(row['task']), json.loads(row['bundle'])
        if h.sha([session['binding'], task, bundle])[:32] != row['handle']:
            raise ValueError('Prepared source card binding changed')
        if registry_digest != bundle['basis']['registry']:
            raise ValueError('Expanded registry differs from the prepared source batch')
        try:
            status, error = _accept(conn, config, registry, task, bundle, json.loads(row['answer']),
                                    w.accepted(conn, config, packet_sha256=task['packet_sha256']).get(task['packet_sha256']))
        except inbox.StaleEvidence as exc:
            status, error = 'stale', str(exc)
        except InvalidReceipt as exc:
            status, error = ('rejected' if row['attempts'] == 1 else 'deferred'), str(exc)
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE cards SET state=?,error=? WHERE position=?', (status, error, row['position']))
            inbox._progress(db)
            if status != 'accepted':
                inbox._hook(db, f"card:{row['answer_number']}", 'card_flagged', identity=task['identity'],
                            task_handle=row['handle'], status=status, error=error)
    if db.execute("SELECT 1 FROM batches WHERE number=? AND state='open'", (number,)).fetchone():
        return  # Partial reply. The remaining cards still belong to the reviewer.
    other = db.execute("SELECT 1 FROM batches WHERE number<>? AND state IN ('ready','open','closed') LIMIT 1",
                       (number,)).fetchone()
    rejected = db.execute("SELECT 1 FROM cards WHERE state='rejected' LIMIT 1").fetchone()
    if other:
        cards = []
    elif rejected:
        w.latest_queue(conn, config, refresh=True)
        cards = []
    else:
        cards = _prepare(conn, config, db, session['size'])
    with db:
        db.execute('BEGIN IMMEDIATE')
        # Corrections may arrive while the refresh is running. Keep the batch
        # closed if any new durable answers are waiting for the same worker.
        if not db.execute("SELECT 1 FROM cards WHERE batch=? AND state='pending'", (number,)).fetchone():
            db.execute("UPDATE batches SET state='settled' WHERE number=?", (number,))
            _store_cards(db, config, cards)
        inbox._progress(db)


def process(run_dir):
    if not inbox.enabled(run_dir, source=True):
        return
    config = w.load(run_dir)
    with inbox._inbox(run_dir, source=True) as db, inbox._worker_lock(run_dir, wait=True, source=True):
        session = inbox._session(db, config)
        if not session or not inbox._needs_worker(db, source=True):
            return
        try:
            with inbox._watch_worker(run_dir, source=True), w.locked(config), h.database(config['database']) as conn:
                while inbox._needs_worker(db, source=True):
                    _process(db, conn, config, session)
        except Exception as exc:
            inbox._worker_failure(db, str(exc))
            raise
