"""Source-bound report assembly. Editorial decisions remain explicit receipts."""
from __future__ import annotations
import copy
from datetime import date
import html
import json
from pathlib import Path

from flwu import history as h, publication as pub, publication_acceptance as pa, publication_pending as pp
from flwu.evidence_binding import AcquisitionIndex
from flwu.research import validate_person_identity
from flwu import workflow as w


def requirements(conn, config):
    seq = conn.execute('SELECT coalesce(max(seq),0) FROM captures').fetchone()[0]
    row = {'stream':config['registry']['stream'], 'seq':seq}
    return pa.requirements(conn, row, include_findings=True)


def mapping_template(identity, requirement):
    f = requirement['finding']; facts = f['facts']
    candidate = None
    if f['kind']=='opinion':
        candidate = dict(id=f['key'], title=facts.get('title') or facts.get('case_number') or '',
                         section='case_law', summary=facts['summary'], holding=facts['holding'],
                         disposition=facts['disposition'], authors=facts['authors'],
                         publication_date=facts.get('published_date'), effective_date=None,
                         legal_status=facts.get('status','unknown'))
    elif f['kind']=='candidate':
        candidate = {k:v for k,v in facts.items() if k not in ('citations','citation','decision')}
    return dict(finding_id=identity, version=requirement['version'], decision='', reason='',
                citations=copy.deepcopy(f['citations']), candidate=candidate,
                inventories=[], personnel=[], removals=[])


def coverage_tasks(conn, config, queue):
    # Available unread sources are handled by the source/opinion stages, never
    # offered an easy failure/exclusion receipt here.
    pending = pp.pending(queue)
    _, deferred = pp.authorized_deferrals(conn, h.sha(config), config['registry']['stream'], queue)
    for identity, item in sorted(pending.items()):
        if identity in deferred or (identity.startswith(('source:','opinion:')) and not item['unavailable']):
            continue
        inputs = dict(task=item['task'], unavailable=item['unavailable'])
        if identity.startswith('unregistered_source:'):
            url = item['task']['url']
            # A URL-only identity must not hide changed evidence behind an older
            # completed coverage receipt. Bind the packet to its current proof.
            inputs.update(reviewed_supplement=queue.get('reviewed_supplements', {}).get(url),
                          source_evidence=queue.get('unregistered_source_evidence', {}).get(url))
        yield w.packet(config, 'coverage_review', identity, inputs,
                       dict(task_id=identity, decision='',reason='',citations=[]),
                       'Describe this exact failure or supported scope exclusion. A missing source cannot '
                       'be called no-change. Available evidence requires quoted support. Resolve material '
                       'effective-date questions rather than excluding them to clear the queue.',
                       checks=('Every pending acquisition task reconciled against saved queue',))


def tasks(conn, config, queue, *, directory_values=None, directory_hashes=None):
    from flwu import directory_reuse

    if directory_hashes is None:directory_hashes={}
    yield from coverage_tasks(conn, config, queue)
    done=w.accepted(conn,config,task_kinds=('publication_mapping',))
    for identity, requirement in sorted(requirements(conn, config).items()):
        requirement['reporting_window']=queue['bounds']
        task=w.packet(config, 'publication_mapping', identity, requirement,
                       mapping_template(identity, requirement),
                       'Choose include, include_directory, or exclude for this finding and reporting period. '
                       'Preserve the accepted opinion summary. Include needs an explicit section and candidate; '
                       'include_directory retains the exact personnel facts. Exclude needs a substantive cited '
                       'reason. Optional inventories/personnel are complete source-bound roster projections; '
                       'never infer removals or create a person from a role heading.',
                       checks=('Exact finding version and acquired citations', 'Named roster/person reconciliation before acceptance'))
        finding=requirement['finding'];facts=finding['facts']
        if (finding['kind'] in ('judge','clerk') and task['packet_sha256'] not in done
                and not facts.get('counties') and not facts.get('court_ids')):
            if directory_values is None:directory_values=directory_reuse.supplements(conn,config)
            task=directory_reuse.bind(config,task,done,
                directory_reuse.basis(finding,directory_values,hashes=directory_hashes))
        yield task


def validate_pending_one(conn, config, queue, receipt, *, index=None):
    expected = pp.pending(queue)
    key = receipt.get('task_id')
    if key not in expected:
        raise ValueError('Unknown pending task')
    # Reuse the same validator with an exact one-task view; no other disposition
    # is auto-filled or treated as reviewed.
    return pp.validate_disposition(expected, receipt,
                                   index if index is not None else AcquisitionIndex(conn, config['registry']['stream']),
                                   queue=queue)


