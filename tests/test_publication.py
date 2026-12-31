"""Archive tests use invented text; they establish mechanics, never legal correctness."""
import copy
import json
import re
from pathlib import Path
import pytest
from flwu.publication import SECTIONS, digest, validate_issue, export_capture
from flwu.site import ASSETS, build_site
from flwu.cli import main
from flwu import history as h

# Exact user-supplied notice; it must appear once, only on the main page.
HOMEPAGE_DISCLAIMER_TEXT = 'The information presented on TheFloridaLitigator.com is provided for informational purposes only. It is not intended as legal advice and does not form an attorney-client or representative relationship. Information presented on the site is aggregated using web search tools, autonomous AI agents, personal research, public databases, and other publically available information, which may or may not be accurate at the time it was collected or published. These systems are updated by people and aggregated using AI tools, both of which may make mistakes. When possible, source links are provided for verification purposes, and users are strongly encouraged to consult the provided sources and their attorney before relying on this information.'


def example_issue(*, synthetic=True, start='2026-01-01', end='2026-01-07', ident='test-one'):
    cite = {'label': 'Test authority · paragraph 1', 'url': 'https://example.org/test', 'quote': 'Invented test text.'}
    issue = {'schema_version': 1, 'id': ident, 'title': 'Test update', 'window_start': start, 'window_end': end,
             'published_at': end+'T12:00:00Z', 'synthetic': synthetic,
             'sections': {key: {'status': 'reviewed', 'items': []} for key, _ in SECTIONS},
             'directory': [{'id': 'person-example', 'name': 'Example Judge', 'kind': 'judge', 'counties': ['Duval'],
                            'details': {'Chambers': '555-0100'}, 'procedures': 'Invented test procedure.',
                            'governing_rules': ['Invented governing rule.'], 'citations': [cite]}],
             'provenance': {'capture_id': 'a'*64, 'report_sha256': 'b'*64, 'review_status': 'finalized'}}
    issue['sections']['case_law']['items'] = [{'id': 'test-case', 'title': 'Example case', 'summary': 'Invented test summary.',
        'publication_date': start, 'effective_date': None, 'legal_status': 'operative', 'citations': [cite]}]
    return seal(issue)


def seal(issue):
    issue['content_sha256'] = digest({k:v for k,v in issue.items() if k != 'content_sha256'})
    return issue


def archive(tmp_path, *issues):
    folder=tmp_path/'archive';folder.mkdir()
    for issue in issues:
        (folder/(issue['id']+'.json')).write_text(json.dumps(issue))
    return folder


