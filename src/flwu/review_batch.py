"""Durable intake and lookahead for independent opinion reviews."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, Thread
import time

from flwu import compact_review as compact, county_baseline_link, history as h
from flwu import opinion_discovery as opinions, source_gate as gate, workflow as w
from flwu import workflow_short as short


DEFAULT_SIZE = 4
MAX_BATCH_BYTES = 120_000
MAX_SUBMISSION_BYTES = 256_000
MAX_SOURCE_SUBMISSION_BYTES = 16 * 1024 * 1024
STALL_SECONDS = 120
HOOK_POLL_SECONDS = 2
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS session (
    id INTEGER PRIMARY KEY CHECK (id=1), binding TEXT NOT NULL,
    basis TEXT NOT NULL, size INTEGER NOT NULL, acquisition_complete INTEGER NOT NULL,
    worker_error TEXT
);
CREATE TABLE IF NOT EXISTS batches (
    number INTEGER PRIMARY KEY, handle TEXT NOT NULL UNIQUE, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cards (
    position INTEGER PRIMARY KEY, task TEXT NOT NULL, bundle TEXT,
    handle TEXT UNIQUE, batch INTEGER REFERENCES batches(number),
    state TEXT NOT NULL DEFAULT 'queued', error TEXT
);
CREATE INDEX IF NOT EXISTS cards_state ON cards(state, position);
CREATE INDEX IF NOT EXISTS cards_batch ON cards(batch, position);
CREATE TABLE IF NOT EXISTS submissions (
    digest TEXT PRIMARY KEY, batch INTEGER NOT NULL REFERENCES batches(number),
    original BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS answers (
    number INTEGER PRIMARY KEY, card INTEGER NOT NULL REFERENCES cards(position),
    submission TEXT NOT NULL REFERENCES submissions(digest), answer TEXT NOT NULL,
    UNIQUE(card, answer)
);
CREATE TABLE IF NOT EXISTS hook_clock (
    id INTEGER PRIMARY KEY CHECK (id=1), generation INTEGER NOT NULL, progress_at REAL NOT NULL
);
INSERT OR IGNORE INTO hook_clock VALUES (1,0,CAST(strftime('%s','now') AS REAL));
CREATE TABLE IF NOT EXISTS hook_events (
    sequence INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
    created_at TEXT NOT NULL, details TEXT NOT NULL
);
PRAGMA user_version=2;
COMMIT;
"""


def _folder(run_dir, *, source=False):
    name = 'source-batches' if source else 'opinion-batches'
    return Path(run_dir).resolve() / 'workflow' / name


def enabled(run_dir, *, source=False):
    return (_folder(run_dir, source=source) / 'inbox.sqlite').is_file()


