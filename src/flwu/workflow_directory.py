"""Reviewable current-directory deltas; never write public files during preview."""
from __future__ import annotations
import copy
import json
from pathlib import Path
import re

from flwu import history as h, workflow as w, county_directory as cd, publication as pub
from flwu.directory_display import format_contacts, load_formats
from flwu.evidence_binding import AcquisitionIndex

DIRECTORY_TASKS = ('directory_review','directory_removal')

def inputs(config, prepared):
    w.verify_projections(prepared)
    for key in ('report','public_preview','acceptance_template'):
        if h.sha(Path(prepared[key]).read_bytes())!=prepared[key+'_sha256']:
            raise ValueError('Prepared artifact changed: '+key)
    issue=w.read(prepared['public_preview'])
    supplements={path:w.read(path) for path in config['directories']}
    # A successful integration replaces configured public supplements. Keep
    # using the reviewed before-state for this run's reproducible projection;
    # only the exact installed after-bytes qualify, never arbitrary later edits.
    with h.database(config['database']) as conn:
        intent=next((e for e in reversed(w.events(conn,config,kinds=('integration_intent',)))),None)
    if intent:
        for item in intent['files']:
            path=item['destination']
            if path in supplements and path in intent.get('directory_inputs',{}):
                if h.sha(Path(path).read_bytes())==item['sha256']:
                    supplements[path]=intent['directory_inputs'][path]
    for value in supplements.values():cd.validate_supplement(value)
    return issue,supplements


def scope_matches(person, supplement):
    if supplement['schema_version']==2:
        return supplement['court_scope'] in person.get('court_ids',[])
    return supplement['county'] in person['counties']


def export_contact_row(row, person_id):
    """Display-only kinds are ordinary directory rows; unknown kinds are errors."""
    if row.get('type') in ('phone','email','name'):
        del row['type']
    elif 'type' in row and row['type'] not in ('address','note'):
        raise ValueError('Unsupported directory contact type for '+person_id+' / '+row['label'])
    if row.get('href'):cd.validate_contact_href(row['href'])
    return row


def contacts(person):
    result=format_contacts(person,load_formats())
    for side in result.values():
        for row in side:
            export_contact_row(row,person['id'])
            row['lines']=[line for value in row['lines'] for line in value.splitlines() if line.strip()]
            row['fact_path']='reviewed_person_details'
            row['label']=re.sub(r'^(?:Chambers|Office|Guide|Profile|Directory)\s+','',row['label']).capitalize()
            if row['label']=='Assignment':row['type']='note'
    return result


def contact_replacements(person_id):
    """Exact, person-specific presentation changes; bound into the review packet."""
    rules=copy.deepcopy(load_formats().get('contact_replacements', {}).get(person_id, []))
    for rule in rules:
        for row in rule['after']:export_contact_row(row,person_id)
    return rules


def reviewed_role(facts):
    """Preserve either supported source schema; conflicting titles need review."""
    top=facts.get('role')
    field=facts.get('fields',{}).get('role',{})
    structured=field.get('value') if field.get('status')=='verified' else None
    if top and structured and str(top).strip().casefold()!=str(structured).strip().casefold():
        raise ValueError('Conflicting reviewed directory roles require review')
    return top or structured


def new_person_role(person, source_role):
    if not source_role:
        return 'Clerk' if person['kind']=='clerk' else 'Judge'
    roles={role.casefold():role for role in cd.ROLES}
    roles.update(cd.PERSON_ROLES)
    role=roles.get(str(source_role).strip().casefold())
    if role is None:
        raise ValueError('Unsupported explicit directory role: '+str(source_role))
    return role


def same_person_display(old, person, proposal, replacements):
    """Ignore only the internal contact provenance path, never reader-facing data."""
    from flwu.directory_reuse import name_key
    def visible(contacts):
        return {side:[{k:v for k,v in row.items() if k!='fact_path'} for row in rows]
                for side,rows in contacts.items()}
    return (name_key(old['name'])==name_key(person['name']) and all(
        not person.get(key) or old.get(key)==person[key] for key in ('profile_url','procedure_url'))
        and visible(old['contacts'])==visible(merge_contacts(old['contacts'],proposal,replacements)))