def test_deterministic_archive_order_safe_embedding_and_no_private_files(tmp_path):
    old=example_issue();new=example_issue(start='2026-02-01',end='2026-02-07',ident='new')
    new['sections']['case_law']['items'][0]['summary']='</script><script>window.bad=true</script>'
    source=archive(tmp_path, old, seal(new))
    (source/'private.sqlite').write_text('PRIVATE')
    first=build_site(source,tmp_path/'first',preview=True);second=build_site(source,tmp_path/'second',preview=True)
    text=(first/'index.html').read_text()
    payload=next((first/'assets').glob('archive-*.json')).read_text()
    pointer=json.loads((first/'assets/current-archive.json').read_text())
    assert (first/'assets'/pointer['archive']).read_text()==payload
    assert '\\u003c/script>' in payload and 'window.bad=true</script>' not in text
    assert len(text.encode()) < 100_000
    assert payload == next((second/'assets').glob('archive-*.json')).read_text()
    assert payload.index('"id":"new"')<payload.index('"id":"test-one"')
    assert 'PRIVATE' not in text and not (first/'private.sqlite').exists()
    assert (first/'index.html').read_bytes()==(second/'index.html').read_bytes()
    assert (first/'procedures/index.html').read_text().count('../directory.html')==2
    from bs4 import BeautifulSoup
    directory = BeautifulSoup((first/'directory.html').read_text(), 'html.parser')
    homepage = BeautifulSoup(text, 'html.parser')
    assert directory.body['data-page'] == 'directory'
    assert homepage.body['data-page'] == 'updates'
    embedded=json.loads((first/homepage.select_one('#archive-data')['href']).read_text())
    for item in embedded['issues']:validate_issue(item,preview=True)
    assert embedded['directory_contacts']['test-one']['person-example']['office']
    assert directory.select_one('#directory-link')['aria-current'] == 'page'
    assert homepage.select_one('#updates-link')['aria-current'] == 'page'
    assert len(homepage.select('.court-menu .court-links a')) == 38
    assert len(directory.select('.personnel-menu [data-court]')) == 17
    assert directory.select_one('script[src]')['src'].startswith('assets/search.js?v=')
    about = BeautifulSoup((first/'about.html').read_text(), 'html.parser')
    assert about.body['data-page'] == 'about'
    assert about.select_one('#about-link')['aria-current'] == 'page'
    assert not about.select('#period-form, #archive-data')
    assert about.select_one('form[role=search]')['action'] == './'
    for page in (homepage, directory, about):
        assert page.select_one('.site-nav').find_all(recursive=False)[-1]['id'] == 'about-link'
        vector_icon = page.select_one('link[rel="icon"][type="image/svg+xml"]')
        assert vector_icon and (first / vector_icon['href'].split('?')[0]).is_file()
        for size in ('16x16', '32x32'):
            icon = page.select_one(f'link[rel="icon"][sizes="{size}"]')
            assert icon and (first / icon['href'].split('?')[0]).is_file()
        touch = page.select_one('link[rel="apple-touch-icon"]')
        assert touch and (first / touch['href'].split('?')[0]).is_file()
        manifest = page.select_one('link[rel="manifest"]')
        manifest_path = first / manifest['href'].split('?')[0]
        for icon in json.loads(manifest_path.read_text())['icons']:
            assert (manifest_path.parent / icon['src']).is_file()
    # Creator photo: versioned asset, portrait beside the biography, real file on disk.
    photo = about.select_one('.creator-profile img.creator-photo')
    assert photo is not None
    assert re.fullmatch(r'assets/cade-spivey\.jpg\?v=[0-9a-f]{12}', photo['src'])
    assert (first / 'assets' / 'cade-spivey.jpg').is_file()
    assert (first / 'assets' / 'cade-spivey.jpg').read_bytes() == (ASSETS / 'cade-spivey.jpg').read_bytes()
    assert photo['width'] == '800' and photo['height'] == '688'
    assert photo['loading'] == 'lazy'
    assert 'Cade Spivey' in photo['alt']
    about_text = (first / 'about.html').read_text()
    assert 'Cade Spivey is an attorney and a graduate of the United States Naval Academy and Wake Forest University School of Law.' in about_text
    assert about.select_one('a[href="https://www.linkedin.com/in/cade-spivey/"]') is not None
    # Homepage-only disclaimer: exact user text, once, inside the footer, never on the directory page.
    assert text.count(HOMEPAGE_DISCLAIMER_TEXT) == 1
    directory_text = (first / 'directory.html').read_text()
    assert directory_text.count(HOMEPAGE_DISCLAIMER_TEXT) == 0
    assert any(HOMEPAGE_DISCLAIMER_TEXT in p.get_text() for p in homepage.select('footer p'))
    assert (first/'about.html').read_bytes() == (second/'about.html').read_bytes()


def test_failed_build_preserves_previous_and_rejects_synthetic(tmp_path):
    source=archive(tmp_path,example_issue());output=tmp_path/'site'
    with pytest.raises(ValueError,match='Synthetic'):build_site(source,output)
    assert not output.exists()
    build_site(source,output,preview=True)
    before=(output/'index.html').read_bytes()
    with pytest.raises(ValueError,match='existing'):build_site(source,output,preview=True)
    assert (output/'index.html').read_bytes()==before