@contextmanager
def _inbox(run_dir, *, source=False):
    folder = _folder(run_dir, source=source)
    folder.mkdir(mode=0o700, exist_ok=True)
    conn = sqlite3.connect(folder / 'inbox.sqlite', isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            conn.execute('PRAGMA journal_mode=WAL')
        if version in (0, 1):
            conn.executescript(SCHEMA)
        elif version != 2:
            raise ValueError('Unsupported review batch inbox version')
        yield conn
    finally:
        conn.close()


@contextmanager
def _worker_lock(run_dir, *, wait=False, source=False):
    with (_folder(run_dir, source=source) / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True


def require_drained(config):
    """Keep report preparation behind pending opinion decisions."""
    if not enabled(config['run_dir']):
        return
    with _inbox(config['run_dir']) as inbox:
        _session(inbox, config)
        pending = inbox.execute(
            "SELECT 1 FROM cards WHERE state IN ('queued','ready','pending','rejected') LIMIT 1",
        ).fetchone()
    if pending:
        raise ValueError('Finish the opinion batches with workflow review-batch before preparing the report')


def _config(run_dir):
    # Intake checks the pinned binding using the inbox alone. The worker
    # independently validates that binding against the canonical history.
    run_dir = Path(run_dir).resolve()
    config = w.read(run_dir / 'workflow' / 'contract.json')
    if config.get('run_dir') != str(run_dir) or config.get('checkout') != str(w.ROOT):
        raise ValueError('Use the pinned run directory and workflow checkout')
    return config


def _binding(config):
    return h.sha([1, config, sys.executable])


def _session(inbox, config):
    session = inbox.execute('SELECT * FROM session').fetchone()
    if session and session['binding'] != _binding(config):
        raise ValueError('Opinion inbox belongs to a different workflow contract or interpreter')
    return session


def _needs_worker(inbox, *, source=False):
    if source:
        return bool(inbox.execute("SELECT EXISTS(SELECT 1 FROM batches WHERE state='closed') OR "
                                  "EXISTS(SELECT 1 FROM cards WHERE state='pending')").fetchone()[0])
    return bool(inbox.execute(
        "SELECT EXISTS(SELECT 1 FROM cards WHERE state='pending') OR "
        "(EXISTS(SELECT 1 FROM cards WHERE state='queued') AND "
        "NOT EXISTS(SELECT 1 FROM batches WHERE state='ready'))",
    ).fetchone()[0])


def _progress(inbox):
    inbox.execute('UPDATE hook_clock SET generation=generation+1,progress_at=?', (time.time(),))
    inbox.execute('UPDATE session SET worker_error=NULL')


def _hook(inbox, key, kind, **details):
    inbox.execute('INSERT OR IGNORE INTO hook_events(event_key,kind,created_at,details) VALUES (?,?,?,?)',
                  (key, kind, h.now(), h.canonical(details)))


def _stall(inbox, *, source=False):
    session = inbox.execute('SELECT basis FROM session').fetchone()
    if not source and session and json.loads(session[0]).get('during_acquisition'):
        bound = inbox.execute("SELECT 1 FROM sqlite_master WHERE name='acquisition_basis'").fetchone()
        if not bound or not inbox.execute('SELECT 1 FROM acquisition_basis').fetchone():
            return False
    def overdue():
        clock = inbox.execute('SELECT generation,progress_at FROM hook_clock').fetchone()
        if time.time() - clock['progress_at'] >= STALL_SECONDS and _needs_worker(inbox, source=source):
            return f"stall:{clock['generation']}"
        return None

    key = overdue()
    if not key:
        return False
    if not inbox.execute('SELECT 1 FROM hook_events WHERE event_key=?', (key,)).fetchone():
        with inbox:
            inbox.execute('BEGIN IMMEDIATE')
            key = overdue()
            if key:
                _hook(inbox, key, 'worker_stalled', seconds_without_progress=STALL_SECONDS)
    return bool(key)


def _worker_failure(inbox, error):
    with inbox:
        inbox.execute('BEGIN IMMEDIATE')
        generation = inbox.execute('SELECT generation FROM hook_clock').fetchone()[0]
        inbox.execute('UPDATE session SET worker_error=?', (error,))
        _hook(inbox, f'worker-error:{generation}:{h.sha(error)}', 'worker_failed', error=error)


def events(run_dir, after=0, timeout=0, *, source=False):
    """Read durable notifications without starting the worker or reading the statewide queue."""
    if not 0 <= after <= 2**63 - 1 or not 0 <= timeout <= 7200:
        raise ValueError('Use a nonnegative event cursor and a wait of up to 7200 seconds')
    if not enabled(run_dir, source=source):
        return dict(events=[], next_cursor=after, active=False)
    config = _config(run_dir)
    deadline = time.monotonic() + timeout
    with _inbox(run_dir, source=source) as inbox:
        active = _session(inbox, config) is not None
        while active:
            _stall(inbox, source=source)
            page = [dict(sequence=row['sequence'], kind=row['kind'], created_at=row['created_at'],
                         **json.loads(row['details']))
                    for row in inbox.execute('SELECT * FROM hook_events WHERE sequence>? ORDER BY sequence LIMIT 100',
                                             (after,))]
            if page:
                return dict(events=page, next_cursor=page[-1]['sequence'], active=True)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(HOOK_POLL_SECONDS, remaining))
    return dict(events=[], next_cursor=after, active=active)


@contextmanager
def _watch_worker(run_dir, *, source=False):
    stop = Event()

    def watch():
        with _inbox(run_dir, source=source) as inbox:
            while not stop.wait(HOOK_POLL_SECONDS):
                _stall(inbox, source=source)

    thread = Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def _tip(conn, stream):
    row = conn.execute('SELECT seq FROM captures WHERE stream=? ORDER BY seq DESC LIMIT 1',
                       (stream,)).fetchone()
    return row[0] if row else 0


def _evidence(conn, config):
    target = config['registry']['stream']
    streams = (opinions.stream_for(target)[0], gate.gate_identity(target)[0],
               county_baseline_link.identity(target)[0])
    return [*(_tip(conn, stream) for stream in streams), w.review_protocol(conn, config)]


def _evidence_current(conn, config, expected):
    current = _evidence(conn, config)
    if current[1:] != expected[1:] or current[0] < expected[0]:
        return False
    # A saved recomputation of the statewide projection adds no new evidence.
    return conn.execute(
        "SELECT 1 FROM captures WHERE stream=? AND seq>? AND run_id NOT LIKE '%:update-result' LIMIT 1",
        (opinions.stream_for(config['registry']['stream'])[0], expected[0]),
    ).fetchone() is None


def _queue_opinions(inbox, candidates):
    # A single official PDF can address several dockets. Keep those cards
    # adjacent, with separate status evidence, handles and decisions.
    groups = {}
    for task in candidates:
        inputs = task['inputs']
        opinion = inputs['opinion']
        key = (opinion['court'], opinion['pdf_url'], inputs['source_observation']['sha256'])
        groups.setdefault(key, []).append((h.canonical(task),))
    inbox.executemany('INSERT INTO cards(task) VALUES (?)',
                      (card for group in groups.values() for card in group))


def _start(inbox, config, size):
    from flwu import source_review_batch
    from flwu.review_transport import _reply_lock

    if size not in (3, 4, 5):
        raise ValueError('Choose a batch size of 3, 4 or 5')
    with _reply_lock(config), w.locked(config), h.database(config['database']) as conn:
        if source_review_batch.active(config['run_dir']):
            raise ValueError('Finish the active source batch before starting opinion batches')
        county_baseline_link.ensure(conn, config)
        basis = {'evidence': _evidence(conn, config),
                 'research': _tip(conn, config['registry']['stream'])}
        queue = w.latest_queue(conn, config, refresh=True)
        if queue is None:
            return
        state = w.inspect_locked(conn, config, queue=queue)
        if state['phase'] != 'opinion_review':
            return
        finished = w.accepted(conn, config).keys() | short.unresolved(conn, config).keys()
        candidates = [task for task in w.tasks(conn, config, queue)
                      if task['kind'] == 'opinion_review'
                      and task['packet_sha256'] not in finished
                      and not task['inputs']['related_opinion_ids']]
        if not candidates:
            return
        if not _basis_current(conn, config, basis):
            raise ValueError('Acquired evidence changed during batch preparation. Resume the review.')
        with inbox:
            inbox.execute('BEGIN IMMEDIATE')
            inbox.execute('INSERT INTO session VALUES (1,?,?,?,?,NULL)',
                          (_binding(config), h.canonical(basis), size, queue['acquisition_complete']))
            _queue_opinions(inbox, candidates)
            _progress(inbox)


def stage_acquired_opinions(conn, config, registry):
    """Offer complete, independent opinion cards while other originals arrive."""
    from flwu.acquisition import progress
    run = config['run_dir']
    with _inbox(run) as inbox, _worker_lock(run) as acquired:
        if not acquired or _session(inbox, config):
            return
        tasks = []
        for item in opinions.review_queue(conn, registry)['tasks']:
            obs = item.get('source_observation') or {}
            if (obs.get('run_id') == config['run_id'] and not item['document_error']
                    and 'official_status_source_unavailable' not in item['reasons']
                    and not item['related_opinion_ids']):
                tasks.append(w.opinion_packet(config, item))
        if not tasks:
            return
        basis = dict(during_acquisition=True, protocol=w.review_protocol(conn, config))
        with inbox:
            inbox.execute('BEGIN IMMEDIATE')
            inbox.execute('INSERT INTO session VALUES (1,?,?,?,?,NULL)',
                          (_binding(config), h.canonical(basis), DEFAULT_SIZE, 0))
            _queue_opinions(inbox, tasks)
            _progress(inbox)
        session = _session(inbox, config)
        while not inbox.execute('SELECT 1 FROM batches LIMIT 1').fetchone():
            if not inbox.execute("SELECT 1 FROM cards WHERE state='queued' LIMIT 1").fetchone():
                return
            _prefetch(inbox, conn, config, session)
        progress('opinion_cards_ready', command=w.command(config, 'workflow', 'review-batch', '--run-dir', run))


def _bind_acquired_opinions(inbox, conn, config):
    """Match early evidence to current canonical packets before accepting any answer."""
    inbox.execute('CREATE TABLE IF NOT EXISTS acquisition_binding (position INTEGER PRIMARY KEY, task TEXT)')
    inbox.execute('CREATE TABLE IF NOT EXISTS acquisition_basis (basis TEXT NOT NULL)')
    saved = inbox.execute('SELECT basis FROM acquisition_basis').fetchone()
    if saved:
        return json.loads(saved[0])
    if not opinions.checkpoint(conn, config['registry']['stream'], config['run_id'], 'update-result'):
        return None
    with w.locked(config, wait=True):
        county_baseline_link.ensure(conn, config)
        basis = dict(evidence=_evidence(conn, config), research=_tip(conn, config['registry']['stream']))
        queue = w.latest_queue(conn, config, refresh=True)
        positions = {}
        for row in inbox.execute('SELECT position,task FROM cards'):
            early = json.loads(row['task'])
            positions[early['identity']] = (row['position'], early['inputs'])
        matches = []
        early_protocol = json.loads(_session(inbox, config)['basis']).get('protocol')
        if early_protocol == basis['evidence'][-1] and w.available_reviews(queue):
            for task in w.tasks(conn, config, queue):
                if task['kind'] != 'opinion_review' or task['identity'] not in positions:
                    continue
                pos, inputs = positions[task['identity']]
                # The completed queue also supplies exported file paths. Every
                # field used for the early decision must still match exactly.
                if all(task['inputs'].get(k) == value for k, value in inputs.items()):
                    matches.append((pos, h.canonical(task)))
        if not _basis_current(conn, config, basis):
            raise ValueError('Acquisition changed while binding opinion cards. Resume review.')
        with inbox:
            inbox.execute('BEGIN IMMEDIATE')
            inbox.executemany('INSERT INTO acquisition_binding VALUES (?,?)', matches)
            inbox.execute('INSERT INTO acquisition_basis VALUES (?)', (h.canonical(basis),))
            inbox.execute('UPDATE session SET acquisition_complete=?', (queue['acquisition_complete'],))
    return basis


def _basis_current(conn, config, basis):
    if not _evidence_current(conn, config, basis['evidence']):
        return False
    # Accepted opinions do not invalidate other independent opinions. Source
    # decisions and other new research do require a fresh workflow selection.
    return conn.execute(
        "SELECT 1 FROM captures WHERE stream=? AND seq>? "
        "AND json_type(payload,'$.opinion_review') IS NULL LIMIT 1",
        (config['registry']['stream'], basis['research']),
    ).fetchone() is None


def _prefetch(inbox, conn, config, session):
    if inbox.execute("SELECT 1 FROM batches WHERE state='ready'").fetchone():
        return
    rows = inbox.execute("SELECT position,task FROM cards WHERE state='queued' ORDER BY position LIMIT ?",
                         (session['size'],)).fetchall()
    if not rows:
        return
    basis = json.loads(session['basis'])
    if not basis.get('during_acquisition') and not _basis_current(conn, config, basis):
        _expire_unissued(inbox)
        return
    cards, skipped, length = [], [], 0
    for row in rows:
        task = json.loads(row['task'])
        bundle = compact.prepare(conn, task, config)
        if bundle['exception']:
            # The sequential coordinator retains the extended-evidence route.
            skipped.append(row['position'])
            continue
        card_bytes = len(h.canonical(bundle['card']).encode())
        if cards and length + card_bytes > MAX_BATCH_BYTES:
            break
        handle = h.sha([session['binding'], basis, task, bundle])[:32]
        cards.append((row['position'], handle, h.canonical(bundle)))
        length += card_bytes
    with inbox:
        inbox.execute('BEGIN IMMEDIATE')
        inbox.executemany("UPDATE cards SET state='sequential' WHERE position=?", ((p,) for p in skipped))
        if cards:
            handle = h.sha([session['binding'], [card[1] for card in cards]])[:32]
            number = inbox.execute("INSERT INTO batches(handle,state) VALUES (?,'ready')", (handle,)).lastrowid
            inbox.executemany("UPDATE cards SET state='ready',batch=?,handle=?,bundle=? WHERE position=?",
                              ((number, handle, bundle, position) for position, handle, bundle in cards))
        _progress(inbox)


def _expire_unissued(inbox):
    with inbox:
        inbox.execute('BEGIN IMMEDIATE')
        changed = inbox.execute("UPDATE cards SET state='sequential' WHERE state='queued' OR "
                                "(state='ready' AND batch IN (SELECT number FROM batches WHERE state='ready'))").rowcount
        inbox.execute("UPDATE batches SET state='expired' WHERE state='ready'")
        if changed:
            _progress(inbox)


def _state(inbox, config):
    session = _session(inbox, config)
    if not session:
        return None
    run = config['run_dir']
    resume = w.command(config, 'workflow', 'review-batch', '--run-dir', run)
    with inbox:
        inbox.execute('BEGIN IMMEDIATE')
        batch = inbox.execute("SELECT * FROM batches WHERE state IN ('open','ready') "
                              "ORDER BY number LIMIT 1").fetchone()
        if batch and batch['state'] == 'ready':
            was_busy = _needs_worker(inbox)
            inbox.execute("UPDATE batches SET state='open' WHERE number=?", (batch['number'],))
            if not was_busy and _needs_worker(inbox):
                _progress(inbox)
        counts = dict(inbox.execute('SELECT state,count(*) FROM cards GROUP BY state'))
        issues = [dict(identity=json.loads(row['task'])['identity'], task_handle=row['handle'],
                       status=row['state'], error=row['error'], **(
                           {'command': w.command(config, 'workflow', 'review-batch', '--run-dir',
                                                 run, '--task', row['handle'])}
                           if row['state'] == 'rejected' else {}))
                  for row in inbox.execute(
                      "SELECT task,handle,state,error FROM cards "
                      "WHERE state IN ('rejected','deferred','stale') ORDER BY position")]
        cards = [] if batch is None else [
            dict(task_handle=row['handle'], **json.loads(row['bundle'])['card'])
            for row in inbox.execute("SELECT handle,bundle FROM cards WHERE batch=? AND state='ready' ORDER BY position",
                                     (batch['number'],))]
    state = dict(complete=False, acquisition_complete=bool(session['acquisition_complete']),
                 resume_command=resume, pending_acceptance=counts.get('pending', 0),
                 accepted=counts.get('accepted', 0), issues=issues)
    during_acquisition = json.loads(session['basis']).get('during_acquisition')
    waiting = during_acquisition and not (
        inbox.execute("SELECT 1 FROM sqlite_master WHERE name='acquisition_basis'").fetchone()
        and inbox.execute('SELECT 1 FROM acquisition_basis').fetchone())
    if waiting:
        state['acceptance_after_acquisition'] = True
    if session['worker_error']:
        state['background_error'] = session['worker_error']
    if not waiting and _stall(inbox):
        state['worker_stalled'] = True
    if batch:
        return dict(state, phase='opinion_review', review_mode='inline_batch',
                    task_handle=batch['handle'], cards=cards, command=_submit_command(config, batch['handle']),
                    submission_format='Send a JSON object mapping each decided card handle to its completed answer on stdin.')
    if state['pending_acceptance'] or counts.get('queued'):
        return dict(state, phase='review_batch_pending', command=resume)
    if counts.get('rejected'):
        return dict(state, phase='review_batch_issues')
    return dict(state, phase='review_batch_drained', command=resume)


def _submit_command(config, handle):
    return w.command(config, 'workflow', 'submit-batch', '--run-dir', config['run_dir'], '--task', handle)


def correction(run_dir, handle):
    """Recover the exact issued evidence and submission command for a rejected card."""
    if not enabled(run_dir):
        raise ValueError('There is no opinion batch inbox for this run')
    config = _config(run_dir)
    with _inbox(run_dir) as inbox:
        _session(inbox, config)
        row = inbox.execute(
            "SELECT c.bundle,c.error,b.handle FROM cards c JOIN batches b ON c.batch=b.number "
            "WHERE c.handle=? AND c.state='rejected'", (handle,)).fetchone()
        if row is None:
            raise ValueError('Use a rejected card handle from this run')
    return dict(phase='opinion_review', complete=False, review_mode='inline_batch_correction',
                task_handle=row['handle'], error=row['error'],
                cards=[dict(task_handle=handle, **json.loads(row['bundle'])['card'])],
                command=_submit_command(config, row['handle']),
                submission_format='Send a JSON object mapping this card task_handle to its corrected answer on stdin.')


def _save_submission(inbox, handle, original, *, source=False):
    limit = MAX_SOURCE_SUBMISSION_BYTES if source else MAX_SUBMISSION_BYTES
    if not original or len(original) > limit:
        raise ValueError('Provide a JSON answer object within the submission size limit')
    value = json.loads(original)
    if not isinstance(value, dict) or not value:
        raise ValueError('Provide a JSON object mapping card handles to answers')
    digest = h.sha(original)
    with inbox:
        inbox.execute('BEGIN IMMEDIATE')
        batch = inbox.execute('SELECT number,state FROM batches WHERE handle=?', (handle,)).fetchone()
        states = ('open', 'closed', 'settled') if source else ('open', 'closed')
        if not batch or batch['state'] not in states:
            raise ValueError('Use an issued review batch handle from this run')
        known = {row['handle']: row for row in inbox.execute(
            'SELECT position,handle,state FROM cards WHERE batch=?', (batch['number'],))}
        replayed = inbox.execute('SELECT batch FROM submissions WHERE digest=?', (digest,)).fetchone()
        if replayed and replayed['batch'] != batch['number']:
            raise ValueError('Submission belongs to another batch')
        if not replayed:
            if any(key not in known for key in value):
                raise ValueError('Use only card handles from this batch')
            if any(known[key]['state'] not in ('ready', 'rejected') for key in value):
                raise ValueError('Use only unanswered or rejected cards from the issued batch')
            was_busy = _needs_worker(inbox, source=source)
            inbox.execute('INSERT INTO submissions VALUES (?,?,?)', (digest, batch['number'], original))
            for key, answer in value.items():
                position = known[key]['position']
                added = inbox.execute('INSERT OR IGNORE INTO answers(card,submission,answer) VALUES (?,?,?)',
                                      (position, digest, h.canonical(answer))).rowcount
                if added:
                    inbox.execute("UPDATE cards SET state='pending',error=NULL WHERE position=?", (position,))
            inbox.execute("UPDATE batches SET state='closed' WHERE number=? AND NOT EXISTS "
                          "(SELECT 1 FROM cards WHERE batch=? AND state='ready')",
                          (batch['number'], batch['number']))
            if not was_busy and _needs_worker(inbox, source=source):
                _progress(inbox)
    return dict(saved=True, replayed=bool(replayed), batch_handle=handle, cards=len(value))


def submit(run_dir, handle, original):
    """Commit answers in the inbox and return the next available cards."""
    if not enabled(run_dir):
        raise ValueError('Start opinion batching with workflow review-batch')
    config = _config(run_dir)
    with _inbox(run_dir) as inbox:
        _session(inbox, config)
        submission = _save_submission(inbox, handle, original)
        state = _state(inbox, config)
        needs_worker = _needs_worker(inbox)
    if needs_worker:
        if error := _kick(config):
            state['background_error'] = error
    return dict(state, submission=submission)


def _kick(config, *, source=False):
    action = 'process-source-batches' if source else 'process-batches'
    args = [sys.executable, '-m', 'flwu', 'workflow', action, '--run-dir', config['run_dir']]
    log = _folder(config['run_dir'], source=source) / 'worker.log'
    try:
        with log.open('ab') as diagnostics:
            subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=diagnostics, start_new_session=True,
                             env=dict(os.environ, PYTHONPATH=str(w.ROOT / 'src'), PYTHONDONTWRITEBYTECODE='1'))
    except OSError as exc:
        error = str(exc)
        with _inbox(config['run_dir'], source=source) as inbox:
            _worker_failure(inbox, error)
        return error


