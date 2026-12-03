"""Submit independent verification cards against one checked release candidate."""
from pathlib import Path
import shlex

from flwu import history as h, workflow as w, workflow_release as release


def manifest_path(config, handle):
    return Path(config['run_dir'])/'workflow'/'publication-verification-batches'/(handle+'.json')


def issue(conn, config, state, first, individual_command):
    if first['kind']!='publication_verification' or not w.events(
            conn, config, kinds=('directory_publication_deferral',)):
        return None
    from flwu.publication_driver import prepare_card
    from flwu.review_transport import _wrapper

    data = first['inputs']
    prepared = next(entry for entry in reversed(w.events(conn,config,kinds=('report_prepared',)))
                    if entry['capture_id']==data['capture_id'])
    directories = next(entry for entry in reversed(w.events(conn,config,kinds=('directories_prepared',)))
                       if h.sha([prepared,entry])==data['build_identity'])
    build = dict(identity=data['build_identity'],site=data['site'])
    manifest = w.read(prepared['acceptance_template'])
    done = w.accepted(conn,config,task_kinds=('publication_verification',))
    items,saved,_ = release.campaign_items(conn,config,prepared,directories,manifest,done)
    tasks = list(release.verification_packets(config,prepared,build,items,saved))
    if not tasks or tasks[0]!=first:
        raise ValueError('Verification candidate changed; request checked next')
    if len(tasks)==1:
        return None
    binding = dict(contract_sha256=h.sha(config),tasks=tasks)
    handle = h.sha(binding)[:24]
    path = manifest_path(config,handle)
    w.write(path,binding,immutable=True)
    hashes = w.projection_hashes([path])
    cards = []
    for position, task in enumerate(tasks,1):
        w.write(task['packet_path'],task,immutable=True)
        card = prepare_card(conn,task,config)['card']
        card_path = path.with_suffix('')/(str(position)+'.json')
        w.write(card_path,card,immutable=True)
        hashes.update(w.projection_hashes([card_path,task['packet_path']]))
        cards.append(dict(id='V'+str(position),card=str(card_path),items=len(task['inputs']['items'])))
    event = dict(kind='verification_batch_issued',handle=handle,projection_hashes=hashes)
    if event not in w.events(conn,config,kinds=('verification_batch_issued',)):
        w.record(conn,config,event)
    return dict(phase=first['kind'],complete=False,review_progress=state['review_progress'],
                review_mode='inline_answer',task_handle=handle,
                review_card=dict(question='Verify the independent cards for this exact release.',
                    evidence=cards, answer={'decisions':{'V1':'Use the individual card answer.'}},
                    instructions='Open each complete card before answering. Submit verify answers only, '
                                 'including V1. Use the separate first-card command for a correction '
                                 'or substantive uncertainty. Other cards can remain open.',
                    first_card_command=individual_command),
                command=shlex.join([str(_wrapper(config)),handle]))


def submit(conn, config, handle, answer_path, value):
    from flwu.publication_driver import compile_card, prepare_card, save_verified_items

    path = manifest_path(config,handle)
    issued = next((e for e in w.events(conn,config,kinds=('verification_batch_issued',))
                   if e['handle']==handle),None)
    if issued is None:
        raise ValueError('Unknown verification batch handle')
    w.verify_projections(issued)
    binding = w.read(path)
    if binding['contract_sha256']!=h.sha(config) or h.sha(binding)[:24]!=handle:
        raise ValueError('Verification batch binding changed')
    decisions = value.get('decisions') if isinstance(value,dict) and set(value)=={'decisions'} else None
    tasks = {'V'+str(n):task for n,task in enumerate(binding['tasks'],1)}
    if not isinstance(decisions,dict) or 'V1' not in decisions or set(decisions)-tasks.keys():
        raise ValueError('Use the issued verification answers and include V1')
    sha = h.sha(answer_path.read_bytes())
    request = dict(kind='verification_batch_submission',handle=handle,answer_sha256=sha,
                   projection_hashes=w.projection_hashes([answer_path]))
    previous = next((e for e in w.events(conn,config,kinds=('verification_batch_submission',))
                     if e['handle']==handle),None)
    if previous is not None and previous!=request:
        raise ValueError('Use the exact saved verification answer on retry')
    saved = {e['packet_sha256'] for e in w.events(conn,config,kinds=('verified_batch_items',))
             if previous is not None and e.get('partial_answer_sha256')==sha}
    ready = []
    for ref, task in tasks.items():
        if ref not in decisions or task['packet_sha256'] in saved:
            continue
        answer = decisions[ref]
        if not isinstance(answer,dict) or answer.get('decision')!='verify':
            raise ValueError('Use individual review for correction or uncertainty: '+ref)
        receipt = compile_card(task,prepare_card(conn,task,config),answer)
        if 'results' in receipt:
            release.checked_batch(task,receipt)
            receipt = dict(_reviewer=receipt['reviewer'],_verified=receipt['results'])
        ready.append((task,receipt))
    if previous is not None and not ready:
        return
    version = conn.execute('PRAGMA data_version').fetchone()[0]
    selected = []
    w.inspect_locked(conn,config,selection=selected)
    if previous is None:
        if selected!=[tasks['V1']]:
            raise ValueError('First verification task changed; request checked next')
        w.record(conn,config,request)
    elif (len(selected)!=1 or selected[0]['kind']!='publication_verification'
          or selected[0]['inputs']['build_identity']!=tasks['V1']['inputs']['build_identity']
          or selected[0]['inputs']['policy']!=tasks['V1']['inputs']['policy']):
        raise ValueError('Verification candidate changed since the saved answer')
    for task, receipt in ready:
        if conn.execute('PRAGMA data_version').fetchone()[0]!=version:
            raise ValueError('Publication evidence changed during verification')
        save_verified_items(conn,config,task,receipt,answer_sha256=sha)
