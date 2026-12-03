"""Bounded groups of independent editorial mappings for reviewed source changes."""
from pathlib import Path
import shlex

from flwu import history as h, workflow as w, workflow_report as report
from flwu.evidence_binding import AcquisitionIndex

MAX_CARDS = 6
MAX_CHARACTERS = 65_000
ISSUED = 'publication_mapping_batch_issued'
SUBMISSION = 'publication_mapping_batch_submission'


def manifest_path(config, handle):
    return Path(config['run_dir'])/'workflow'/'publication-mapping-batches'/(handle+'.json')


def issue(conn, config, state, first):
    from flwu.publication_driver import prepare_card
    from flwu.review_transport import _wrapper
    from flwu.workflow_short import unresolved

    if (config['mode'] != 'publish' or first['kind'] != 'publication_mapping'
            or first['inputs']['finding']['kind'] != 'source_change'
            or w.review_protocol(conn, config) < 2):
        return None
    prior = conn.execute('SELECT seq FROM captures WHERE capture_id=?',
                         (config['baseline_capture'],)).fetchone()
    cutoff = prior[0] if prior else 0
    queue = w.latest_queue(conn, config)
    done = w.accepted(conn, config)
    checkpoints = unresolved(conn, config)
    cards, selected = [], []
    characters = 0
    started = False
    for task in report.tasks(conn, config, queue):
        started = started or task == first
        digest = task['packet_sha256']
        if not started or digest in done or digest in checkpoints:
            continue
        if (task['kind'] != 'publication_mapping' or task['inputs']['finding']['kind'] != 'source_change'
                or task['inputs']['capture_seq'] <= cutoff):
            continue
        card = prepare_card(conn, task, config)['card']
        length = len(h.canonical(card))
        if len(cards) == MAX_CARDS or characters + length > MAX_CHARACTERS:
            break
        characters += length
        cards.append(dict(id='I'+str(len(cards)+1), card=card))
        selected.append(task)
    if len(cards) < 2 or selected[0] != first:
        return None
    manifest = dict(contract_sha256=h.sha(config), queue_sha256=h.sha(queue), tasks=selected,
                    cards_sha256=h.sha(cards))
    handle = h.sha(manifest)[:24]
    path = manifest_path(config, handle)
    w.write(path, manifest, immutable=True)
    event = dict(kind=ISSUED, handle=handle, projection_hashes=w.projection_hashes([path]))
    if event not in w.events(conn, config, kinds=(ISSUED,)):
        w.record(conn, config, event)
    card = dict(question='Decide each independent source change using its own evidence and reporting window.',
                evidence=cards, answer=dict(decisions={row['id']:row['card']['answer'] for row in cards}),
                instructions='Use the individual answer forms. Submit only decided items, including the first card. '
                             'Every inclusion requires supported procedural change and timing.')
    return dict(phase='publication_mapping', complete=False, acquisition_complete=queue['acquisition_complete'],
                review_progress=state['review_progress'], review_mode='inline_answer',
                task_handle=handle, review_card=card, command=shlex.join([str(_wrapper(config)), handle]))


def submit(conn, config, handle, answer_path, value):
    from flwu.publication_driver import compile_card, prepare_card
    from flwu.workflow_short import checkpoint, unresolved

    path = manifest_path(config, handle)
    issued = next((event for event in w.events(conn, config, kinds=(ISSUED,))
                  if event['handle'] == handle), None)
    if issued is None:
        raise ValueError('Unknown publication mapping batch handle')
    w.verify_projections(issued)
    bind = w.read(path)
    if bind['contract_sha256'] != h.sha(config) or h.sha(bind)[:24] != handle:
        raise ValueError('Publication mapping batch binding changed')
    tasks = {'I'+str(n):task for n, task in enumerate(bind['tasks'], 1)}
    bundles = {ref:prepare_card(conn, task, config) for ref, task in tasks.items()}
    if h.sha([dict(id=ref,card=bundle['card']) for ref, bundle in bundles.items()]) != bind['cards_sha256']:
        raise ValueError('Issued publication mapping cards changed; request checked next')
    decisions = value.get('decisions') if isinstance(value, dict) and set(value) == {'decisions'} else None
    if not isinstance(decisions, dict) or 'I1' not in decisions or set(decisions)-tasks.keys():
        raise ValueError('Use the issued mapping answers and include the first card')
    event = dict(kind=SUBMISSION, handle=handle, answer_sha256=h.sha(answer_path.read_bytes()),
                 projection_hashes=w.projection_hashes([answer_path]))
    previous = next((prior for prior in w.events(conn, config, kinds=(SUBMISSION,))
                     if prior['handle']==handle), None)
    if previous and previous != event:
        raise ValueError('Use the exact saved batch answer on retry')
    version = conn.execute('PRAGMA data_version').fetchone()[0]
    queue = w.latest_queue(conn, config, refresh=True)
    if queue is None or h.sha(queue) != bind['queue_sha256']:
        raise ValueError('Publication acquisition changed; request checked next')
    if previous is None:
        selected = []
        w.inspect_locked(conn, config, selection=selected, queue=queue)
        if selected != [tasks['I1']]:
            raise ValueError('The first batch task changed; request checked next')
    current = {task['packet_sha256']:task for task in report.tasks(conn, config, queue)}
    accepted = w.accepted(conn, config)
    checkpoints = unresolved(conn, config)
    index = AcquisitionIndex(conn, config['registry']['stream'])
    ready = []
    for ref, task in tasks.items():
        if ref not in decisions:
            continue
        digest = task['packet_sha256']
        prior = accepted.get(digest)
        if (prior['task'] if prior else current.get(digest)) != task:
            raise ValueError('Publication mapping batch contains a stale task: '+ref)
        answer = decisions[ref]
        if not isinstance(answer, dict):
            raise ValueError('Use the issued answer form for '+ref)
        receipt = compile_card(task, bundles[ref], answer)
        if prior:
            if previous is None or prior['receipt'] != receipt:
                raise ValueError('Publication mapping batch contains an already reviewed task: '+ref)
            w.write(w.projection_folder(config,'accepted')/(digest+'.json'),prior,immutable=True)
            continue
        if receipt is None:
            if digest not in checkpoints:
                ready.append((task, None, answer['reason']))
            continue
        if digest in checkpoints:
            raise ValueError('Use the explicit retry for the unresolved mapping: '+ref)
        checked = report.validate_decision(conn, config, task, receipt, index=index)
        ready.append((task, receipt, checked))
    if previous is None:
        w.record(conn, config, event)
    for task, receipt, result in ready:
        if conn.execute('PRAGMA data_version').fetchone()[0] != version:
            raise ValueError('Publication evidence changed during the mapping batch')
        w.materialize(config, task)
        if receipt is None:
            checkpoint(conn, config, task, result, 'model_uncertainty')
            continue
        w.record(conn, config, dict(kind='submission', task=task, receipt=receipt))
        w.save_decision(conn, config, task, receipt, result, checkpoints=checkpoints)