def merge_contacts(old, proposed, replacements=()):
    """Replace reviewed data categories; preserve fields absent from this source.

    A partial current profile is not evidence that an older address or assistant
    disappeared. Explicit contradictions stay in evidence and in the review packet.
    """
    result=copy.deepcopy(old)
    def rendered(row):
        # Provenance paths can differ between projections of the same display.
        return {key:value for key,value in row.items() if key!='fact_path'}
    for rule in replacements:
        if (set(rule)!={'side','before','after','reason'} or rule['side'] not in ('office','assistant')
            or not isinstance(rule['reason'],str) or not rule['reason'].strip()
            or not isinstance(rule['before'],list) or not rule['before']
            or not isinstance(rule['after'],list) or not rule['after']):
            raise ValueError('Contact replacement needs exact before/after rows, side and review reason')
        side=rule['side']
        # A changed source value or an independently edited old record invalidates
        # this presentation rule. Never infer equivalence from labels or numbers.
        if not all(rendered(row) in [rendered(p) for p in proposed[side]] for row in rule['after']):
            continue
        remaining=list(range(len(result[side])))
        matched=[]
        for row in rule['before']:
            index=next((i for i in remaining if rendered(result[side][i])==rendered(row)),None)
            if index is None:break
            matched.append(index);remaining.remove(index)
        else:
            result[side]=[row for i,row in enumerate(result[side]) if i not in matched]
    for side, rows in proposed.items():
        def label(row):
            return re.sub(r'^(?:judicial )?assistant\s+', '', row['label'].casefold()).strip()
        labels={label(row) for row in rows}
        result[side]=[row for row in result[side] if label(row) not in labels]+copy.deepcopy(rows)
    return result


def current(conn, config, prepared, *, checked_tasks=None):
    projections = [e for e in reversed(w.events(conn,config,kinds=('directories_prepared',)))
                   if e['capture_id']==prepared['capture_id']]
    if not projections:
        return None
    _, supplements = inputs(config, prepared)
    decisions=decision_digest(conn,config,prepared,checked_tasks=checked_tasks)
    input_sha256=h.sha(supplements)
    result=next((e for e in projections if e['input_sha256']==input_sha256
                 and e.get('decision_sha256')==decisions), None)
    if result:w.verify_projections(result)
    return result


def decision_digest(conn,config,prepared, *, checked_tasks=None):
    done=w.accepted(conn,config,task_kinds=DIRECTORY_TASKS)
    if checked_tasks is None:
        checked_tasks=tasks(conn,config,prepared)
    return h.sha({t['packet_sha256']:done.get(t['packet_sha256']) for t in checked_tasks})


def tasks(conn, config, prepared):
    """Leave exact unfinished projections outside the authorized release."""
    deferral = next((e for e in w.events(conn,config,kinds=('directory_publication_deferral',))
                     if e['capture_id']==prepared['capture_id']), None)
    deferred = set(deferral['packets']) if deferral else set()
    for task in all_tasks(conn,config,prepared):
        if task['packet_sha256'] not in deferred:
            yield task


def defer_pending(run_dir, run_id, reason):
    """Bind the current unapproved supplement changes to private follow-up."""
    config=w.load(run_dir)
    if config['mode']!='publish' or config['run_id']!=run_id or not reason or not reason.strip():
        raise ValueError('Directory deferral requires the exact publish run ID and authorization reason')
    with w.locked(config),h.database(config['database']) as conn:
        from flwu.workflow_report import assemble
        queue=w.latest_queue(conn,config,refresh=True)
        _,_,_,fingerprint=assemble(conn,config,queue)
        prepared=next((e for e in reversed(w.events(conn,config,kinds=('report_prepared',)))
                       if e['fingerprint']==fingerprint),None)
        if prepared is None:
            raise ValueError('Prepare the current report before deferring directory changes')
        existing=next((e for e in w.events(conn,config,kinds=('directory_publication_deferral',))
                       if e['capture_id']==prepared['capture_id']),None)
        if existing:
            return dict(capture_id=existing['capture_id'],deferred=len(existing['packets']))
        done=w.accepted(conn,config,task_kinds=DIRECTORY_TASKS)
        pending=[t for t in all_tasks(conn,config,prepared) if t['packet_sha256'] not in done]
        event=dict(kind='directory_publication_deferral',capture_id=prepared['capture_id'],
                   reason=reason.strip(),packets={t['packet_sha256']:t['identity'] for t in pending})
        w.record(conn,config,event)
        return dict(capture_id=event['capture_id'],deferred=len(pending))