@pytest.mark.parametrize('mutation',[
    lambda i:i.update(private_database='/private/history.sqlite'),
    lambda i:i['sections']['case_law']['items'][0].update(summary=''),
    lambda i:i['sections']['case_law']['items'][0].update(publication_date='2025-12-31'),
    lambda i:i['sections']['case_law']['items'][0]['citations'][0].update(url='javascript:alert(1)'),
    lambda i:i['sections']['case_law']['items'][0]['citations'][0].update(url='https://example.org/?api_key=secret'),
    lambda i:i['sections']['case_law'].update(status='incomplete'),
    lambda i:i['provenance'].update(review_status='preview'),
    lambda i:i['directory'][0].update(counties='Duval'),
    lambda i:i['sections']['case_law'].update(items={}),
    lambda i:i.update(directory={}),
    lambda i:i.update(window_start='20260101'),
])
def test_publication_rejects_invalid_exports(mutation):
    issue=example_issue(synthetic=False);mutation(issue)
    with pytest.raises(ValueError):validate_issue(seal(issue))


def test_checksum_tamper_and_duplicate_ids(tmp_path):
    issue=example_issue();issue['title']='Changed'
    with pytest.raises(ValueError,match='checksum'):validate_issue(issue,preview=True)
    source=archive(tmp_path,seal(issue));(source/'duplicate.json').write_text(json.dumps(issue))
    with pytest.raises(ValueError,match='Duplicate'):build_site(source,tmp_path/'site',preview=True)


def saved_capture(tmp_path, *, mode='manual_research', finalize=True, section=True, roster_key='roster', contract_overrides=None, fact_overrides=None, counties=None):
    raw=b'Invented test text.';sha=h.sha(raw)
    cite={'sha256':sha,'text_sha256':sha,'quote':raw.decode(),'url':'https://example.org/test','locator':'paragraph 1','retrieved_at':'2026-01-07T12:00:00Z','http_status':200}
    facts={'id':'test-case','title':'Invented case','decision':'include','publication_date':'2026-01-01','effective_date':None,
           'claims':[{'statement':'Invented test summary.','review':'supported'}]}
    if section:facts['section']='case_law'
    payload={'status':'ready_for_review','contract':{'window_start':'2026-01-01','window_end':'2026-01-07'},
      'checks':[{'id':'test','status':'verified','checked_at':'2026-01-07T12:00:00Z','hashes':[sha]}], 'drafts':[{'private':'DO NOT EXPORT'}], 'origin':'/private/research',
      'findings':[{'key':'case:test','kind':'candidate','facts':facts,'citations':[cite]},
       {'key':roster_key,'kind':'source_inventory','facts':{'entities':[{'id':'example','name':'Example Judge','type':'judge','counties':counties if counties is not None else ['Duval','Clay']}]},'citations':[cite]},
       {'key':'person-example','kind':'judge','facts':{'name':'Example Judge','fields':{'chambers_phone':{'value':'555-0100'}},
          'procedure':{'documents':[{'applicability':'Invented test procedure.'}]}},'citations':[cite]}]}
    db=tmp_path/'history.sqlite'
    payload['contract'].update(contract_overrides or {})
    facts.update(fact_overrides or {})
    with h.database(db) as conn:
        from flwu import publication_acceptance as pa
        roster_raw=b'Example Judge serves here.'
        roster_sha=h.sha(roster_raw)
        roster_cite=dict(cite,sha256=roster_sha,text_sha256=roster_sha,
                         quote=roster_raw.decode(),url='https://example.org/roster')
        payload['findings'][1]['citations']=[roster_cite]
        for i,(ref,data) in enumerate(((cite,raw),(roster_cite,roster_raw))):
            h.record(conn,stream='acquired-test',mode='manual_research',scope={'target_stream':'test'},run_id=str(i),
                     payload={'status':'incomplete','contract':{},'checks':[],'findings':[],'drafts':[],
                              'source_gate':dict(ref,success=True)},artifacts={ref['sha256']:data})
        h.record(conn,stream='test',mode=mode,scope={},run_id='review',
                 payload={'status':'incomplete','contract':{},'checks':[],'findings':[],'drafts':[],
                          'opinion_review':{'id':'test','relevance':'relevant','summary':'Invented test summary.',
                                            'receipt_sha256':'a'*64,'pdf_sha256':sha}},artifacts={})
        from flwu import opinion_discovery as discovery
        bounds = {'start':payload['contract']['window_start'], 'end':payload['contract']['window_end']}
        queue = {'run_id':'fixture-update','bounds':bounds,
             'source_reviews':{'tasks':[], 'effective_date_tasks':[], 'unregistered_previous_sources':[]},
             'opinion_reviews':{'tasks':[]},
             'discovery':{'courts':[], 'detail_failures':[], 'tracked_identity_failures':[]}}
        discovery.save(conn, 'test', 'fixture-update', 'update-result',
                       {'kind':'update-result','bounds':bounds,'complete':True,'queue_sha256':h.sha(queue)},
                       h.canonical(queue).encode())
        result=h.record(conn,stream='test',mode=mode,scope={},run_id='test',payload=payload,artifacts={sha:raw})
        if finalize:
            report=tmp_path/'report.html';report.write_text('Invented case. Invented test summary.')
            if mode=='manual_research':
                manifest=pa.template(conn,result['capture_id'],report)
                manifest.update(reviewer='Test editor',legal_review='Checked test evidence',visual_review='Checked test layout',
                                rosters=[{'inventory_key':roster_key,'reason':'Complete named fixture roster',
                                          'people':[{'id':'example','name':'Example Judge','citation':roster_cite}]}])
                manifest['dispositions'][0].update(decision='include',candidate_key='case:test',reason='Relevant fixture')
                pa.accept(conn,manifest,report)
            h.finalize(conn,result['capture_id'],report,'Test fixture review only')
    return db,result['capture_id']