def next_batch(run_dir, size=DEFAULT_SIZE, *, resume=False, expansion=False, start=True):
    config = _config(run_dir)
    with _inbox(run_dir) as inbox:
        if start and _session(inbox, config) is None:
            with _worker_lock(run_dir) as acquired:
                if not acquired:
                    return dict(phase='review_batch_pending', complete=False, command=w.command(
                        config, 'workflow', 'review-batch', '--run-dir', config['run_dir'], '--batch-size', size))
                if _session(inbox, config) is None:
                    _start(inbox, w.load(run_dir), size)
                session = _session(inbox, config)
                if session:
                    with h.database(config['database']) as conn:
                        _prefetch(inbox, conn, config, session)
        state = _state(inbox, config)
        needs_worker = _needs_worker(inbox)
    if state and state['phase'] != 'review_batch_drained':
        if needs_worker:
            if error := _kick(config):
                state['background_error'] = error
        return state
    from flwu.review_transport import next_task
    result = next_task(run_dir, resume=resume, expansion=expansion, allow_batch=False)
    if state and state['issues']:
        result['batch_issues'] = state['issues']
    return result


class StaleEvidence(ValueError):
    pass


def _accept(conn, config, task, bundle, answer, basis, attempts):
    def check_evidence():
        if not _basis_current(conn, config, basis):
            raise StaleEvidence('Acquired evidence changed. Use the next current workflow card.')

    digest = task['packet_sha256']
    decision = w.accepted(conn, config, packet_sha256=digest).get(digest)
    if not decision:
        check_evidence()
    try:
        receipt = compact.compile_answer(task, bundle, answer)
        if decision:
            if decision['task'] != task or decision['receipt'] != receipt:
                raise StaleEvidence('This opinion already has an accepted decision')
            w.write(w.projection_folder(config, 'accepted') / (digest + '.json'), decision, immutable=True)
            return 'accepted', None
        if receipt is not None:
            w.write(task['packet_path'], task, immutable=True)
            w.record(conn, config, dict(kind='submission', task=task, receipt=receipt))
            result = opinions.accept_prepared_review(conn, config['registry'], receipt, task['inputs'],
                                                     basis['research'], check_evidence)
    except (StaleEvidence, opinions.PreparedOpinionChanged):
        raise
    except (ValueError, KeyError, TypeError) as exc:
        if attempts == 1:
            return 'rejected', str(exc)
        reason, category = f'Two distinct short answers were rejected. {exc}', 'answer_validation'
    else:
        if receipt is not None:
            w.save_decision(conn, config, task, receipt, result)
            return 'accepted', None
        reason, category = answer['summary'], 'model_uncertainty'
    check_evidence()
    compact.project(conn, config, task, prepared=bundle)
    short.checkpoint(conn, config, task, reason, category)
    return 'deferred', reason