def validate_records(conn, config, records, *, index=None):
    if not records:return
    index = index if index is not None else AcquisitionIndex(conn, config['registry']['stream'])
    for record in records:
        if set(record) != {'key','kind','facts','citations'} or not record['citations']:
            raise ValueError('Projection requires key, kind, complete facts and citations')
        if record['kind'] not in ('judge','clerk','source_inventory'):
            raise ValueError('Unsupported directory projection kind')
        for ref in record['citations']:
            index.validate(ref)
            # Inventory acquisitions describe collected sources. Each named
            # entity still needs its own quoted, acquisition-bound identity.
            if record['kind'] != 'source_inventory' and not ref.get('quote'):
                raise ValueError('Projection requires quoted evidence')
        facts = record['facts']
        index.validate_tree(facts)
        if record['kind']=='source_inventory':
            if not isinstance(facts.get('entities'),list):
                raise ValueError('Inventory requires explicit named entities')
            for entity in facts['entities']:
                validate_person_identity(entity);index.validate(entity['citation'])
                if entity.get('type') not in ('judge','clerk') or not isinstance(entity.get('counties'),list):
                    raise ValueError('Roster requires explicit role and county membership')
        else:
            if not record['key'].startswith('person-') or not facts.get('name'):
                raise ValueError('Person requires stable person- ID and name')
            # Use the existing roster validator's case/whitespace policy. Source
            # quotations remain exact; display casing is not a new identity.
            name = ' '.join(facts['name'].split()).casefold()
            identity_citation = next((c for c in record['citations']
                                      if name in ' '.join(c['quote'].split()).casefold()), None)
            if identity_citation is None:
                raise ValueError('Person name is not supported by cited identity evidence')
            validate_person_identity(dict(name=facts['name'],citation=identity_citation))


def validate_decision(conn, config, task, receipt, *, index=None, directory_values=None, directory_hashes=None):
    if task['kind']=='coverage_review':
        proof = validate_pending_one(conn,config,w.latest_queue(conn,config),receipt,index=index)
        result = {'validated':'pending_disposition'}
        if proof:result['reviewed_supplement'] = proof
        return result
    if task['kind']!='publication_mapping':
        raise ValueError('Unknown workflow decision kind')
    if set(receipt)!=set(task['receipt_template']):
        raise ValueError('Use the exact publication mapping template')
    req = task['inputs']; f = req['finding']
    if req.get('directory_reuse'):
        from flwu import directory_reuse
        directory_reuse.verify(conn,config,task,values=directory_values,hashes=directory_hashes)
    if receipt['finding_id']!=task['identity'] or receipt['version']!=req['version']:
        raise ValueError('Stale publication finding/version')
    if not isinstance(receipt['reason'],str) or not receipt['reason'].strip():
        raise ValueError('Publication decision needs a substantive reason')
    ix=index if index is not None else AcquisitionIndex(conn,config['registry']['stream'])
    if not isinstance(receipt['citations'],list) or not receipt['citations']:
        raise ValueError('Publication decision needs acquired quoted evidence')
    for cite in receipt['citations']:
        ix.validate(cite)
        if not cite.get('quote'):
            raise ValueError('Publication decision requires quotations')
    if not any(c['sha256']==req['sha256'] for c in receipt['citations']):
        raise ValueError('Decision must cite this finding source')
    if receipt['decision']=='include':
        candidate=receipt['candidate']
        if not isinstance(candidate,dict) or candidate.get('section') not in pub.KEYS or not candidate.get('title') or not candidate.get('summary'):
            raise ValueError('Included candidate needs title, summary and section')
        from flwu.editorial import validate_change
        validate_change(candidate,receipt['citations'])
        window = req.get('reporting_window') or config
        if window.get('start') and window.get('end'):
            pub.period_item_dates(candidate, window['start'], window['end'])
        if req['summary'] and req['summary'] not in candidate['summary']:
            raise ValueError('Retain the accepted opinion summary')
        if f['kind']=='opinion' and any(candidate.get(k)!=f['facts'][k] for k in ('holding','disposition','authors')):
            raise ValueError('Opinion fields must match the accepted review; use opinion-revise for corrections')
        pub.candidate_summary(candidate,candidate['section'])
    elif receipt['decision']=='include_directory':
        if f['kind'] not in ('judge','clerk') or receipt['candidate'] is not None:
            raise ValueError('Directory inclusion requires an existing personnel finding and no news candidate')
    elif receipt['decision']=='exclude':
        if receipt['candidate'] is not None:
            raise ValueError('Excluded finding cannot contain a news candidate')
    else:
        raise ValueError('Choose include, include_directory or exclude')
    if not isinstance(receipt['inventories'],list) or not isinstance(receipt['personnel'],list):
        raise ValueError('Inventories and personnel must be explicit lists')
    validate_records(conn,config,receipt['inventories']+receipt['personnel'],index=ix)
    if any(r['kind']!='source_inventory' for r in receipt['inventories']) or any(r['kind'] not in ('judge','clerk') for r in receipt['personnel']):
        raise ValueError('Projection records are in the wrong collection')
    if not isinstance(receipt['removals'],list):raise ValueError('Removals must be explicit cited decisions')
    for removal in receipt['removals']:
        if set(removal)!={'person_id','reason','citations'} or not removal['reason'].strip() or not removal['citations']:
            raise ValueError('Person removal requires stable ID, reason and citations')
        for cite in removal['citations']:
            ix.validate(cite)
            if not cite.get('quote'):raise ValueError('Removal needs quoted evidence')
    return {'validated':'publication_mapping','version':req['version']}