def test_research_county_ids_export_as_directory_labels(tmp_path):
    db,capture=saved_capture(tmp_path,counties=['duval','st_johns','Duval'])
    issue=json.loads(export_capture(db,capture,tmp_path/'archive').read_text())
    assert issue['directory'][0]['counties']==['Duval','St. Johns']


def test_reviewed_export_joins_counties_excludes_private_state_and_is_immutable(tmp_path):
    db,capture=saved_capture(tmp_path)
    target=export_capture(db,capture,tmp_path/'archive')
    issue=json.loads(target.read_text());validate_issue(issue)
    assert issue['directory'][0]['counties']==['Clay','Duval']
    assert 'DO NOT EXPORT' not in target.read_text() and '/private' not in target.read_text()
    assert export_capture(db,capture,tmp_path/'archive')==target
    # Whitespace/object order is not a new report, including another Python process.
    target.write_text(json.dumps(issue, sort_keys=False, separators=(',', ':')))
    assert export_capture(db,capture,tmp_path/'archive')==target
    target.write_text('{}')
    with pytest.raises(ValueError,match='Immutable'):export_capture(db,capture,tmp_path/'archive')


def test_export_needs_finalization_and_explicit_section(tmp_path):
    db,capture=saved_capture(tmp_path,finalize=False)
    with pytest.raises(ValueError,match='finalized'):export_capture(db,capture,tmp_path/'archive')
    second=tmp_path/'second';second.mkdir()
    with pytest.raises(ValueError,match='explicit section'):saved_capture(second,section=False)


def test_directory_court_assignment_comes_from_roster_identity(tmp_path):
    db, capture = saved_capture(tmp_path, roster_key='roster-dca-1')
    issue = json.loads(export_capture(db, capture, tmp_path/'archive').read_text())
    assert issue['directory'][0]['court_ids'] == ['dca_first']


def test_citation_bytes_rechecked(tmp_path):
    db,capture=saved_capture(tmp_path)
    with h.database(db) as conn:
        conn.execute('UPDATE artifacts SET bytes=? WHERE sha256=?',(b'changed',h.sha(b'Invented test text.')));conn.commit()
    with pytest.raises(ValueError,match='missing or changed'):export_capture(db,capture,tmp_path/'archive')


def test_empty_production_archive_and_cli(tmp_path):
    source=archive(tmp_path)
    assert main(['publish','--archive',str(source),'--output',str(tmp_path/'public')])==0
    assert '"issues":[]' in next((tmp_path/'public/assets').glob('archive-*.json')).read_text()
    assert main(['site','export','--archive',str(source)])==1


