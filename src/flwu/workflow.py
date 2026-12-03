"""Durable, model-neutral coordination of the existing update/review components.

Database events are authoritative. Files are reproducible projections, never proof
that acquisition, review, acceptance, or deployment completed.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import copy
import fcntl
import json
import os
from pathlib import Path
import shlex
import sqlite3
import tempfile

from flwu import history as h, source_gate as gate, opinion_discovery as opinions, update

VERSION = 1
ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value, *, immutable=False):
    """Atomic projection; interrupted writes cannot masquerade as completed JSON."""
    raw = (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + '\n').encode()
    return write_bytes(path, raw, immutable=immutable)


def write_bytes(path, raw, *, immutable=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if immutable and path.exists():
        if path.read_bytes() != raw:
            raise ValueError('Immutable workflow artifact differs: ' + str(path))
        return path
    fd, temporary = tempfile.mkstemp(prefix='.'+path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if immutable:
            try:
                os.link(temporary, path)
            except FileExistsError:
                if path.read_bytes() != raw:
                    raise ValueError('Concurrent workflow artifact differs: ' + str(path)) from None
        else:
            os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path


def stream(config):
    return 'workflow:' + h.sha(config)


@lru_cache(maxsize=4)
def _integration_events(conn, stream_name, data_version, total_changes):
    # Small control events are queried for every directory reuse proof. Cache
    # immutable JSON only for an unchanged, committed connection snapshot.
    return tuple(r[0] for r in conn.execute(
        "SELECT json_extract(payload,'$.workflow') FROM captures WHERE stream=? "
        "AND stream GLOB 'workflow:*' AND json_extract(payload,'$.workflow.kind')='integration_intent' ORDER BY seq",
        (stream_name,)))


def events(conn, config, *, kinds=None, task_kinds=None, packet_sha256=None):
    if kinds is not None:
        if not kinds:return []
        if (tuple(kinds)==('integration_intent',) and not conn.in_transaction
                and task_kinds is None and packet_sha256 is None):
            rows=_integration_events(conn,stream(config),
                                     conn.execute('PRAGMA data_version').fetchone()[0],conn.total_changes)
            return [json.loads(raw) for raw in rows]
        # Select the required event types before decoding large saved packets.
        # Read SQLite afresh each time so append/recovery checks stay authoritative.
        marks=','.join('?' for _ in kinds)
        where = ["stream GLOB 'workflow:*'", "stream=?", "json_extract(payload,'$.workflow.kind') IN ("+marks+")"]
        params = [stream(config), *kinds]
        if task_kinds is not None:
            if not task_kinds:return []
            where.append("json_extract(payload,'$.workflow.task.kind') IN ("+
                         ','.join('?' for _ in task_kinds)+")")
            params.extend(task_kinds)
        if packet_sha256 is not None:
            where.append("coalesce(json_extract(payload,'$.workflow.packet_sha256'),"
                         "json_extract(payload,'$.workflow.task.packet_sha256'))=?")
            params.append(packet_sha256)
        return [json.loads(r[0]) for r in conn.execute(
            "SELECT json_extract(payload,'$.workflow') FROM captures WHERE "
            +" AND ".join(where)+" ORDER BY seq", params)]
    return [json.loads(r['payload'])['workflow'] for r in conn.execute(
        'SELECT payload FROM captures WHERE stream=? ORDER BY seq', (stream(config),))]


def record(conn, config, event):
    payload = dict(status='incomplete', contract={}, checks=[], findings=[], drafts=[], workflow=event)
    artifacts={h.sha(event):h.canonical(event).encode()}
    for path,digest in event.get('projection_hashes',{}).items():
        raw=Path(path).read_bytes()
        if h.sha(raw)!=digest:raise ValueError('Projection changed before persistence')
        artifacts[digest]=raw
    return h.record(conn, stream=stream(config), mode='manual_research',
                    scope={'workflow_contract':h.sha(config)}, run_id=h.sha(event),
                    payload=payload, artifacts=artifacts)


def projection_hashes(paths):
    return {str(p):h.sha(Path(p).read_bytes()) for p in paths}


def verify_projections(event):
    for path,digest in event.get('projection_hashes',{}).items():
        if not Path(path).is_file() or h.sha(Path(path).read_bytes())!=digest:
            raise ValueError('Generated projection missing or changed; run workflow repair --run-dir RUN')


def preserve_attempt(conn,config,folder):
    """Move a generated stage aside before explicit regeneration, never delete it."""
    folder=Path(folder)
    if not folder.resolve().is_relative_to(Path(config['run_dir']).resolve()):
        raise ValueError('Regeneration is limited to this private run')
    if not folder.exists():return
    n=1
    while folder.with_name(folder.name+'.preserved-'+str(n)).exists():n+=1
    saved=folder.with_name(folder.name+'.preserved-'+str(n))
    folder.rename(saved)
    record(conn,config,dict(kind='stage_preserved',original=str(folder),preserved=str(saved)))


def repair(run_dir):
    """Restore saved generated bytes, retaining corrupt bytes separately."""
    config=load(run_dir)
    with locked(config),h.database(config['database']) as conn:
        projections={}
        for event in events(conn,config):projections.update(event.get('projection_hashes',{}))
        repaired=[];root=Path(config['run_dir']).resolve()
        for name,digest in projections.items():
            path=Path(name)
            if not path.resolve().is_relative_to(root):raise ValueError('Repair cannot write outside the run directory')
            if path.is_file() and h.sha(path.read_bytes())==digest:continue
            raw=gate.blob(conn,digest)
            if h.sha(raw)!=digest:raise ValueError('Saved projection bytes failed integrity validation')
            backup=None
            if path.exists():
                old=path.read_bytes()
                backup=root/'workflow'/'damaged'/h.sha(name)/h.sha(old)
                backup.parent.mkdir(parents=True,exist_ok=True)
                if not backup.exists():backup.write_bytes(old)
            path.parent.mkdir(parents=True,exist_ok=True)
            fd,temp=tempfile.mkstemp(prefix='.repair-',dir=path.parent)
            try:
                with os.fdopen(fd,'wb') as handle:
                    handle.write(raw);handle.flush();os.fsync(handle.fileno())
                os.replace(temp,path)
            finally:
                if os.path.exists(temp):os.unlink(temp)
            repaired.append(dict(path=name,sha256=digest,damaged_copy=str(backup) if backup else None))
        event=dict(kind='projections_repaired',files=repaired)
        if repaired:record(conn,config,event)
        return dict(repaired=repaired,publication_performed=False,
                    next_command=command(config,'workflow','next-task','--run-dir',config['run_dir']))


def initialize(run_dir, database, registry, run_id, *, start=None, end=None,
               directories=(), archive=None, mode='preview', trial=None, scope_reminder_interval=20):
    run_dir = Path(run_dir).resolve()
    if mode not in ('preview', 'publish'):
        raise ValueError('Workflow mode must be preview or publish')
    config = dict(schema_version=VERSION, run_dir=str(run_dir), database=str(Path(database).expanduser().resolve()),
                  registry=gate.load_registry(registry), run_id=run_id, start=start, end=end,
                  mode=mode, checkout=str(ROOT), archive=str(Path(archive).resolve()) if archive else None,
                  directories=sorted(str(Path(p).resolve()) for p in directories))
    if type(scope_reminder_interval) is not int or scope_reminder_interval < 1:
        raise ValueError('Scope reminder interval must be a positive number of completed reviews')
    if scope_reminder_interval != 20:
        config['scope_reminder_interval'] = scope_reminder_interval
    if trial is not None:
        config['trial'] = trial
        if mode != 'preview':raise ValueError('Offline trials are preview-only')
    if not isinstance(run_id, str) or not run_id.strip() or not end:
        raise ValueError('An explicit run ID and resolved reporting cutoff are required')
    contract_path = run_dir/'workflow'/'contract.json'
    if contract_path.exists():
        pinned = read(contract_path)
        if {k:v for k,v in pinned.items() if k not in ('baseline_capture','review_protocol_version')} != config:
            raise ValueError('Workflow inputs are pinned; use the original arguments or a new run directory')
        write(run_dir/'workflow'/'registry.json', pinned['registry'], immutable=True)
        return dict(run_dir=str(run_dir), contract_sha256=h.sha(pinned), mode=mode,
                    next_command=command(pinned, 'workflow', 'next-task', '--run-dir', str(run_dir)))
    with h.database(config['database']) as conn:
        gate.target(conn, config['registry']['stream'])
        # Recover a committed initialization whose file projection was interrupted.
        previous = [json.loads(r['payload']).get('workflow', {}) for r in conn.execute(
            "SELECT payload FROM captures WHERE stream LIKE 'workflow:%' ORDER BY seq")]
        recovered = next((e['config'] for e in previous if e.get('kind') == 'initialized'
                          and e['config'].get('run_dir') == str(run_dir)), None)
        if recovered is not None:
            if {k:v for k,v in recovered.items() if k not in ('baseline_capture','review_protocol_version')} != config:
                raise ValueError('Database already pins different workflow inputs for this directory')
            write(contract_path, recovered, immutable=True)
            write(run_dir/'workflow'/'registry.json', recovered['registry'], immutable=True)
            return dict(run_dir=str(run_dir), contract_sha256=h.sha(recovered), mode=mode,
                        next_command=command(recovered, 'workflow', 'next-task', '--run-dir', str(run_dir)))
        # Validate reporting boundaries now, before creating any workflow state.
        opinions.window(conn, config['registry']['stream'], start, end, 30)
        baseline = h.latest_finalized(conn, config['registry']['stream'])
        config['review_protocol_version'] = 2
        config['baseline_capture'] = baseline['capture_id'] if baseline else None
        record(conn, config, dict(kind='initialized', config=config))
    write(contract_path, config, immutable=True)
    write(run_dir/'workflow'/'registry.json', config['registry'], immutable=True)
    return dict(run_dir=str(run_dir), contract_sha256=h.sha(config), mode=mode,
                next_command=command(config, 'workflow', 'next-task', '--run-dir', str(run_dir)))


def load(run_dir):
    path = Path(run_dir).resolve()/'workflow'/'contract.json'
    config = read(path)
    if config.get('schema_version') != VERSION or config.get('run_dir') != str(Path(run_dir).resolve()):
        raise ValueError('Invalid or relocated workflow contract')
    if config.get('checkout') != str(ROOT):
        raise ValueError('Use the pinned workflow checkout: ' + config.get('checkout', 'unknown'))
    with h.database(config['database']) as conn:
        first = conn.execute('SELECT payload FROM captures WHERE stream=? ORDER BY seq LIMIT 1',
                             (stream(config),)).fetchone()
        if first is None or json.loads(first[0]).get('workflow') != dict(kind='initialized', config=config):
            raise ValueError('Workflow contract does not match its database record')
        moved = events(conn, config, kinds=('relocation_committed',))
        if moved:
            raise ValueError('Workflow relocated; use its new binding at ' + moved[0]['config']['run_dir'])
        if config.get('relocated_from'):
            from flwu.workflow_relocation import validate_lineage
            validate_lineage(conn, config)
    return config


def review_protocol(conn, config):
    checkpoints = events(conn, config, kinds=('review_protocol_changed',))
    return checkpoints[-1]['version'] if checkpoints else config.get('review_protocol_version', 1)


def set_review_protocol(run_dir, version, reason):
    from flwu.acquisition import acquisition
    from flwu.review_transport import _reply_lock
    if version not in (1, 2) or not isinstance(reason, str) or not reason.strip():
        raise ValueError('Specify protocol 1 or 2 and the reason for changing it')
    config = load(run_dir)
    with _reply_lock(config), locked(config), acquisition(config['database'], config['run_id'], 'workflow protocol'), h.database(config['database']) as conn:
        current = review_protocol(conn, config)
        if version != current:
            if events(conn, config, kinds=('report_prepared',)):
                raise ValueError('This run has frozen report inputs. Resume its publication with the compatible reader.')
            previous = events(conn, config, kinds=('review_protocol_changed',))
            record(conn, config, dict(kind='review_protocol_changed', version=version, previous=current,
                                      generation=len(previous)+1, reason=reason.strip()))
        return dict(protocol=version, previous=current, sequential=True, run_id=config['run_id'])


def command(config, *args):
    """Commands bind interpreter and checkout, independent of editable installs."""
    import sys
    if tuple(map(str,args))==('workflow','next-task','--run-dir',config['run_dir']):
        # Standard initialization/acquisition/continuation advertises the checked
        # inline entry point. The raw next-task API remains explicit compatibility.
        from flwu.workflow_short import checked_command
        return checked_command(config,'next')
    return shlex.join(['env', 'PYTHONDONTWRITEBYTECODE=1', 'PYTHONPATH='+str(ROOT/'src'),
                       sys.executable, '-m', 'flwu', *map(str, args)])


def acquisition_command(config):
    return command(config, 'workflow', 'acquire', '--run-dir', config['run_dir'])


def acquire(run_dir):
    config = load(run_dir)
    from flwu.acquisition import acquisition
    with locked(config), acquisition(config['database'],config['run_id'],'workflow acquire'), h.database(config['database']) as conn:
        pinned = opinions.checkpoint(conn, config['registry']['stream'], config['run_id'], 'update-contract')
        baseline=h.latest_finalized(conn,config['registry']['stream'])
        if not pinned and not config['start'] and (baseline['capture_id'] if baseline else None)!=config['baseline_capture']:
            raise ValueError('Finalized baseline changed before acquisition; initialize a new workflow')
        kwargs = {}
        if config.get('trial'):
            from flwu.workflow_trial import Transport
            kwargs['fetch'] = Transport(config)
        queue = update.run(conn, config['registry'], config['run_id'], config['run_dir'],
                           start=config['start'], end=config['end'], **kwargs)
    from flwu import review_batch
    if review_batch.enabled(run_dir):
        # Resume buffered answers only after the acquisition coordinator has
        # released its lock and committed the edition-wide queue.
        with review_batch._inbox(run_dir) as inbox:
            if review_batch._needs_worker(inbox):
                review_batch._kick(config)
    return dict(phase='acquired', acquisition_complete=queue['acquisition_complete'],
                publication_performed=False, queue=str(Path(config['run_dir'])/'update-queue.json'),
                next_command=command(config,'workflow','next-task','--run-dir',config['run_dir']))


@contextmanager
def locked(config, *, wait=False):
    from flwu.review_profile import metrics
    from time import monotonic_ns
    counters = metrics.get()
    started = monotonic_ns() if counters is not None else 0
    path = Path(config['run_dir'])/'workflow'/'coordinator.lock'
    with path.open('a+') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise ValueError('Workflow coordinator is active; wait for that command, do not restart it') from None
        if counters is not None:
            acquired = monotonic_ns()
            counters['coordinator_lock_wait_ns'] += acquired - started
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            if counters is not None:
                counters['coordinator_lock_hold_ns'] += monotonic_ns() - acquired


def source_decision_history(conn, config, *, run_dir=None):
    """Latest source decisions across this run's preserved path bindings.

    Source packets remain immutable, including their original recorded paths.
    The physical root can differ while relocation is pending.
    """
    root = Path(run_dir or config['run_dir'])
    bindings = []
    current = config
    while True:
        bindings.append(current)
        lineage = current.get('relocated_from')
        if not lineage:
            break
        from flwu.workflow_relocation import validate_lineage
        validate_lineage(conn, current, run_dir=root)
        current = read(root/'workflow'/'relocations'/lineage['contract_sha256']/'contract.json')
    decisions = {}
    for binding in reversed(bindings):
        for decision in events(conn, binding, kinds=('decision',), task_kinds=('source_review',)):
            receipt = decision['receipt']
            decisions[(receipt['source_id'], receipt['observation_capture_id'])] = decision
    return decisions, len(bindings)


def verify_source_decisions(conn, config, *, run_dir=None):
    """A path move must not silently clear an interrupted domain correction."""
    decisions, bindings = source_decision_history(conn, config, run_dir=run_dir)
    domain_reviews = {}
    for review in gate.reviews(conn, config['registry']['stream']):
        domain_reviews[(review['source_id'], review['observation_capture_id'])] = review
    for key, decision in decisions.items():
        domain = domain_reviews.get(key)
        if not domain or domain['receipt_sha256'] != h.sha(decision['receipt']):
            raise ValueError('Source review and coordinator decision disagree for ' +
                             decision['packet_sha256'] + '; resume the exact workflow revise '
                             'correction before preparing or publishing downstream artifacts')
    return dict(bindings_checked=bindings, source_decisions_checked=len(decisions))


def review_decision(conn, config, supplied):
    """Resolve a source decision from the same run before or after its move."""
    packet_sha256 = supplied.get('packet_sha256')
    result = accepted(conn, config, packet_sha256=packet_sha256).get(packet_sha256)
    if result is None and supplied.get('kind') == 'source_review':
        history, _ = source_decision_history(conn, config)
        result = next((e for e in history.values()
                       if e['packet_sha256'] == supplied.get('packet_sha256')), None)
    return result


def latest_queue(conn, config, *, refresh=False):
    registry = config['registry']
    event = opinions.checkpoint(conn, registry['stream'], config['run_id'], 'update-result')
    if event is None:
        return None
    if refresh:
        # A domain correction commits before its coordinator decision. Never let
        # another stage publish from that half-completed pair after interruption.
        verify_source_decisions(conn, config)
        return update.refresh(conn, registry, config['run_id'], config['run_dir'])
    raw = gate.blob(conn, event['queue_sha256'])
    if h.sha(raw) != event['queue_sha256']:
        raise ValueError('Saved standard queue checksum mismatch')
    queue = json.loads(raw)
    if queue['run_id'] != config['run_id'] or queue['bounds'] != event['bounds']:
        raise ValueError('Saved standard queue identity mismatch')
    return queue


def accepted(conn, config, *, task_kinds=None, packet_sha256=None):
    return {e['packet_sha256']:e for e in events(conn, config, kinds=('decision',),
                                               task_kinds=task_kinds, packet_sha256=packet_sha256)}


def source_correction(conn, config, queue, *, emit=False):
    """Recover deficient current-run reviews without mutating accepted history.

    Independent machine reuse from valid older evidence is sufficient. Otherwise
    return the existing explicit correction command, not a new accepted packet.
    """
    from flwu.raw_comparison import review_quality_issue
    from flwu.review_withdrawal import withdrawals
    withdrawn = withdrawals(conn,config['registry']['stream'])
    pending={(t['source_id'],t['observation']['capture_id']) for t in queue['source_reviews']['tasks']
             if t.get('observation') and t['reason'] not in ('retrieval_failed','not_fetched')}
    history,_=source_decision_history(conn,config)
    for key,old in history.items():
        if key not in pending:
            continue
        issue=(withdrawn.get(h.sha(old['receipt']),{}).get('reason')
               or review_quality_issue(old['receipt'].get('raw_change_review')))
        if not issue:continue
        task=old['task'];folder=projection_folder(config,'tasks')/task['packet_sha256']
        if not emit:
            return dict(phase='source_review_correction',complete=False,identity=task['identity'],
                        acquisition_complete=queue['acquisition_complete'],explanation=issue,
                        next_command=command(config,'workflow','next-task','--run-dir',config['run_dir']))
        packet_path=folder/'accepted-packet.json';receipt_path=folder/'correction-receipt.json'
        result=dict(phase='source_review_correction',complete=False,identity=task['identity'],
                    acquisition_complete=queue['acquisition_complete'],explanation=issue,
                    predecessor=h.sha(old),correction_reason='Replace unsupported review with evidence-bound correction',
                    packet=str(packet_path),save_receipt=str(receipt_path),
                    command=command(config,'workflow','revise','--run-dir',config['run_dir'],
                        '--packet',str(packet_path),'--receipt',str(receipt_path),
                        '--predecessor',h.sha(old),'--reason','Replace unsupported review with evidence-bound correction'))
        if emit:
            # The accepted packet may bind a retired checkout. Preserve its exact
            # body locally for revise, but use current queued paths for reading.
            write(packet_path,task,immutable=True)
            current=next(t for t in tasks(conn,config,queue,include_deferred=True)
                         if t['kind']=='source_review' and t['identity']==task['identity'])
            result.update(materialize(config,current,conn))
            result['packet']=str(packet_path)
            template=read(result['receipt_template'])
            result['receipt_template']=str(folder/('correction-template-v7-'+h.sha(template)+'.json'))
            write(Path(result['receipt_template']),template,immutable=True)
            write(folder/'correction-guide.json',dict(issue=issue,prior_receipt=old['receipt'],
                instructions='Read original comparison/decoded fields. Explain each observed difference; do not duplicate boilerplate, append indices to generic prose, or infer no change from identical text. '
                             'Use workflow revise with the returned predecessor and reason; preserve the accepted packet/receipt and do not reacquire. '
                             'If significance cannot be established, leave this correction unfinished and report the specific missing evidence.'))
            result['correction_guide']=str(folder/'correction-guide.json')
            # materialize returns the normal submission command; restore correction.
            result['save_receipt']=str(receipt_path)
            result['command']=command(config,'workflow','revise','--run-dir',config['run_dir'],
                '--packet',str(packet_path),'--receipt',str(receipt_path),
                '--predecessor',h.sha(old),'--reason',result['correction_reason'])+' --advance'
        return result
    return None


def projection_folder(config, category):
    """Keep path-bound task/acceptance files separate after a checkout move."""
    folder = Path(config['run_dir'])/'workflow'/category
    if config.get('relocated_from'):
        folder = folder/'bindings'/h.sha(config)
    return folder


def packet(config, kind, identity, inputs, template, instructions, *, checks=()):
    from flwu.workflow_contracts import contract
    body = dict(schema_version=VERSION, kind=kind, identity=identity, inputs=inputs,
                receipt_template=template, instructions=instructions, completion_checks=list(checks),
                output_contract=contract(kind,template))
    digest = h.sha(body)
    folder = projection_folder(config, 'tasks')/digest
    body.update(packet_sha256=digest, packet_path=str(folder/'packet.json'),
                receipt_path=str(folder/'receipt.json'))
    body['submit_command'] = command(config, 'workflow', 'submit', '--run-dir', config['run_dir'],
                                     '--packet', body['packet_path'], '--receipt', body['receipt_path'])
    return body


def materialize(config, task, conn=None):
    """Legacy maintenance/downstream view; routine reviews use compact cards."""
    if conn is not None:
        # Only the packet about to be read needs its projections repaired.
        # Acceptance still checks quotations against SQLite originals.
        if task['kind'] == 'source_review':
            gate.export_task(conn, task['inputs'], Path(config['run_dir'])/'source-reviews',
                             config['registry']['review_protocol'])
        elif task['kind'] == 'opinion_review':
            update.export_opinion_task(conn, task['inputs'], Path(config['run_dir']))
    write(task['packet_path'], task, immutable=True)
    template = Path(task['packet_path']).with_name('receipt-template.json')
    write(template, task['receipt_template'], immutable=True)
    guide=copy.deepcopy(task)
    findings=guide['inputs'].pop('prior_findings',None)
    guide['inputs'].pop('review_template',None)  # Use only the coordinator template.
    if findings is not None:
        index=[]
        for finding in findings:
            digest=h.sha(finding)
            path=Path(task['packet_path']).parent/'prior-findings'/(digest+'.json')
            write(path,finding,immutable=True)
            index.append(dict(key=finding['key'],kind=finding['kind'],
                              expected_version=finding['expected_version'],path=str(path),sha256=h.sha(path.read_bytes())))
        guide['inputs']['prior_findings_index']=index
        guide['prior_findings_instruction']='Read the indexed full finding before updating it; preserve all nested facts and expected_version. The original packet retains every finding.'
    guide_path=Path(task['packet_path']).with_name('review-guide.json')
    write(guide_path,guide,immutable=True)
    # Keep the original guide immutable for existing runs. The entry guide links
    # large, repeated payloads instead of printing them before the finding index.
    overview=copy.deepcopy(guide)
    overview['receipt_template']=str(template)
    overview['receipt_template_sha256']=h.sha(template.read_bytes())
    changed=overview['inputs'].pop('changed_text_lines',None)
    if changed is not None:
        changed_path=Path(task['packet_path']).with_name('changed-text-lines.json')
        write(changed_path,changed,immutable=True)
        overview['inputs']['changed_text_lines_path']=str(changed_path)
        overview['inputs']['changed_text_lines_sha256']=h.sha(changed_path.read_bytes())
        overview['inputs']['changed_text_line_counts']={side:len(lines) for side,lines in changed.items()}
    overview['reading_order']=[
        'Read this guide and its output contract. receipt_template is a file path: copy that exact file to receipt_path before editing; quotations remain unreviewed.',
        'Inspect every changed line in inputs.changed_text_lines_path when supplied, with its acquired context. Read original and decoded comparisons when supplied. Linked evidence is required reading, not optional omitted content.',
        'Use prior_findings_index to select the finding needed for this task; read one indexed file at a time. Do not glob or dump all finding files. Read its complete nested facts before changing it.',
        'If tool output is truncated, read the missing section or individual JSON field before deciding. Do not infer missing index entries or evidence from a truncated display.',
    ]
    overview_path=Path(task['packet_path']).with_name('review-overview-v1.json')
    write(overview_path,overview,immutable=True)
    # Add mechanical counts without rewriting entry guides already saved by runs.
    overview=copy.deepcopy(overview)
    overview['guide_version']=2
    for indexed,finding in zip(overview['inputs'].get('prior_findings_index',[]),findings or []):
        entities=finding.get('facts',{}).get('entities')
        if not isinstance(entities,list):
            continue
        counts={};untyped=0
        for entity in entities:
            role=entity.get('type') if isinstance(entity,dict) else None
            if isinstance(role,str) and role.strip():
                counts[role]=counts.get(role,0)+1
            else:
                untyped+=1
        indexed['entity_entry_counts']={
            'total':len(entities),'by_recorded_type':dict(sorted(counts.items())),
            'untyped':untyped,
            'scope':'Saved entries, including duplicates; not unique people or verified roster completeness.',
        }
    overview_path=Path(task['packet_path']).with_name('review-overview-v2.json')
    write(overview_path,overview,immutable=True)
    # Scope belongs in a new entry guide, not immutable packet identities or
    # receipt schemas. Existing runs retain their evidence and accepted decisions.
    from flwu.workflow_scope import guidance
    overview=copy.deepcopy(overview)
    overview['guide_version']=3
    overview['research_scope']=guidance(task['kind'])
    overview['reading_order'].insert(0,
        'Read research_scope before interpreting this task or following another link. '
        'It limits research depth; preserve the exact receipt contract and evidence gates.')
    overview_path=Path(task['packet_path']).with_name('review-overview-v3.json')
    write(overview_path,overview,immutable=True)
    overview=copy.deepcopy(overview)
    overview['guide_version']=4
    overview['review_method']=[
        'The hash gate has already removed proven reuse. Do not reopen reused sources or generate no-change receipts from diff counts, identical text, plugin names or hostnames.',
        'Read the linked decoded comparison field_changes and acquired context. Each original change ID needs a specific account of the observed before/after difference when raw_change_review is required.',
        'Repeated boilerplate reasons are rejected. Adding change IDs or counters to generic text does not supply substantive reasoning. Do not write a run-specific automatic classifier/receipt generator.',
        'Changed script logic, links, asset versions and structure are evidence distinct from rotating tokens. State bounded relevance without claiming unverified routing, script execution or document currency.',
        'Record the actual reviewing model if exposed by this session; the Codex client name is not a model identity. Do not switch or restart models.',
        'Use the coordinator-returned paths and exact JSON keys; receipt_template here is a path. Do not guess text filenames or dump full prior findings. Keep a short checkpoint and linked evidence across compaction.',
    ]
    overview_path=Path(task['packet_path']).with_name('review-overview-v4.json')
    write(overview_path,overview,immutable=True)
    overview=copy.deepcopy(overview)
    overview['guide_version']=5
    overview['public_writing']=[
        'Public updates explain a supported material change to law, procedure or personnel and its practical effect. Token rotations, comparison bookkeeping, compilation conflicts and discovery of existing documents are internal research findings, not news by themselves.',
        'Exclude inconsequential changes. For an included statute/rule candidate, add change_analysis with exactly material:true, previous_requirement, current_requirement, practical_effect, basis_quote. The basis_quote must appear in an acquired publication citation; the requirements must differ.',
        'Write the public title/summary about the actual requirement and what changed, with supported applicability/dates and concise practical analysis. A retrieval date alone does not establish a legal change during the reporting period.',
        'Never insert research-incomplete notices, coverage caveats, source-reconciliation commentary or claims that saved findings differ under public headings. Keep gaps/conflicts/provenance in internal records. If the evidence cannot support the claimed update, exclude it instead of publishing a research-status narrative.',
        'Keep original findings/evidence and historical reports intact. Follow the returned existing receipt envelope; change_analysis is inside candidate for applicable publication mappings, never an extra source-review field.',
    ]
    overview_path=Path(task['packet_path']).with_name('review-overview-v5.json')
    write(overview_path,overview,immutable=True)
    from flwu.workflow_scope import source_role
    overview=copy.deepcopy(overview)
    overview['guide_version']=6
    overview['source_role']=source_role(task.get('inputs',{}).get('url',''))
    overview['review_controls']=[
        'Use this current guide and its returned receipt template; immutable older packets/guides are identity records, not the current drafting contract.',
        'Do not create classifiers, automatic no-change receipt generators or batch-submission loops. Code may serialize your evidence-bound answers; it must not choose your verdict.',
        'Do not classify opaque descriptors, hidden links or changed script logic as benign from a hostname, prefix, identical visible text or varied sentence patterns. Leave unresolved evidence explicit for correction.',
        'After two rejected draft submissions for this packet, stop the repair loop and preserve the draft/errors for a repair checkpoint.',
        'Read one aligned group and one affected prior finding at a time. Keep a compact checkpoint; do not dump full packets, original HTML or the full history into context.',
    ]
    alignment = None
    if conn is not None and task['kind']=='source_review':
        observed=task['inputs']['observation'];basis=task['inputs'].get('raw_comparison_basis')
        if basis is not None and observed.get('success') and basis.get('previous_sha256') and basis['previous_sha256']!=observed['sha256'] and 'html' in (observed.get('content_type') or ''):
            from flwu import aligned_review, derived_cache
            comparison=gate.cached_comparison(conn,basis['previous_sha256'],observed['sha256'],observed['content_type'])
            alignment=derived_cache.Cache(conn).memo('aligned-comparison',dict(before=basis['previous_sha256'],after=observed['sha256'],content_type=observed['content_type']),
                lambda:aligned_review.compare(gate.blob(conn,basis['previous_sha256']),gate.blob(conn,observed['sha256']),observed['content_type']))
            path=Path(task['packet_path']).with_name('aligned-review-'+h.sha(alignment)+'.json');write(path,alignment,immutable=True)
            overview['aligned_review']=str(path)
            overview['aligned_groups']=[dict(id=g['id'],kind=g['kind'],before_count=len(g.get('before',[])),after_count=len(g.get('after',[]))) for g in alignment['groups']]
            fresh=copy.deepcopy(task['receipt_template']);fresh['raw_change_review']=aligned_review.template(comparison,alignment)
            from flwu.workflow_contracts import contract
            template=Path(task['packet_path']).with_name('receipt-template-v6-'+h.sha(fresh)+'.json');write(template,fresh,immutable=True)
            overview['receipt_template']=str(template);overview['output_contract']=contract(task['kind'],fresh)
            overview['receipt_template_sha256']=h.sha(template.read_bytes())
            overview['output_contract']['field_guidance'][-1]='raw_change_review schema_version=2 binds comparison_sha256 and alignment_sha256; preserve every group id and complete observed_change, impact and unresolved=false only when evidence supports it.'
            overview['aligned_instructions']='Read every group from aligned_review. For embedded JSON/HTML read decoded_fields, including dates, filenames, URLs, content identities and statuses; do not summarize these as CMS metadata. Check decoding limits and original context. Complete observed_change and impact with evidence-specific analysis. Set unresolved=false only when supported; an unresolved group cannot supply a completed no-change/reuse proof. Alignment does not discard scripts, attributes, links, nesting or serialization obligations.'
            overview['reading_order']=[
                'Read research_scope, source_role and this current output contract first.',
                'Read every aligned group from aligned_review, one group at a time, with acquired context. The legacy positional comparison remains an audit aid; use the returned v2 group template instead of writing one sentence per positional artifact.',
                'Read only affected indexed prior findings, preserving full nested fields and version guards when changing them.',
                'Do not infer missing evidence from truncated output. Keep unresolved groups explicit; never convert them into a no-change proof.',
            ]
    overview_path=Path(task['packet_path']).with_name('review-overview-v6-'+h.sha(overview)+'.json');write(overview_path,overview,immutable=True)
    from flwu.review_evidence import augment
    overview_path=augment(config,task,overview,alignment)
    return dict(kind=task['kind'], identity=task['identity'], packet=task['packet_path'],
                review_guide=str(overview_path), full_review_guide=str(guide_path),
                receipt_template=str(template), save_receipt=task['receipt_path'],
                command=task['submit_command']+' --advance', completion_checks=task['completion_checks'])


def available_reviews(queue, deferred=()):
    """Whether the queue still owns the source/opinion stage (including exceptions)."""
    return (any(t['reason'] not in ('retrieval_failed', 'not_fetched')
                and (not deferred or 'source:'+h.sha(t) not in deferred)
                for t in queue['source_reviews']['tasks']) or
            any(not set(t['reasons']) & {'official_status_source_unavailable', 'opinion_download_unavailable'}
                and (not deferred or 'opinion:'+h.sha(t) not in deferred)
                for t in queue['opinion_reviews']['tasks']))


def opinion_packet(config, task):
    template=copy.deepcopy(task['review_template'])
    observation=task['source_observation']
    template['citations']=[dict(sha256=observation['sha256'],text_sha256=observation['text_sha256'],quote='',locator='')]
    return packet(config, 'opinion_review', task['opinion']['id'], task, template,
                 'Read the acquired opinion and status evidence. Screen relevance; for relevant opinions '
                 'provide supported summary, holding, disposition and author names.',
                 checks=('Exact opinion signature and citations validated by opinion-review',))


def tasks(conn, config, queue, *, include_deferred=False, projection=None):
    """One saved source/opinion at a time; downstream assembly is a separate stage."""
    from flwu.publication_pending import authorized_deferrals

    deferred = {}
    if not include_deferred and config.get('mode') == 'publish':
        _, deferred = authorized_deferrals(conn, h.sha(config), config['registry']['stream'], queue)
    available=False
    for task in queue['source_reviews']['tasks']:
        if (task['reason'] not in ('retrieval_failed', 'not_fetched')
                and (not deferred or 'source:'+h.sha(task) not in deferred)):
            available=True
            template = copy.deepcopy(task['review_template'])
            observed = task['observation']
            for side, prefix in (('current',''),('previous','previous_')):
                if observed.get(prefix+'sha256') and observed.get(prefix+'text_sha256'):
                    lines=task.get('changed_text_lines',{}).get(side,[])
                    template['support'][side] = [dict(sha256=observed[prefix+'sha256'],
                        text_sha256=observed[prefix+'text_sha256'],quote=line,
                        locator=f'{side} extraction: changed line {number}')
                        for number,line in enumerate(lines,1)] if lines else [dict(
                            sha256=observed[prefix+'sha256'],text_sha256=observed[prefix+'text_sha256'],quote='',locator='')]
            template['outcome']=''
            yield packet(config, 'source_review', task['source_id'], task, template,
                         'This candidate remains after raw/content/component hash reuse; do not reopen reused sources. '
                         'Read this source and its diff/prior findings. Fill the exact receipt. Code compares hashes; '
                         'you interpret civil/commercial relevance. Exact changed-line quotations are prefilled, not reviewed. '
                         'Read every changed line and its context; fill outcome, scope, summary and substantive support.reason. '
                         'If raw_comparison_path is present, inspect that original-content comparison and originals as needed; '
                         'when the receipt template includes raw_change_review, complete its inspection method and a specific reason for every change. '
                         'Otherwise the comparison is an inspection aid: explain relevant original-content changes in support.reason '
                         'and do not add raw_change_review or other fields to the receipt. '
                         'Use raw_comparison_decoded_path for nested HTML/JSON inspection instead of writing decoding helpers; '
                         'the original comparison remains authoritative and decoding limits require original inspection. '
                         'Identical extracted text cannot establish harmless original-byte changes. '
                         'Do not retype prefilled quotes or omit path/heading lines. Missing extraction remains unfinished.',
                         checks=('Exact acquisition and quoted support validated by source-gate review',))
    for task in queue['opinion_reviews']['tasks']:
        if (not set(task['reasons']) & {'official_status_source_unavailable','opinion_download_unavailable'}
                and (not deferred or 'opinion:'+h.sha(task) not in deferred)):
            available=True
            yield opinion_packet(config, task)
    if available:return
    from flwu.workflow_report import tasks as report_tasks
    from flwu.publication_driver import KINDS
    done = accepted(conn, config, task_kinds=tuple(KINDS))
    missing = False
    for task in report_tasks(conn, config, queue):
        yield task
        missing |= task['packet_sha256'] not in done
    if missing:
        return
    from flwu.workflow_report import assemble
    _, _, _, fingerprint = assemble(conn, config, queue)
    prepared = next((e for e in reversed(events(conn, config, kinds=('report_prepared',)))
                     if e['fingerprint']==fingerprint), None)
    if projection is not None:
        projection['prepared'] = prepared
    if prepared is None:
        return
    from flwu.workflow_directory import tasks as directory_tasks
    checked_tasks = []
    for task in directory_tasks(conn, config, prepared):
        yield task
        checked_tasks.append(task)
        missing |= task['packet_sha256'] not in done
    if missing:
        return
    from flwu.workflow_directory import current as current_directories
    directories = current_directories(conn, config, prepared, checked_tasks=checked_tasks)
    if projection is not None:
        projection['directories'] = directories
    if directories is not None:
        from flwu.workflow_release import tasks as release_tasks
        yield from release_tasks(conn, config, prepared, directories)


def inspect(run_dir, *, emit=False, inline=False):
    config = load(run_dir)
    with locked(config), h.database(config['database']) as conn:
        return inspect_locked(conn, config, emit=emit, inline=inline)


def inspect_locked(conn, config, *, emit=False, inline=False, selection=None, queue=None):
    """Select once under the coordinator lock, optionally retaining the exact packet."""
    from flwu.workflow_deployment import completed_release
    completed = completed_release(conn, config)
    if completed:
        from flwu import workflow_short
        return workflow_short.present(conn, config, latest_queue(conn, config), accepted(conn, config), completed)
    from flwu import county_baseline_link
    county_baseline_link.ensure(conn, config)
    if queue is None:
        queue = latest_queue(conn, config, refresh=True)
    if queue is None:
        return dict(phase='acquisition', complete=False, command=acquisition_command(config),
                    explanation='No completed standard acquisition result. Resume the exact command; wait if it is active.')
    from flwu import workflow_short
    decisions = None
    def present(result):
        saved = accepted(conn, config) if decisions is None else decisions
        return workflow_short.present(conn, config, queue, saved, result)
    missing=next((t for t in queue['source_reviews']['tasks'] if t.get('requires_content_correction')),None)
    if missing:
        receipt=projection_folder(config,'content-corrections')/(missing['observation']['capture_id']+'.json')
        if emit:write(receipt,dict(observation_capture_id=missing['observation']['capture_id'],reviewer='Deterministic source-content guard'),immutable=True)
        return present(dict(phase='source_content_correction',complete=False,identity=missing['source_id'],
            explanation=missing['content_limitation']['reason'],
            command=command(config,'source-gate','correct-content','--database',config['database'],
                '--registry',str(Path(config['run_dir'])/'expanded-registry.json'),'--receipt',str(receipt))))
    correction=source_correction(conn,config,queue,emit=emit)
    # Keep correction evidence separate from ordinary review; other available
    # source/opinion tasks can advance while technical maintenance is pending.
    # Publication tasks cannot be returned while available review evidence
    # remains. Defer their expensive evidence joins until that stage is
    # reachable; retain the same validators and reuse order at the boundary.
    from flwu.publication_pending import authorized_deferrals
    deferred = {}
    if config.get('mode') == 'publish':
        _, deferred = authorized_deferrals(conn, h.sha(config), config['registry']['stream'], queue)
    if not available_reviews(queue, deferred):
        from flwu.workflow_report import reuse_mappings, reuse_coverage
        reuse_coverage(conn,config,queue)
        reuse_mappings(conn,config,queue)
    decisions = accepted(conn, config)
    # One inspection holds the workflow lock. Previously flagged packets
    # need one authoritative snapshot, not a full event replay per packet.
    checkpoints=workflow_short.unresolved(conn,config)
    exceptions=[]
    projection={}
    for task in tasks(conn, config, queue, projection=projection):
        if task['packet_sha256'] not in decisions:
            if correction and task['kind']=='source_review' and task['identity']==correction['identity']:
                continue  # The predecessor-bound maintenance correction owns this source.
            if task['kind'] in ('source_review','opinion_review'):
                result,exception=workflow_short.view(conn,config,task,emit=emit,checkpoints=checkpoints,inline=inline)
                if exception:
                    exceptions.append(exception)
                    continue
                if selection is not None:
                    selection.append(task)
                result['acquisition_complete']=queue['acquisition_complete']
                return present(result)
            if selection is not None:
                selection.append(task)
            result = dict(phase=task['kind'], complete=False,
                          acquisition_complete=queue['acquisition_complete'])
            result.update(materialize(config, task, conn) if emit else
                          dict(identity=task['identity'], next_command=command(config,'workflow','next-task','--run-dir',config['run_dir'])))
            return present(result)
    if correction:
        if emit:correction=source_correction(conn,config,queue,emit=True)
        # Existing append-only correction/revise protocol remains available
        # to a maintenance reviewer, outside the routine short-answer path.
        return present(dict(phase='review_exceptions',complete=False,exceptions=exceptions,
                    correction=correction,explanation='Finish the preserved source correction before finalization.'))
    if exceptions:
        return present(dict(phase='review_exceptions',complete=False,exceptions=exceptions,
                    acquisition_complete=queue['acquisition_complete'],
                    explanation='Ordinary reviews are exhausted. These sources remain unreviewed; explicit maintenance is required before completion or baseline advancement.'))
    from flwu.workflow_report import state
    if 'prepared' in projection:
        if projection['prepared'] is None:
            return present(dict(phase='prepare_report',complete=False,
                                command=command(config,'prepare-report','--run-dir',config['run_dir'])))
        if 'directories' in projection:
            if projection['directories'] is None:
                return present(dict(phase='refresh_directory',complete=False,
                                    command=command(config,'refresh-directory','--run-dir',config['run_dir'])))
            from flwu.workflow_release import state as release_state
            return present(release_state(conn,config,projection['prepared'],projection['directories'],emit=emit))
    return present(state(conn, config, queue, emit=emit))


def submit(run_dir, packet_path, receipt_path):
    config = load(run_dir)
    supplied = read(packet_path)
    receipt = read(receipt_path)
    with locked(config), h.database(config['database']) as conn:
        packet_sha256 = supplied.get('packet_sha256')
        done = accepted(conn, config, packet_sha256=packet_sha256).get(packet_sha256)
        if done:
            if supplied != done['task']:
                raise ValueError('Completed task packet was modified')
            if receipt != done['receipt']:
                raise ValueError('Completed task receipt changed; an explicit new review is required')
            if supplied.get('kind')=='source_review':
                from flwu.review_withdrawal import withdrawals
                if h.sha(receipt) in withdrawals(conn,config['registry']['stream']):
                    raise ValueError('This accepted review was withdrawn; use workflow revise with a supported correction')
                from flwu.raw_comparison import review_quality_issue
                issue=review_quality_issue(receipt.get('raw_change_review'))
                if issue:raise ValueError(issue+'; request next-task and use the returned workflow revise correction')
            return dict(replayed=True, packet_sha256=done['packet_sha256'])
        queue = latest_queue(conn, config, refresh=True)
        if queue is None:
            raise ValueError('Complete acquisition first')
        current = next((t for t in tasks(conn, config, queue)
                        if t['packet_sha256']==supplied.get('packet_sha256')), None)
        # The domain review may commit before our completion event. Only replay
        # a previously validated, durably saved submission of the exact receipt.
        if current is None and supplied['kind'] in ('source_review','opinion_review'):
            retry = next((e for e in reversed(events(conn, config, kinds=('submission',),
                                                    packet_sha256=packet_sha256))
                          if e['task']==supplied and e['receipt']==receipt), None)
            if retry:
                current = retry['task']
        if current is None or current != supplied:
            raise ValueError('Task packet is stale or modified; request next-task again')
        record(conn, config, dict(kind='submission', task=current, receipt=receipt))
        registry = gate.load_registry(Path(config['run_dir'])/'expanded-registry.json')
        if current['kind']=='source_review':
            result = gate.accept(conn, registry, receipt)
        elif current['kind']=='opinion_review':
            result = opinions.accept_review(conn, registry, receipt)
        elif current['kind'] in ('directory_review','directory_removal'):
            from flwu.workflow_directory import validate_decision
            result = validate_decision(conn, config, current, receipt)
        elif current['kind'] in ('roster_review','publication_verification','publication_acceptance'):
            from flwu.workflow_release import validate_decision
            result = validate_decision(conn, config, current, receipt)
        else:
            from flwu.workflow_report import validate_decision
            result = validate_decision(conn, config, current, receipt)
        return save_decision(conn, config, current, receipt, result)


def save_decision(conn, config, task, receipt, validation, *, checkpoints=None):
    event = dict(kind='decision', packet_sha256=task['packet_sha256'], task=task,
                 receipt=receipt, validation=validation)
    saved = record(conn, config, event)
    from flwu.workflow_short import unresolved
    if checkpoints is None:checkpoints=unresolved(conn, config)
    if task['packet_sha256'] in checkpoints:
        record(conn, config, dict(kind='review_exception_resolved', packet_sha256=task['packet_sha256'],
                                  validation=validation))
    write(projection_folder(config, 'accepted')/(task['packet_sha256']+'.json'), event, immutable=True)
    return dict(capture_id=saved['capture_id'], packet_sha256=task['packet_sha256'],
                next_command=command(config, 'workflow', 'next-task', '--run-dir', config['run_dir']))


def submit_and_next(run_dir, packet_path, receipt_path, *, predecessor=None, reason=None):
    """One process/preflight; commits remain recoverable at the existing boundary."""
    saved = (revise(run_dir, packet_path, receipt_path, predecessor, reason)
             if predecessor is not None else submit(run_dir, packet_path, receipt_path))
    try:
        return inspect(run_dir, emit=True)
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error) as exc:
        raise ValueError('Review submission is saved (' + str(saved.get('capture_id', 'exact replay'))
                         + '), but advancement failed: ' + str(exc)
                         + '. Retry next-task or the exact same submission; do not create another receipt.') from exc


def revise(run_dir, packet_path, receipt_path, predecessor, reason):
    """Append a validated correction; never replace an earlier decision."""
    config=load(run_dir);supplied=read(packet_path);receipt=read(receipt_path)
    if not reason or not reason.strip():raise ValueError('Correction requires --reason')
    with locked(config),h.database(config['database']) as conn:
        history=events(conn,config)
        if any(e['kind']=='report_prepared' and conn.execute(
                'SELECT 1 FROM finalized_reports WHERE capture_seq=?',(e['capture_seq'],)).fetchone()
               for e in history):
            raise ValueError('Finalized workflow is immutable; initialize a new correction run')
        old=review_decision(conn,config,supplied)
        if not old or old['task']!=supplied:raise ValueError('Correction requires an exact accepted packet')
        if old.get('supersedes')==predecessor and old['receipt']==receipt and old.get('correction_reason')==reason:
            return dict(replayed=True,decision_sha256=h.sha(old))
        if h.sha(old)!=predecessor:raise ValueError('Stale predecessor; inspect the current accepted decision')
        if receipt==old['receipt']:raise ValueError('Correction must change the receipt')
        kind=supplied['kind']
        if kind == 'source_review':
            registry = gate.load_registry(Path(config['run_dir'])/'expanded-registry.json')
            # Completed source tasks disappear from the pending queue. Validate the
            # saved task against the current domain observation and decision instead.
            observation = next((o for o in reversed(gate.observations(conn, registry['stream']))
                                if o['source_id'] == supplied['identity']), None)
            if (not observation or not observation['success'] or
                    observation['capture_id'] != old['receipt']['observation_capture_id']):
                raise ValueError('Correction source observation is no longer current')
            for key in ('source_id', 'observation_capture_id', 'sha256', 'review_protocol'):
                if receipt.get(key) != old['receipt'][key]:
                    raise ValueError('Correction must retain the accepted source evidence identity')
            domain = next((r for r in reversed(gate.reviews(conn, registry['stream']))
                           if r['source_id'] == supplied['identity']), None)
            # Allow an exact retry after the domain commit but before the coordinator
            # commit. A different intervening review must never be overwritten.
            if not domain or domain['receipt_sha256'] not in (h.sha(old['receipt']), h.sha(receipt)):
                raise ValueError('Source review changed outside this decision; reconcile before correcting')
            result = gate.accept(conn, registry, receipt)
            current = supplied
        else:
            if kind not in ('publication_mapping','coverage_review','directory_review','directory_removal'):
                raise ValueError('Use the domain review correction command for this task kind')
            queue=latest_queue(conn,config,refresh=True)
            current=next((t for t in tasks(conn,config,queue) if t['packet_sha256']==supplied['packet_sha256']),None)
            if current!=supplied:raise ValueError('Correction packet is no longer current')
            if kind.startswith('directory_'):
                from flwu.workflow_directory import validate_decision
            else:
                from flwu.workflow_report import validate_decision
            result=validate_decision(conn,config,current,receipt)
        event=dict(kind='decision',packet_sha256=current['packet_sha256'],task=current,
                   receipt=receipt,validation=result,supersedes=predecessor,correction_reason=reason)
        saved=record(conn,config,event)
        write(Path(config['run_dir'])/'workflow'/'corrections'/(h.sha(event)+'.json'),event,immutable=True)
        return dict(capture_id=saved['capture_id'],decision_sha256=h.sha(event),
                    next_command=command(config,'workflow','next-task','--run-dir',config['run_dir']))


def decision(run_dir, packet_path):
    config=load(run_dir);task=read(packet_path)
    with locked(config),h.database(config['database']) as conn:
        event=review_decision(conn,config,task)
        if event is None or event['task']!=task:raise ValueError('No accepted decision for this exact packet')
        return dict(decision_sha256=h.sha(event),decision=event)