def decisions(conn, config, queue, *, index=None):
    from flwu import directory_reuse

    _, deferred = pp.authorized_deferrals(conn, h.sha(config), config['registry']['stream'], queue)
    done=w.accepted(conn,config,task_kinds=('publication_mapping','coverage_review'));mapped=[];pending=list(deferred.values())
    index = index if index is not None else AcquisitionIndex(conn, config['registry']['stream'])
    directory_values = directory_reuse.supplements(conn, config)
    directory_hashes = {}
    for task in tasks(conn,config,queue,directory_values=directory_values,directory_hashes=directory_hashes):
        event=done.get(task['packet_sha256'])
        if event is None:
            raise ValueError('Unfinished workflow task: '+task['kind']+' '+task['identity'])
        validate_decision(conn,config,task,event['receipt'],index=index,
                          directory_values=directory_values,directory_hashes=directory_hashes)
        (pending if task['kind']=='coverage_review' else mapped).append(event['receipt'])
    pp.validate(queue,pending,index,deferred=deferred)
    return mapped,pending


def reuse_coverage(conn, config, queue):
    """Record machine coverage proofs and migrate unchanged failure receipts.

    This creates no legal review/finding and never advances the report baseline.
    Every migrated receipt is validated again under the current contract.
    """
    done = w.accepted(conn, config, task_kinds=('coverage_review',))
    prior = {e['task']['identity']: e for e in done.values()
             if e['task']['kind'] == 'coverage_review'}
    index = AcquisitionIndex(conn, config['registry']['stream'])
    count = 0
    for task in coverage_tasks(conn, config, queue):
        if task['packet_sha256'] in done:
            completed = done[task['packet_sha256']]
            if completed.get('reuse', {}).get('policy') in ('reviewed_supplement','unchanged_failure_receipt'):
                w.materialize(config, task)
                w.write(w.projection_folder(config, 'accepted')/(task['packet_sha256']+'.json'), completed, immutable=True)
            continue
        old = prior.get(task['identity'])
        proof = None
        if task['identity'].startswith('unregistered_source:'):
            proof = index.reviewed_supplement(queue, task['inputs']['task']['url'])
        if proof:
            receipt = dict(task['receipt_template'], decision='reviewed_supplement',
                           reason='Code verified current exact-source evidence against its completed review; the prior interpretation and its scope are retained.')
            policy = 'reviewed_supplement'
        elif (old and old['receipt']['decision'] == 'unavailable'
              and old['task']['inputs'] == task['inputs']):
            receipt = copy.deepcopy(old['receipt'])
            policy = 'unchanged_failure_receipt'
        else:
            continue
        checked = pp.validate_disposition(pp.pending(queue), receipt, index, queue=queue)
        validation = {'validated':'pending_disposition'}
        if checked:validation['reviewed_supplement'] = checked
        event = dict(kind='decision', packet_sha256=task['packet_sha256'], task=task,
                     receipt=receipt, validation=validation, reuse={'policy':policy})
        if old:event['reuse']['predecessor_decision_sha256'] = h.sha(old)
        w.materialize(config, task)
        w.record(conn, config, event)
        w.write(w.projection_folder(config, 'accepted')/(task['packet_sha256']+'.json'), event, immutable=True)
        count += 1
    return count