def all_tasks(conn,config,prepared):
    from flwu import directory_reuse
    issue,supplements=inputs(config,prepared)
    done=w.accepted(conn,config,task_kinds=DIRECTORY_TASKS)
    captured=json.loads(conn.execute('SELECT payload FROM captures WHERE capture_id=?',(prepared['capture_id'],)).fetchone()[0])
    findings={f['key']:f for f in captured['findings']}
    # Only explicit, source-bound removal decisions can remove existing rows.
    from flwu.workflow_report import decisions
    mappings,_=decisions(conn,config,w.latest_queue(conn,config))
    removals={r['person_id']:r for mapping in mappings for r in mapping['removals']}
    for person_id, removal in removals.items():
        targets=[dict(path=path,id=p['id']) for path,s in supplements.items() for p in s['people']
                 if p['id']==person_id or person_id in cd.identity_aliases(p)]
        if targets:
            yield w.packet(config,'directory_removal',person_id,
                           dict(removal=removal,targets=targets,scopes={t['path']:h.sha(supplements[t['path']]) for t in targets}),
                           dict(person_id=person_id,targets=targets,reviewer='',reason=''),
                           'Confirm the cited departure applies to these exact current directory identities. '
                           'Omission from a partial page is not a departure; all other people remain unchanged.',
                           checks=('Explicit source-bound removal and exact current IDs',))
    for person in issue['directory']:
        scoped={path:s for path,s in supplements.items() if scope_matches(person,s)}
        matches=[];choices=[]
        for path,s in scoped.items():
            for old in s['people']:
                if old['id']==person['id'] or person['id'] in cd.identity_aliases(old):
                    matches.append(dict(path=path,id=old['id']))
                elif cd.identity_candidate(old['name'],person['name']):
                    choices.append(dict(path=path,id=old['id'],name=old['name'],profile_url=old['profile_url']))
        # Only existing covered scopes are projected. Weekly-only appellate
        # records remain in the report directory; no new coverage is invented.
        if not scoped:continue
        proposal=contacts(person)
        replacements=contact_replacements(person['id'])
        source_facts=findings[person['id']]['facts']
        assignment=source_facts.get('assignment') or person['details'].get('Assignment')
        assignment_changed=assignment is not None and any(
            next(p for p in supplements[m['path']]['people'] if p['id']==m['id'])['assignment']!=assignment for m in matches)
        if not assignment_changed and len(matches)==len(scoped) and not choices and all(
            same_person_display(next(p for p in supplements[m['path']]['people'] if p['id']==m['id']),person,proposal,replacements)
            for m in matches):
            continue
        template=dict(person_id=person['id'],targets=matches,reviewer='',reason='',identity_citations=[],assignment_updates=[])
        facts=dict(capture_id=prepared['capture_id'],person=person,proposed_contacts=proposal,
                   source_assignment=assignment,
                   scopes={path:dict(sha256=h.sha(s),county=s.get('county'),court_scope=s.get('court_scope')) for path,s in scoped.items()},
                   exact_matches=matches,possible_matches=choices,
                   current_records=[dict(path=path,person=p) for path,s in scoped.items() for p in s['people']
                                    if p['id'] in {m['id'] for m in matches+choices}])
        aliases=[]
        for match in matches+choices:
            saved=scoped[match['path']]
            old=next(p for p in saved['people'] if p['id']==match['id'])
            expected=cd.identity_aliases(old).get(person['id'],old['name'])
            if (directory_reuse.name_key(expected)!=directory_reuse.name_key(person['name'])
                and saved['review_status']=='reviewed'):
                aliases.append(dict(path=match['path'],id=match['id'],review=copy.deepcopy(saved['review']),
                                    through_capture=copy.deepcopy(saved['through_capture'])))
        if aliases:facts['reviewed_alias_candidates']=aliases
        # Bind a new entry's reviewed role into its task, without changing
        # existing-person task identities or inferring a title from assignments.
        if set(scoped)-{m['path'] for m in matches}:
            role=reviewed_role(source_facts)
            if role:facts['source_role']=role
        if replacements:facts['contact_replacements']=replacements
        task=w.packet(config,'directory_review',person['id'],facts,template,
                       'Review this person only. Exact stable-ID matches are prefilled. For a new person choose '
                       'a covered scope path and id:null; for an existing alias choose its actual ID. '
                       'Preserve distinct county records. Ambiguous matches require cited identity evidence. '
                       'Contact values are projected from validated facts; do not edit the generated proposal. '
                       'Matching contact labels are replaced; absent fields and county assignments are preserved. '
                       'For a supported reassignment, add assignment_updates with path, value, reason and citations; '
                       'each quotation must identify this judge and the new assignment.'+
                       (' Review contact_replacements: only the exact before rows may be removed when '
                        'all after rows occur in the validated proposal. Confirm labels and retained contact values; '
                        'all unmatched rows remain subject to the ordinary category merge.' if replacements else ''),
                       checks=('Source-bound contacts, stable identities and scope', 'Unchanged people preserved'))
        if choices and task['packet_sha256'] not in done:
            task=directory_reuse.bind(config,task,done,directory_reuse.identity_basis(findings[person['id']],scoped))
        yield task