def test_workflow_matches_generator():
    from flwu.publish import publish_workflow_config
    workflow=json.loads(Path('.github/workflows/pages.yml').read_text())
    assert workflow==publish_workflow_config()
    assert workflow['jobs']['deploy']['needs']=='build'
    assert 'pull_request' in workflow['jobs']['deploy']['if']
    assert '--preview' not in json.dumps(workflow)


def evidence_issue(report_type='opening_baseline'):
    issue=example_issue(synthetic=False, start='2026-07-01', end='2026-07-01')
    issue.update(schema_version=2, report_type=report_type, coverage={
        'summary':'Dated primary-source evidence snapshot.',
        'limitations':['October directory observations do not reconstruct historical personnel.'],
        'directory_observed_at':'2026-10-12T19:00:00Z'})
    item=issue['sections']['case_law']['items'][0]
    item.update(publication_date='2026-06-01', inclusion_basis='opening_baseline')
    return issue


@pytest.mark.parametrize('pub,effective',[
    ('2026-06-01',None),('2026-06-01','2027-01-01'),(None,'2026-07-01')])
def test_opening_baseline_preserves_supported_source_dates(pub,effective):
    issue=evidence_issue();item=issue['sections']['case_law']['items'][0]
    item.update(publication_date=pub,effective_date=effective)
    result=validate_issue(seal(issue))
    assert result['sections']['case_law']['items'][0]['publication_date']==pub
    assert result['sections']['case_law']['items'][0]['effective_date']==effective


def test_later_effective_event_retains_old_issuance():
    issue=evidence_issue('period_update');item=issue['sections']['case_law']['items'][0]
    item.update(inclusion_basis='effective',effective_date='2026-07-01')
    validate_issue(seal(issue))
    assert item['publication_date']=='2026-06-01'
    item.update(inclusion_basis='publication',publication_date='2026-07-01')
    validate_issue(seal(issue))


@pytest.mark.parametrize('change',[
    {'publication_date':'2026-07-02'},
    {'publication_date':None,'effective_date':None},
    {'publication_date':None,'effective_date':'2027-01-01'},
    {'publication_date':'20260701'},
    {'publication_date':''},
    {'effective_date':'2026-02-30'},
    {'inclusion_basis':'publication'},
    {'inclusion_basis':None},
])
def test_baseline_rejects_unsupported_temporal_basis(change):
    issue=evidence_issue();issue['sections']['case_law']['items'][0].update(change)
    with pytest.raises(ValueError):validate_issue(seal(issue))


@pytest.mark.parametrize('basis,pub,effective',[
    ('opening_baseline','2026-07-01',None),('effective','2026-07-02','2026-07-01'),
    ('effective','2026-06-01',None),('effective','2026-06-01','2026-07-02'),
    ('publication',None,'2026-07-01'),('publication','2026-06-01',None),
    ('invented','2026-07-01',None)])
def test_period_update_rejects_wrong_event(basis,pub,effective):
    issue=evidence_issue('period_update')
    issue['sections']['case_law']['items'][0].update(inclusion_basis=basis,publication_date=pub,effective_date=effective)
    with pytest.raises(ValueError):validate_issue(seal(issue))


@pytest.mark.parametrize('change',[
    {'summary':''},{'summary':3},{'limitations':'not a list'}, {'limitations':['']},
    {'directory_observed_at':None},{'directory_observed_at':'2026-10-12'},
    {'directory_observed_at':False},{'extra':'private'}, {'limitations':[]}])
def test_coverage_and_current_directory_requirements(change):
    issue=evidence_issue();issue['coverage'].update(change)
    with pytest.raises(ValueError):validate_issue(seal(issue))


def test_v2_capture_export_roundtrip_and_approval_gate(tmp_path):
    issue=evidence_issue()
    overrides={'window_start':issue['window_start'],'window_end':issue['window_end'],
               'report_type':issue['report_type'],'coverage':issue['coverage']}
    facts={'publication_date':'2026-06-01','effective_date':'2027-01-01','inclusion_basis':'opening_baseline'}
    db,capture=saved_capture(tmp_path,contract_overrides=overrides,fact_overrides=facts)
    public=json.loads(export_capture(db,capture,tmp_path/'archive').read_text())
    assert public['schema_version']==2 and public['coverage']==issue['coverage']
    item=public['sections']['case_law']['items'][0]
    for key,value in facts.items():assert item[key]==value
    pending=tmp_path/'pending';pending.mkdir()
    db,capture=saved_capture(pending,finalize=False,contract_overrides=overrides,fact_overrides=facts)
    with pytest.raises(ValueError,match='finalized'):export_capture(db,capture,pending/'archive')