def prebaseline_opinion_exclusion(conn, config, queue, task, baseline, index, known):
    """Reuse a completed interpretation; code only applies the reporting boundary.

    Newly discovered or reinterpreted old opinions must still receive a mapping.
    Neither an old publication date nor an equal PDF alone proves eligibility.
    """
    req = task['inputs']; finding = req['finding']; facts = finding['facts']
    identity = facts.get('id')
    if (finding['kind'] != 'opinion' or req['capture_seq'] > baseline['seq']
            or identity not in queue.get('opinion_reviews', {}).get('reused_reviews', [])):
        return None
    published = facts.get('published_date')
    try:
        if date.fromisoformat(published).isoformat() != published or published >= queue['bounds']['start']:
            return None
    except (ValueError, TypeError):
        return None
    try:
        metadata_date = facts.get('metadata', {}).get('disposition_date', {}).get('date', {}).get('date')
    except (AttributeError, TypeError):
        return None
    if not isinstance(metadata_date, str) or metadata_date[:10] != published:
        return None
    saved = conn.execute('SELECT payload FROM captures WHERE seq=? AND stream=?',
                         (req['capture_seq'], config['registry']['stream'])).fetchone()
    review = json.loads(saved['payload']).get('opinion_review', {}) if saved else {}
    current = known.get(identity, {})
    observed = index.source_observations.get(current.get('pdf_url'), {})
    if (review.get('receipt_sha256') != req['version'] or review.get('relevance') != 'relevant'
            or review.get('id') != identity or not observed.get('success')
            or review.get('pdf_sha256') != observed.get('sha256')
            or req['sha256'] != observed.get('sha256')
            or review.get('state_sha256') != current.get('state_sha256')
            or facts.get('state_sha256') != current.get('state_sha256')):
        return None
    signature = h.sha([identity, current['state_sha256'], observed['sha256'],
                       config['registry']['review_protocol']])
    if review.get('signature') != signature:
        return None
    citations = []
    accepted_source = None
    for cite in finding['citations']:
        if not cite.get('quote') or cite.get('sha256') != req['sha256']:
            continue
        try:
            acquired = index.validate(cite)
        except (ValueError, TypeError, KeyError):
            continue  # Legacy incomplete citations never receive guessed metadata.
        citations.append(copy.deepcopy(cite))
        if cite.get('url') == facts.get('pdf_url'):
            accepted_source = acquired
    if not citations:
        return None
    url_changed = facts.get('pdf_url') != current.get('pdf_url')
    if url_changed and accepted_source is None:
        return None  # The old URL must be evidenced, not inferred from equal bytes elsewhere.
    receipt = copy.deepcopy(task['receipt_template'])
    receipt.update(decision='exclude', candidate=None, citations=citations,
        reason='Code retained the completed pre-baseline opinion review: current original and official status signature are unchanged, and the recorded issue date precedes this reporting period. No new merits review or no-change finding is asserted.')
    proof = dict(policy='unchanged_prebaseline_opinion_outside_period',
                 baseline_capture=config['baseline_capture'],
                 review_receipt_sha256=review['receipt_sha256'],
                 opinion_signature=signature,
                 current_acquisition_capture_id=observed['acquisition_capture_id'])
    if url_changed:
        proof.update(policy='unchanged_prebaseline_opinion_url_alias_v1',
                     url_alias=dict(accepted_url=facts['pdf_url'], current_url=current['pdf_url'],
                         sha256=observed['sha256'],
                         accepted_acquisition_capture_id=accepted_source['acquisition_capture_id']))
        receipt['reason'] += ' The current official PDF URL changed; both URL acquisitions bind the same reviewed bytes and unchanged official status. Original citations are preserved.'
    return receipt, proof


def finalized_discovery_exclusion(conn,config,queue,task,baseline,manifest,index):
    """Retain a finalized metadata-only exclusion, never interpret legal changes.

    The exact finding version includes its facts, qualifications and citations.
    Independent source review and effective-date questions must finish first.
    """
    req=task['inputs'];finding=req['finding'];facts=finding['facts']
    if (not task['identity'].startswith('source:')
        or finding['kind'] not in ('statute','court_rule','case_law','administrative_rule')
        or facts.get('discovery_only') is not True or facts.get('publication_ready') is not False
        or facts.get('disposition','exclude')!='exclude'
        or h.sha(finding)!=req['version']
        or req['capture_seq']>baseline['seq']
        or queue['source_reviews']['effective_date_tasks']
        or any(t['reason'] not in ('retrieval_failed','not_fetched') for t in queue['source_reviews']['tasks'])):
        return None
    prior=next((d for d in manifest['dispositions'] if d['finding_id']==task['identity']),None)
    if (not prior or prior['version']!=req['version'] or prior['decision']!='exclude'
        or prior.get('candidate_key') is not None):
        return None
    receipt=copy.deepcopy(task['receipt_template'])
    receipt.update(decision='exclude',candidate=None,citations=copy.deepcopy(prior['citations']),
        reason='Code retained the last finalized exclusion of this exact discovery-only, '
               'non-publication-ready finding. Its evidence, review scope and recorded gaps remain '
               'unchanged; this is not a new source review, no-change conclusion or full-content '
               'coverage claim. Substantive candidates and acquisition failures remain separate.')
    try:
        validate_decision(conn,config,task,receipt,index=index)
    except (ValueError,KeyError,TypeError):
        return None  # Incomplete legacy evidence returns to explicit model review.
    return receipt,dict(policy='unchanged_finalized_discovery_exclusion_v1',
        baseline_capture=config['baseline_capture'],finding_version=req['version'],
        required_source_sha256=req['sha256'],prior_disposition_sha256=h.sha(prior),
        acceptance_sha256=h.sha(manifest))


