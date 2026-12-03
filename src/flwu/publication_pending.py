"""Explicit accounting for unfinished work in the pinned acquisition queue."""
import json

from flwu import history as h


def pending(queue):
    sources = queue.get('source_reviews')
    opinions = queue.get('opinion_reviews')
    discovery = queue.get('discovery')
    if not all(isinstance(x, dict) for x in (sources, opinions, discovery)):
        raise ValueError('Standard update snapshot lacks source/opinion/discovery queues')
    result = {}

    def add(kind, task, unavailable=False, hashes=()):
        identity = kind + ':' + h.sha(task)
        result[identity] = {'task': task, 'unavailable': unavailable,
                            'hashes': {x for x in hashes if x}}

    for task in sources['tasks']:
        add('source', task, task['reason'] in ('retrieval_failed', 'not_fetched'),
            [(task.get('observation') or {}).get('sha256')])
    for task in opinions['tasks']:
        add('opinion', task, bool(set(task['reasons']) &
            {'official_status_source_unavailable', 'opinion_download_unavailable'}),
            [(task.get('source_observation') or {}).get('sha256'),
             task['opinion'].get('status_source', {}).get('sha256')])
    for task in sources['effective_date_tasks']:
        add('effective_date', task)
    for url in sources['unregistered_previous_sources']:
        add('unregistered_source', {'url': url})
    for court in discovery['courts']:
        if not court['complete']:
            add('listing_failure', court, True)
    for key in ('detail_failures', 'tracked_identity_failures'):
        for failure in discovery[key]:
            add(key, failure, True)
    return result


def deferral_bindings(queue):
    bindings = {}
    for identity, item in pending(queue).items():
        evidence = item['task']
        if identity.startswith('unregistered_source:'):
            url = evidence['url']
            if url in queue.get('reviewed_supplements', {}):
                continue  # The existing coverage gate can validate the saved review.
            evidence = [evidence, queue.get('unregistered_source_evidence', {}).get(url), None]
        bindings[identity] = h.sha(evidence)
    return bindings


def authorized_deferrals(conn, contract_sha256, target, queue, *, through_seq=None, required=None):
    """Match only the authorized task versions within this workflow contract."""
    rows = conn.execute(
        "SELECT payload FROM captures WHERE stream=? AND seq<=coalesce(?,seq) "
        "AND json_extract(payload,'$.workflow.kind')='publication_deferral'",
        ('workflow:' + contract_sha256, through_seq)).fetchall()
    if not rows and required is None:
        return None, {}
    if len(rows) != 1:
        raise ValueError('Publication deferral requires one saved authorization')
    event = json.loads(rows[0][0])['workflow']
    digest = h.sha(event)
    if ((required is not None and digest != required)
            or (event['target'], event['run_id'], event['bounds']) !=
               (target, queue['run_id'], queue['bounds'])):
        raise ValueError('Publication deferral differs from the saved run authorization')
    dispositions = {
        key: dict(task_id=key, decision='deferred', reason=event['reason'], citations=[])
        for key, binding in deferral_bindings(queue).items()
        if event['tasks'].get(key) == binding
    }
    return digest, dispositions


def defer(run_dir, run_id, reason):
    from flwu import review_batch, source_review_batch, workflow as w

    config = w.load(run_dir)
    if config['mode'] != 'publish' or config['run_id'] != run_id or not reason or not reason.strip():
        raise ValueError('Deferral requires the exact publish run ID and explicit authorization rationale')
    with w.locked(config), h.database(config['database']) as conn:
        existing = w.events(conn, config, kinds=('publication_deferral',))
        if existing:
            if existing[0]['reason'] != reason or len(existing) != 1:
                raise ValueError('A saved publication deferral cannot be broadened')
            return dict(authorization_sha256=h.sha(existing[0]), task_count=len(existing[0]['tasks']))
        review_batch.require_drained(config)
        source_review_batch.require_drained(config)
        queue = w.latest_queue(conn, config, refresh=True)
        if queue is None or not (bindings := deferral_bindings(queue)):
            raise ValueError('No saved pending tasks to defer')
        event = dict(kind='publication_deferral', target=config['registry']['stream'], run_id=run_id,
                     bounds=queue['bounds'], queue_sha256=h.sha(queue), tasks=bindings, reason=reason)
        w.record(conn, config, event)
        return dict(authorization_sha256=h.sha(event), task_count=len(bindings))