def process(run_dir):
    """Run deterministic preparation and acceptance, serialized per run."""
    config = _config(run_dir)
    with _inbox(run_dir) as inbox, _worker_lock(run_dir, wait=True):
        session = _session(inbox, config)
        if not session:
            return
        try:
            with _watch_worker(run_dir), h.database(w.load(run_dir)['database']) as conn:
                _process(inbox, conn, config, session)
        except Exception as exc:
            _worker_failure(inbox, str(exc))
            raise
        inbox.execute('UPDATE session SET worker_error=NULL')


def _process(inbox, conn, config, session):
    basis = json.loads(session['basis'])
    acceptance_basis = basis
    if basis.get('during_acquisition'):
        _prefetch(inbox, conn, config, session)
        acceptance_basis = _bind_acquired_opinions(inbox, conn, config)
        if acceptance_basis is None:
            return
    while True:
        _prefetch(inbox, conn, config, session)
        pending = inbox.execute(
            "SELECT c.*,a.answer,a.number AS answer_number,"
            "(SELECT count(*) FROM answers WHERE card=c.position) AS attempts "
            "FROM cards c JOIN answers a ON a.number=(SELECT max(number) FROM answers WHERE card=c.position) "
            "WHERE c.state='pending' ORDER BY c.position LIMIT 1").fetchone()
        if pending is None:
            # A window of extended-evidence cards can produce no ready batch.
            if inbox.execute("SELECT 1 FROM batches WHERE state='ready'").fetchone() or not inbox.execute(
                    "SELECT 1 FROM cards WHERE state='queued'").fetchone():
                return
            continue
        task, bundle = json.loads(pending['task']), json.loads(pending['bundle'])
        if h.sha([session['binding'], basis, task, bundle])[:32] != pending['handle']:
            raise ValueError('Prepared opinion card binding changed')
        with w.locked(config):
            try:
                if basis.get('during_acquisition'):
                    binding = inbox.execute('SELECT task FROM acquisition_binding WHERE position=?',
                                            (pending['position'],)).fetchone()
                    if binding is None:
                        raise StaleEvidence('Opinion evidence differs from the completed acquisition. Use the current card.')
                    task = json.loads(binding['task'])
                    bundle = dict(bundle, packet_sha256=task['packet_sha256'])
                status, error = _accept(conn, config, task, bundle, json.loads(pending['answer']),
                                        acceptance_basis, pending['attempts'])
            except (StaleEvidence, opinions.PreparedOpinionChanged) as exc:
                status, error = 'stale', str(exc)
        with inbox:
            inbox.execute('BEGIN IMMEDIATE')
            inbox.execute('UPDATE cards SET state=?,error=? WHERE position=?', (status, error, pending['position']))
            _progress(inbox)
            if status in ('rejected', 'deferred', 'stale'):
                _hook(inbox, f"card:{pending['answer_number']}", 'card_flagged', identity=task['identity'],
                      task_handle=pending['handle'], status=status, error=error)
        if status == 'stale' and not _basis_current(conn, config, acceptance_basis):
            _expire_unissued(inbox)