def identity_verification_waiver(conn, config, task, receipt):
    """Apply an explicit user waiver only to its frozen task and receipt."""
    if conn is None:return None
    for event in reversed(w.events(conn,config,kinds=('directory_identity_verification_waiver',))):
        if (event.get('scope')!='alias_name_correspondence_only'
            or event.get('authorized_by')!='user' or not event.get('user_instruction','').strip()):
            continue
        for item in event.get('mappings',[]):
            if (item.get('task_sha256')==h.sha(task) and item.get('receipt_sha256')==h.sha(receipt)
                and item.get('targets')==receipt['targets']):
                return h.sha(event)
    return None


def validate_decision(conn,config,task,receipt):
    from flwu import directory_reuse
    if set(receipt)!=set(task['receipt_template']) or receipt['person_id']!=task['identity']:
        raise ValueError('Use the exact directory-review receipt')
    if not receipt['reviewer'].strip() or not receipt['reason'].strip():
        raise ValueError('Directory projection requires actual review and reason')
    if task['kind']=='directory_removal':
        if receipt['targets']!=task['inputs']['targets']:raise ValueError('Do not change explicit removal targets')
        index=AcquisitionIndex(conn,config['registry']['stream'])
        for cite in task['inputs']['removal']['citations']:index.validate(cite)
        for path,digest in task['inputs']['scopes'].items():
            if h.sha(w.read(path))!=digest:raise ValueError('Directory changed since removal review')
        return {'validated':'directory_removal'}
    data=task['inputs'];person=data['person'];targets=receipt['targets']
    if data.get('directory_reuse'):
        directory_reuse.verify(conn,config,task)
    if not isinstance(targets,list) or not targets:
        raise ValueError('Choose explicit covered directory targets')
    if len({t['path'] for t in targets})!=len(targets) or set(t['path'] for t in targets)!=set(data['scopes']):
        raise ValueError('Each covered county/court scope needs exactly one target')
    # Exact source-bound projections usually supply no additional citations.
    # Index acquisition history only when a new identity/assignment citation
    # actually needs binding; directory hashes and identity checks still run.
    index=None
    def validate_citation(cite):
        nonlocal index
        if index is None:index=AcquisitionIndex(conn,config['registry']['stream'])
        return index.validate(cite)
    for cite in receipt['identity_citations']:validate_citation(cite)
    changes=receipt['assignment_updates']
    if not isinstance(changes,list) or len({change['path'] for change in changes})!=len(changes):
        raise ValueError('Assignment changes require unique explicit scope paths')
    for change in changes:
        if (set(change)!={'path','value','reason','citations'} or change['path'] not in data['scopes']
            or not isinstance(change['value'],str) or not change['value'].strip() or not change['reason'].strip()
            or not change['citations']):raise ValueError('Assignment update needs scope, value, reason and acquired evidence')
        for cite in change['citations']:validate_citation(cite)
        quoted=' '.join(c.get('quote','') for c in change['citations'])
        if person['name'] not in quoted or change['value'] not in quoted:
            raise ValueError('Assignment evidence must quote the named person and assignment')
    identity_waiver=None
    for target in targets:
        if set(target)!={'path','id'}:raise ValueError('Directory target needs path and existing ID or null')
        current=w.read(target['path'])
        if h.sha(current)!=data['scopes'][target['path']]['sha256']:
            raise ValueError('Directory changed since review packet; regenerate')
        old=next((p for p in current['people'] if p['id']==target['id']),None)
        if target['id'] is not None and old is None:raise ValueError('Unknown directory identity')
        exact=target in data['exact_matches']
        expected=cd.identity_aliases(old).get(person['id'],old['name']) if old else None
        if old and (not exact or cd.name_key(expected)!=cd.name_key(person['name'])):
            quoted=' '.join(' '.join(c.get('quote','').split()) for c in receipt['identity_citations']).casefold()
            prior=next((item for item in data.get('reviewed_alias_candidates',[])
                        if item['path']==target['path'] and item['id']==target['id']),None)
            bound=next((item['person'] for item in data.get('current_records',[])
                        if item['path']==target['path'] and item['person']['id']==target['id']),None)
            reviewed_alias=(prior is not None and bound==old and current['review_status']=='reviewed'
                            and prior['review']==current['review'] and prior['through_capture']==current['through_capture']
                            and old['contact_status']=='source_recorded' and cd.identity_candidate(old['name'],person['name'])
                            and ' '.join(person['name'].split()).casefold() in quoted)
            if not reviewed_alias and any(' '.join(name.split()).casefold() not in quoted for name in (old['name'],person['name'])):
                identity_waiver=identity_verification_waiver(conn,config,task,receipt)
                if identity_waiver is None:
                    raise ValueError('Alias mapping requires quoted identity support for both source names')
        if old is None and any(p['id']==person['id'] or person['id'] in cd.identity_aliases(p) or
                               cd.name_key(p['name'])==cd.name_key(person['name'])
                               for p in current['people']):
            raise ValueError('New entry would duplicate an existing identity; reconcile it explicitly')
    result={'validated':'directory_projection','capture_id':data['capture_id']}
    if identity_waiver:
        result.update(identity_verification='waived_by_user',identity_waiver_sha256=identity_waiver)
    return result