def reuse_mappings(conn,config,queue):
    """Reuse finalized mappings, discovery exclusions and proven opinion reviews."""
    baseline=config.get('baseline_capture')
    if not baseline:return 0
    if h.invalidation(conn,baseline):return 0
    row=conn.execute('SELECT c.seq,c.payload FROM captures c JOIN finalized_reports f ON f.capture_seq=c.seq WHERE c.capture_id=? AND f.stream=?',
                     (baseline,config['registry']['stream'])).fetchone()
    if row is None:return 0
    payload=json.loads(row['payload'])
    contract=payload.get('workflow_report',{}).get('contract_sha256')
    old={}
    saved_rows = (conn.execute(
        "SELECT json_extract(payload,'$.workflow') FROM captures WHERE stream=? AND seq<? "
        "AND json_extract(payload,'$.workflow.kind')='decision' "
        "AND json_extract(payload,'$.workflow.task.kind')='publication_mapping' ORDER BY seq",
        ('workflow:'+contract,row['seq'])) if contract else ())
    for saved in saved_rows:
        event=json.loads(saved[0])
        old[event['task']['identity']]=event
    acceptance=conn.execute('SELECT manifest,manifest_sha256 FROM publication_acceptances WHERE capture_id=? ORDER BY accepted_at DESC LIMIT 1',
                            (baseline,)).fetchone()
    manifest=json.loads(acceptance['manifest']) if acceptance else None
    if manifest is not None and (h.sha(manifest)!=acceptance['manifest_sha256'] or manifest['capture_id']!=baseline):
        raise ValueError('Baseline acceptance checksum or capture mismatch')
    done=w.accepted(conn,config,task_kinds=('publication_mapping',));count=0
    index = None; known = None
    for task in tasks(conn,config,queue):
        if task['kind']!='publication_mapping':continue
        if task['packet_sha256'] in done:
            completed=done[task['packet_sha256']]
            if completed.get('reuse',{}).get('policy')=='unchanged_finalized_discovery_exclusion_v1':
                # Recover a receipt projection after interruption following the
                # database commit; never append a duplicate interpretation.
                w.materialize(config,task)
                w.write(w.projection_folder(config,'accepted')/(task['packet_sha256']+'.json'),completed,immutable=True)
            continue
        prior=old.get(task['identity'])
        if (manifest is not None and not (prior and any(prior['receipt'][k] for k in ('personnel','inventories','removals')))
            and task['inputs']['finding']['facts'].get('discovery_only') is True):
            if index is None:index=AcquisitionIndex(conn,config['registry']['stream'])
            scoped=finalized_discovery_exclusion(conn,config,queue,task,row,manifest,index)
            if scoped:
                receipt,proof=scoped
                event=dict(kind='decision',packet_sha256=task['packet_sha256'],task=task,receipt=receipt,
                           validation={'validated':'publication_mapping_reuse'},reuse=proof)
                w.record(conn,config,event);w.materialize(config,task)
                w.write(w.projection_folder(config,'accepted')/(task['packet_sha256']+'.json'),event,immutable=True)
                count+=1
                continue
        # A legacy baseline may have accepted interpretations but no finalized
        # mapping receipts. Apply only the independently proven date boundary.
        prior_scope_only = (prior and prior['receipt']['decision'] == 'exclude'
            and not any(prior['receipt'][key] for key in ('personnel','inventories','removals'))
            and any(prior['task']['inputs']['reporting_window'][key] != queue['bounds'][key]
                    for key in ('start','end')))
        if (not prior or prior_scope_only) and task['inputs']['finding']['kind'] == 'opinion':
            if index is None:index=AcquisitionIndex(conn,config['registry']['stream'])
            if known is None:
                from flwu import opinion_discovery
                known = opinion_discovery.known(conn, config['registry']['stream'])
            scoped = prebaseline_opinion_exclusion(conn,config,queue,task,row,index,known)
            if scoped:
                receipt, proof = scoped
                if prior:proof['decision_sha256'] = h.sha(prior)
                validate_decision(conn,config,task,receipt,index=index)
                event=dict(kind='decision',packet_sha256=task['packet_sha256'],task=task,receipt=receipt,
                           validation={'validated':'publication_mapping_reuse'},reuse=proof)
                w.record(conn,config,event);w.materialize(config,task)
                w.write(w.projection_folder(config,'accepted')/(task['packet_sha256']+'.json'),event,immutable=True)
                count += 1
                continue
        if not prior:continue
        before=prior['task']['inputs'];after=task['inputs']
        if {k:v for k,v in before.items() if k!='reporting_window'}!={k:v for k,v in after.items() if k!='reporting_window'}:continue
        receipt=copy.deepcopy(prior['receipt'])
        if receipt['removals']:continue  # Departure decisions are never silently replayed.
        same_window=all(before['reporting_window'][k]==queue['bounds'][k] for k in ('start','end'))
        policy='identical_reporting_period'
        if not same_window:
            if receipt['decision']=='include_directory':policy='unchanged_directory_finding'
            elif after['finding']['kind']=='opinion' and (receipt['decision']=='include' or
                    prior.get('reuse',{}).get('policy')=='previously_published_unchanged_opinion'):
                published=after['finding']['facts'].get('published_date')
                if not published or published>=queue['bounds']['start']:continue
                receipt.update(decision='exclude',candidate=None,
                               reason='Unchanged opinion already included in the last finalized report; its publication date precedes this reporting period.')
                policy='previously_published_unchanged_opinion'
            else:continue
        if index is None:index=AcquisitionIndex(conn,config['registry']['stream'])
        validate_decision(conn,config,task,receipt,index=index)
        event=dict(kind='decision',packet_sha256=task['packet_sha256'],task=task,receipt=receipt,
                   validation={'validated':'publication_mapping_reuse'},
                   reuse=dict(baseline_capture=baseline,decision_sha256=h.sha(prior),policy=policy))
        w.record(conn,config,event)
        w.materialize(config,task)
        w.write(w.projection_folder(config, 'accepted')/(task['packet_sha256']+'.json'),event,immutable=True)
        count+=1
    return count