def open_gaps(queue, dispositions):
    """Retain each open task's original scope and immutable queue binding."""
    expected = pending(queue)
    gaps = list(queue['discovery'].get('carried_acquisition_gaps', []))
    queue_sha256 = h.sha(queue)
    for decision in dispositions:
        if decision['decision'] not in ('unavailable', 'deferred'):
            continue
        task_id = decision['task_id']
        task = expected[task_id]['task']
        kind = task_id.split(':', 1)[0]
        identity = (task.get('channel') or task.get('url') or task.get('opinion', {}).get('id')
                    or task.get('id') or task.get('source_id'))
        gaps.append(dict(run_id=queue['run_id'], bounds=queue['bounds'], task_id=task_id,
                         kind=kind, identity=identity, decision=decision, queue_sha256=queue_sha256))
    return gaps


def baseline_gaps(conn, capture_id):
    import json
    from flwu.publication_acceptance import acquisition_queue
    if not capture_id:
        return []
    row = conn.execute('SELECT * FROM captures WHERE capture_id=?', (capture_id,)).fetchone()
    if row is None:raise ValueError('Missing baseline for acquisition gap recovery')
    report = json.loads(row['payload']).get('workflow_report', {})
    if 'open_acquisition_gaps' in report:return report['open_acquisition_gaps']
    dispositions = report.get('coverage_dispositions', [])
    if not any(d['decision']=='unavailable' for d in dispositions):return []
    return open_gaps(acquisition_queue(conn, row), dispositions)


def template(queue):
    return [{'task_id': key, 'decision': '', 'reason': '', 'citations': []}
            for key in pending(queue)]


def validate(queue, dispositions, index, *, deferred=None):
    expected = pending(queue)
    if not isinstance(dispositions, list) or any(not isinstance(d, dict) for d in dispositions):
        raise ValueError('Pending acquisition tasks require explicit dispositions')
    ids = [d.get('task_id') for d in dispositions]
    if (any(not isinstance(key, str) for key in ids) or len(ids) != len(set(ids))
            or set(ids) != set(expected)):
        raise ValueError('Every pending acquisition task requires exactly one disposition')
    for disposition in dispositions:
        authorization = (deferred or {}).get(disposition['task_id'])
        if authorization is not None:
            if authorization != disposition:
                raise ValueError('Pending disposition differs from the authorized deferral')
            continue
        validate_disposition(expected, disposition, index, queue=queue)


def validate_disposition(expected, disposition, index, *, queue=None):
    """Validate one model decision without pretending other tasks are complete."""
    if set(disposition) != {'task_id', 'decision', 'reason', 'citations'}:
        raise ValueError('Use the generated pending-task disposition fields')
    if disposition['task_id'] not in expected:
        raise ValueError('Unknown pending-task identity')
    task = expected[disposition['task_id']]
    if not isinstance(disposition['reason'], str) or not disposition['reason'].strip():
        raise ValueError('Pending-task disposition requires a substantive explanation')
    citations = disposition['citations']
    if not isinstance(citations, list):
        raise ValueError('Pending-task citations must be a list')
    for cite in citations:
        index.validate(cite)
        if not cite.get('quote'):
            raise ValueError('Pending-task exclusion requires quoted evidence')
    if disposition['decision'] == 'reviewed_supplement':
        proof = (index.reviewed_supplement(queue, task['task']['url'])
                 if queue and disposition['task_id'].startswith('unregistered_source:') else None)
        if not proof:
            raise ValueError('Reviewed supplement requires a current exact-URL acquisition and completed matching review')
        if proof != queue.get('reviewed_supplements', {}).get(task['task']['url']):
            raise ValueError('Supplemental review proof is stale; refresh the standard queue')
        return proof
    if disposition['decision'] == 'unavailable':
        supplemental_failure = (disposition['task_id'].startswith('unregistered_source:')
                                and index.unavailable(task['task']['url']))
        if not task['unavailable'] and not supplemental_failure:
            raise ValueError('Available unreviewed evidence cannot be marked unavailable')
    elif disposition['decision'] == 'scope_excluded':
        if not citations:
            raise ValueError('Scope exclusion requires acquired cited support')
        if task['hashes'] and not any(c['sha256'] in task['hashes'] for c in citations):
            raise ValueError('Scope exclusion must cite the pending task source')
    else:
        raise ValueError('Finish the review and refresh the queue, or record supported scope_excluded/unavailable')