def test_v2_unknown_metadata_and_nonpoint_baseline_rejected():
    for change in [{'report_type':'other'},{'coverage':None},{'window_end':'2026-07-02'}]:
        issue=evidence_issue();issue.update(change)
        with pytest.raises(ValueError):validate_issue(seal(issue))


def test_withdrawal_preserves_original_and_excludes_faulty_issue_and_contacts(tmp_path):
    old=example_issue(ident='old')
    new=example_issue(ident='faulty',start='2026-02-01',end='2026-02-07')
    source=archive(tmp_path,old,new)
    original=(source/'faulty.json').read_bytes()
    folder=source/'withdrawals';folder.mkdir()
    notice={'issue_id':'faulty','content_sha256':new['content_sha256'],
            'reason':'Incomplete findings and inaccurate personnel records.',
            'reviewer':'Fixture editor','withdrawn_at':'2026-02-08T12:00:00Z'}
    (folder/'faulty.json').write_text(json.dumps(notice))
    built=build_site(source,tmp_path/'build',preview=True)
    data=json.loads(next((built/'assets').glob('archive-*.json')).read_text())
    assert [i['id'] for i in data['issues']]==['old']
    assert 'faulty' not in data['directory_contacts']
    assert data['withdrawals']==[notice]
    assert (source/'faulty.json').read_bytes()==original
    notice['content_sha256']='0'*64
    (folder/'faulty.json').write_text(json.dumps(notice))
    with pytest.raises(ValueError,match='exact issue'):
        build_site(source,tmp_path/'invalid-build',preview=True)


def test_interrupted_export_leaves_no_partial_issue_and_retries(tmp_path, monkeypatch):
    from flwu import workflow
    db, capture = saved_capture(tmp_path)
    archive = tmp_path / 'archive'

    def interrupt_link(*args):
        raise InterruptedError('interrupted before making the complete issue visible')

    with monkeypatch.context() as patches:
        patches.setattr(workflow.os, 'link', interrupt_link)
        with pytest.raises(InterruptedError):
            export_capture(db, capture, archive)
    assert not list(archive.glob('*.json'))
    target = export_capture(db, capture, archive)
    validate_issue(json.loads(target.read_bytes()))
    assert export_capture(db, capture, archive) == target


def test_statutory_alert_is_separate_from_date_filtered_weekly_archive(tmp_path):
    from bs4 import BeautifulSoup

    issue = example_issue()
    source = archive(tmp_path, issue)
    saved = (source / (issue['id'] + '.json')).read_bytes()
    built = build_site(source, tmp_path / 'site', preview=True)
    home = BeautifulSoup((built / 'index.html').read_text(), 'html.parser')
    alert = home.select_one('#diversity-jurisdiction-2026-12-31')
    assert alert['aria-labelledby'] == alert.h2['id']
    assert alert.select_one('time')['datetime'] == '2026-12-31'
    assert 'SPECIAL STATUTORY ALERT' in alert.get_text()
    assert 'not a final ruling' in alert.get_text()
    assert alert.find('a', href='#diversity-jurisdiction-2026-12-31')
    assert len(alert.select('.alert-sources a[href^="https://"]')) == 5
    assert alert.find_next_sibling('form')['id'] == 'period-form'
    assert not home.select('#report .statutory-alert')
    for page in ('directory.html', 'about.html'):
        html = BeautifulSoup((built / page).read_text(), 'html.parser')
        assert not html.select('.statutory-alert')
    payload = json.loads((built / home.select_one('#archive-data')['href']).read_text())
    assert [i['id'] for i in payload['issues']] == [issue['id']]
    assert set(payload['issues'][0]['sections']) == {key for key, _ in SECTIONS}
    assert (source / (issue['id'] + '.json')).read_bytes() == saved