def restore_directory_link_evidence(person, baseline):
    """Keep an unchanged reviewed link bound to its pinned baseline citation."""
    if not baseline or (baseline['kind'], baseline['facts'].get('name')) != (
            person['kind'], person['facts'].get('name')):
        return person
    links = person['facts'].get('public_links', {})
    baseline_links = baseline['facts'].get('public_links', {})
    if not isinstance(links, dict):
        return person
    restored = {}
    citations = list(person['citations'])
    for role, link in links.items():
        if not isinstance(link, dict) or not link.get('quote') or not link.get('url'):
            continue
        if any(c['url'] == link['url'] and c.get('quote') == link['quote'] for c in citations):
            continue
        previous = baseline_links.get(role)
        if not previous or previous['url'] != link['url'] or not previous.get('quote'):
            continue
        citation = next((c for c in baseline['citations']
                         if c['url'] == previous['url'] and c.get('quote') == previous['quote']), None)
        if citation is not None:
            restored[role] = previous
            if citation not in citations:
                citations.append(citation)
    if not restored:
        return person
    return dict(person, facts=dict(person['facts'], public_links={**links, **restored}),
                citations=citations)


def assemble(conn, config, queue):
    from flwu.review_batch import require_drained
    from flwu import source_review_batch
    require_drained(config)
    source_review_batch.require_drained(config)
    if w.source_correction(conn,config,queue) is not None:
        raise ValueError('Finish source_review_correction before preparing or publishing the current report')
    # Reuse only within this read-only pass; the next command builds a fresh
    # acquisition index, and every reference still verifies its saved blobs.
    index = AcquisitionIndex(conn, config['registry']['stream'])
    mapped,pending=decisions(conn,config,queue,index=index)
    latest=(conn.execute('SELECT * FROM captures WHERE capture_id=?',(config['baseline_capture'],)).fetchone()
            if config['baseline_capture'] else None)
    base=json.loads(latest['payload']) if latest else {'findings':[]}
    records={f['key']:copy.deepcopy(f) for f in base['findings'] if f['kind'] in ('judge','clerk','source_inventory')}
    if latest:
        saved=conn.execute('SELECT manifest,manifest_sha256 FROM publication_acceptances WHERE capture_id=? ORDER BY accepted_at DESC LIMIT 1',(latest['capture_id'],)).fetchone()
        if saved:
            manifest=json.loads(saved['manifest'])
            if h.sha(manifest)!=saved['manifest_sha256']:raise ValueError('Baseline acceptance checksum mismatch')
            for roster in manifest['rosters']:
                if roster['inventory_key'] in records:
                    records[roster['inventory_key']]['facts']['entities']=copy.deepcopy(roster['people'])
    req=requirements(conn,config);dispositions=[];new={}
    restored_link_evidence={}
    for receipt in mapped:
        f=req[receipt['finding_id']]['finding'];key=None
        if receipt['decision']=='include':
            key='candidate-'+h.sha(receipt['finding_id'])[:24]
            facts=dict(receipt['candidate'],decision='include')
            records[key]=dict(key=key,kind='candidate',facts=facts,citations=receipt['citations'])
        elif receipt['decision']=='include_directory':
            key=f['key'] if f['key'].startswith('person-') else 'person-'+f['key']
            person=dict(f,key=key)
            new[key]=restore_directory_link_evidence(person,records.get(key))
            if new[key] is not person:
                restored_link_evidence[key]=h.sha(new[key])
        for r in receipt['inventories']+receipt['personnel']:
            if r['key'] in new and new[r['key']]!=r:
                raise ValueError('Conflicting projections for stable identity: '+r['key'])
            new[r['key']]=r
        dispositions.append(dict(finding_id=receipt['finding_id'],version=receipt['version'],decision=receipt['decision'],
                                 candidate_key=key,reason=receipt['reason'],citations=receipt['citations']))
    records.update(new)
    removed = set()
    directories = None
    for receipt in mapped:
        for removal in receipt['removals']:
            person_id = removal['person_id']
            if person_id in removed:
                raise ValueError('Duplicate directory removal for ' + person_id)
            removed.add(person_id)
            old=records.get(person_id)
            if old is None:
                from flwu import directory_reuse
                from flwu.county_directory import identity_aliases
                if directories is None:directories=directory_reuse.supplements(conn,config)
                names = {p['name'] for value in directories.values() for p in value['people']
                         if person_id == p['id'] or person_id in identity_aliases(p)}
            else:
                names = {old['facts']['name']} if old['kind'] in ('judge','clerk') else set()
            if len(names) != 1:
                raise ValueError('Removal must identify an existing person')
            if next(iter(names)) not in ' '.join(c['quote'] for c in removal['citations']):
                raise ValueError('Removal evidence must identify the actual person')
            if old is None:
                continue  # The bound directory-removal step owns this directory-only record.
            del records[person_id]
            # Membership transfer is mechanical after the named departure was
            # explicitly reviewed. Never leave an orphaned roster identity.
            identity=person_id.removeprefix('person-')
            for inventory in records.values():
                if inventory['kind']=='source_inventory':
                    inventory['facts']['entities']=[e for e in inventory['facts'].get('entities',[]) if e['id']!=identity]
    validate_records(conn,config,[r for r in records.values() if r['kind']!='candidate'],index=index)
    # Reconcile people immediately, not only at the final acceptance boundary.
    roster={}
    for r in records.values():
        if r['kind']=='source_inventory':
            for e in r['facts'].get('entities',[]):
                key='person-'+e['id'];identity=(e['name'],e['type'])
                if key in roster and roster[key]!=identity:
                    raise ValueError('Conflicting named roster identity')
                roster[key]=identity
    people={r['key']:(r['facts'].get('name'),r['kind']) for r in records.values() if r['kind'] in ('judge','clerk')}
    if people!=roster:
        raise ValueError('Complete the explicit roster/person projections; no inferred removals or unrostered people')
    inputs=dict(queue=queue,mappings=mapped,pending=pending,baseline=latest['capture_id'] if latest else None)
    if restored_link_evidence:
        inputs['restored_directory_link_evidence']=restored_link_evidence
    fingerprint=h.sha(inputs)
    return records,dispositions,pending,fingerprint