def refresh(run_dir, *, repair=False):
    config=w.load(run_dir)
    with w.locked(config),h.database(config['database']) as conn:
        from flwu.workflow_report import assemble
        queue=w.latest_queue(conn,config,refresh=True)
        _,_,_,fingerprint=assemble(conn,config,queue)
        prepared=next((e for e in reversed(w.events(conn,config,kinds=('report_prepared',))) if e['fingerprint']==fingerprint),None)
        if prepared is None:raise ValueError('Prepare the current report first')
        issue,supplements=inputs(config,prepared);done=w.accepted(conn,config,task_kinds=DIRECTORY_TASKS)
        pending=list(tasks(conn,config,prepared))
        missing=[t for t in pending if t['packet_sha256'] not in done]
        if missing:return dict(phase='directory_review',complete=False,**w.materialize(config,missing[0]))
        cap=conn.execute('SELECT * FROM captures WHERE capture_id=?',(prepared['capture_id'],)).fetchone()
        payload=json.loads(cap['payload']);findings={f['key']:f for f in payload['findings']}
        observation=dict(capture_seq=cap['seq'],capture_id=cap['capture_id'],recorded_at=cap['recorded_at'])
        through=dict(seq=cap['seq'],capture_id=cap['capture_id'],recorded_at=cap['recorded_at'],research_status='ready_for_review')
        changed={};audit=[]
        for task in pending:
            receipt=done[task['packet_sha256']]['receipt'];validation=validate_decision(conn,config,task,receipt)
            if task['kind']=='directory_removal':
                for target in receipt['targets']:
                    draft=changed.setdefault(target['path'],copy.deepcopy(supplements[target['path']]))
                    old=next(p for p in draft['people'] if p['id']==target['id'])
                    draft['people'].remove(old)
                    audit.append(dict(path=target['path'],before=old,after=None,decision_sha256=h.sha(receipt)))
                    draft.update(stream=config['registry']['stream'],through_capture=through,review_status='reviewed',
                                 review=dict(reviewed_by=receipt['reviewer'],reviewed_at=decision_time(conn,config,task),attestation=receipt['reason']))
                continue
            person=task['inputs']['person'];finding=findings[person['id']]
            sources=[{k:c[k] for k in ('url','sha256','retrieved_at')} for c in finding['citations']]
            for target in receipt['targets']:
                original=supplements[target['path']];draft=changed.setdefault(target['path'],copy.deepcopy(original))
                old=next((p for p in draft['people'] if p['id']==target['id']),None)
                if old:
                    new=copy.deepcopy(old)
                    if new['id']!=person['id']:
                        new.setdefault('legacy_person_id',person['id'])
                        aliases={item['id']:item for item in new.get('reviewed_aliases',[])}
                        if person['id'] not in aliases or aliases[person['id']]['name']!=person['name']:
                            aliases[person['id']]=dict(id=person['id'],name=person['name'],canonical_name=new['name'],decision_sha256=h.sha(receipt))
                        new['reviewed_aliases']=list(aliases.values())
                else:
                    new=dict(id=person['id'],name=person['name'],kind=new_person_role(person,task['inputs'].get('source_role')),
                             counties=[] if draft['schema_version']==2 else [draft['county']],
                             court_ids=[c for c in person['court_ids'] if c in {court['group_id'] for court in draft['courts']}],assignment=None,
                             profile_url=None,procedure_url=None,dates=None,conflicts=[],contact_notes=[],sources=[])
                new.update(contacts=merge_contacts(old['contacts'],task['inputs']['proposed_contacts'],task['inputs'].get('contact_replacements',())) if old else copy.deepcopy(task['inputs']['proposed_contacts']),source_observation=observation,contact_status='source_recorded')
                new['sources']=list({(c['url'],c['sha256'],c['retrieved_at']):c for c in new['sources']+sources}.values())
                for field in ('profile_url','procedure_url'):
                    if person.get(field):new[field]=person[field]
                # A cross-county person finding does not override independently
                # reviewed county assignments. New entries use the source finding.
                if old is None:new['assignment']=person['details'].get('Assignment')
                assignment=next((item for item in receipt['assignment_updates'] if item['path']==target['path']),None)
                if assignment:
                    new['assignment']=assignment['value']
                    for cite in assignment['citations']:
                        source={k:cite[k] for k in ('url','sha256','retrieved_at')}
                        if source not in new['sources']:new['sources'].append(source)
                if old:draft['people'][draft['people'].index(old)]=new
                else:draft['people'].append(new)
                audit.append(dict(path=target['path'],before=old,after=new,decision_sha256=h.sha(receipt)))
                if validation.get('identity_verification')=='waived_by_user':
                    audit[-1].update(identity_verification='waived_by_user',
                                     identity_waiver_sha256=validation['identity_waiver_sha256'])
                draft.update(stream=config['registry']['stream'],through_capture=through,review_status='reviewed',
                             review=dict(reviewed_by=receipt['reviewer'],reviewed_at=decision_time(conn,config,task),
                                         attestation='Explicit person-by-person review receipts and source-bound projections retained in workflow audit. '+receipt['reason']))
        version=h.sha(dict(capture=cap['capture_id'],audit=audit,inputs={k:h.sha(v) for k,v in supplements.items()}))
        folder=Path(config['run_dir'])/'workflow'/'directories'/version;paths=[]
        if repair:w.preserve_attempt(conn,config,folder)
        for source,value in supplements.items():
            if source in changed:
                value=changed[source];value['content_sha256']=cd.digest({k:v for k,v in value.items() if k!='content_sha256'})
                cd.validate_supplement(value)
            path=folder/(Path(source).parent.name+'-'+Path(source).name)
            w.write(path,value,immutable=True);paths.append(str(path))
        cd.load_supplements(paths)
        w.write(folder/'field-audit.json',audit,immutable=True)
        result=dict(kind='directories_prepared',capture_id=cap['capture_id'],input_sha256=h.sha(supplements),
                    decision_sha256=decision_digest(conn,config,prepared,checked_tasks=pending),
                    directory_paths=paths,audit=str(folder/'field-audit.json'),changed_files=len(changed),changed_people=len(audit))
        result['projection_hashes']=w.projection_hashes(paths+[result['audit']])
        w.record(conn,config,result);w.write(Path(config['run_dir'])/'workflow'/'directories.json',result)
        return result


def decision_time(conn, config, task):
    row = conn.execute(
        "SELECT recorded_at FROM captures WHERE stream=? "
        "AND json_extract(payload,'$.workflow.kind')='decision' "
        "AND json_extract(payload,'$.workflow.packet_sha256')=? ORDER BY seq DESC LIMIT 1",
        (w.stream(config),task['packet_sha256'])).fetchone()
    if row:
        return row['recorded_at']
    raise ValueError('Missing accepted directory review timestamp')


def state(conn,config,queue,prepared,*,emit=False):
    saved=current(conn,config,prepared)
    if saved is None:
        return dict(phase='refresh_directory',complete=False,command=w.command(config,'refresh-directory','--run-dir',config['run_dir']))
    from flwu.workflow_release import state as release_state
    return release_state(conn,config,prepared,saved,emit=emit)