def render(records, queue):
    esc=lambda value:html.escape(str(value),quote=True)
    parts=['<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Florida Litigator review</title><style>body{font:16px system-ui;max-width:76ch;margin:2rem auto;padding:0 1rem;overflow-wrap:anywhere}article{margin:2rem 0}a{color:#245984}</style><main><h1>The Florida Litigator</h1>',
           '<p>'+esc(queue['bounds']['start'])+' – '+esc(queue['bounds']['end'])+'</p>']
    for section,label in pub.SECTIONS:
        parts.append('<section><h2>'+esc(label)+'</h2>')
        items=[r for r in records.values() if r['kind']=='candidate' and r['facts']['section']==section]
        for r in sorted(items,key=lambda r:r['key']):
            f=r['facts'];parts.append('<article><h3>'+esc(f['title'])+'</h3>')
            for line in pub.candidate_summary(f,section).split('\n'):
                if line:parts.append('<p>'+esc(line)+'</p>')
            parts.append('<p><strong>Source:</strong> '+'; '.join('<a href="'+esc(pub.safe_url(c['url']))+'">Official source</a>' for c in r['citations'])+'</p></article>')
        parts.append('</section>')
    parts.append('<section><h2>Personnel review</h2>')
    for r in sorted(records.values(),key=lambda r:r['key']):
        if r['kind'] in ('judge','clerk'):
            parts.append('<article><h3>'+esc(r['facts']['name'])+'</h3><pre>'+esc(json.dumps(r['facts'],ensure_ascii=False,indent=2))+'</pre></article>')
    parts.append('</section></main></html>')
    return ''.join(parts).encode()


def prepare(run_dir, *, repair=False):
    config=w.load(run_dir)
    with w.locked(config),h.database(config['database']) as conn:
        queue=w.latest_queue(conn,config,refresh=True)
        if queue is None:raise ValueError('Finish acquisition first')
        records,dispositions,pending,fingerprint=assemble(conn,config,queue)
        folder=Path(config['run_dir'])/'workflow'/'reports'/fingerprint
        previous=next((e for e in reversed(w.events(conn,config,kinds=('report_prepared',))) if e['fingerprint']==fingerprint),None)
        if repair:w.preserve_attempt(conn,config,folder)
        report=render(records,queue)
        contract=dict(window_start=queue['bounds']['start'],window_end=queue['bounds']['end'],tasks=[])
        # A verified assembly check is not a claim that every source was retrieved.
        payload=dict(status='ready_for_review',contract=contract,drafts=[],findings=sorted(records.values(),key=lambda r:r['key']),
                     checks=[dict(id='validated-workflow-assembly',status='verified',checked_at=queue_timestamp(conn,config),hashes=[h.sha(report)])],
                     workflow_report=dict(contract_sha256=h.sha(config),fingerprint=fingerprint,acquisition_complete=queue['acquisition_complete'],coverage_dispositions=pending))
        authorization, deferred = pp.authorized_deferrals(conn, h.sha(config), config['registry']['stream'], queue)
        if deferred:
            payload['workflow_report']['deferral_sha256'] = authorization
        if w.review_protocol(conn, config) >= 2:
            payload['workflow_report']['verification_protocol'] = 2
        if deferred or w.review_protocol(conn, config) >= 2:
            payload['workflow_report']['open_acquisition_gaps'] = pp.open_gaps(queue, pending)
        cap=h.record(conn,stream=config['registry']['stream'],mode='manual_research',scope=gate_scope(conn,config),
                     run_id='workflow-report:'+h.sha(config)+':'+fingerprint,payload=payload,artifacts={h.sha(report):report})
        folder.mkdir(parents=True,exist_ok=True)
        path=folder/'report.html'
        if path.exists() and path.read_bytes()!=report:raise ValueError('Saved report bytes changed')
        w.write_bytes(path, report, immutable=True)
        manifest=pa.template(conn,cap['capture_id'],path);manifest['dispositions']=dispositions;manifest['pending']=pending
        # Restore exact roster citations, not metadata invented from names.
        inventories={r['key']:r for r in records.values() if r['kind']=='source_inventory'}
        for roster in manifest['rosters']:
            roster['people']=copy.deepcopy(inventories.get(roster['inventory_key'],{}).get('facts',{}).get('entities',[]))
        w.write(folder/'acceptance-template.json',manifest,immutable=True)
        output=pub.export_capture(config['database'],cap['capture_id'],folder/'archive',preview=True)
        result=dict(kind='report_prepared',fingerprint=fingerprint,capture_id=cap['capture_id'],capture_seq=cap['seq'],
                    report=str(path),report_sha256=h.sha(report),acceptance_template=str(folder/'acceptance-template.json'),
                    acceptance_template_sha256=h.sha((folder/'acceptance-template.json').read_bytes()),
                    public_preview=str(output),public_preview_sha256=h.sha(Path(output).read_bytes()))
        result['projection_hashes']=w.projection_hashes([path,folder/'acceptance-template.json',output])
        if previous and any(result[k]!=previous[k] for k in ('report_sha256','acceptance_template_sha256','public_preview_sha256')):
            raise ValueError('Regenerated report differs from the recorded hashes; review required before continuing')
        w.record(conn,config,result);w.write(Path(config['run_dir'])/'workflow'/'report.json',result)
        return result


def gate_scope(conn,config):
    return json.loads(conn.execute('SELECT scope FROM streams WHERE stream=?',(config['registry']['stream'],)).fetchone()[0])


def queue_timestamp(conn,config):
    # Stable actual acquisition checkpoint time, not the wall clock of each replay.
    target=__import__('flwu.opinion_discovery',fromlist=['stream_for']).stream_for(config['registry']['stream'])[0]
    for r in conn.execute('SELECT recorded_at,payload FROM captures WHERE stream=? ORDER BY seq DESC',(target,)):
        e=json.loads(r['payload']).get('opinion_discovery',{})
        if e.get('run_id')==config['run_id'] and e.get('checkpoint')=='update-result':return r['recorded_at']
    raise ValueError('Missing acquisition checkpoint')


def state(conn,config,queue,*,emit=False):
    records,dispositions,pending,fingerprint=assemble(conn,config,queue)
    prepared=next((e for e in reversed(w.events(conn,config,kinds=('report_prepared',))) if e['fingerprint']==fingerprint),None)
    if prepared is None:
        return dict(phase='prepare_report',complete=False,command=w.command(config,'prepare-report','--run-dir',config['run_dir']))
    from flwu.workflow_directory import state as directory_state
    return directory_state(conn,config,queue,prepared,emit=emit)
