"""Observed GitHub release and live current-data checkpoints."""
from __future__ import annotations
import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
import shlex
import urllib.request
from flwu import derived_cache, workflow as w, history as h

MAX_PUBLICATION_BYTES=64*1024*1024


def github(config,*args):
    result=subprocess.run(['gh',*args],cwd=config['checkout'],capture_output=True,text=True,timeout=90)
    if result.returncode:raise ValueError('GitHub verification failed: '+result.stderr.strip())
    return json.loads(result.stdout)


def github_file(config,endpoint):
    """Read exact commit-pinned bytes, including exports above GitHub's 1 MB inline limit."""
    data=github(config,'api','-H','Accept: application/vnd.github.object+json',endpoint)
    if data.get('encoding')=='base64':
        try:return base64.b64decode(''.join(data['content'].split()),validate=True)
        except (ValueError,KeyError,TypeError,AttributeError) as exc:
            raise ValueError('Invalid GitHub file encoding') from exc
    size=data.get('size')
    if (data.get('encoding')!='none' or data.get('content')!='' or type(size) is not int
        or not 0<size<=32*1024*1024):
        raise ValueError('Unsupported GitHub file response or size')
    # The v3 raw media type preserves the committed bytes of JSON files.
    # Keep the same endpoint and immutable ref used for the metadata.
    result=subprocess.run(['gh','api','-H','Accept: application/vnd.github.v3.raw',endpoint],
                          cwd=config['checkout'],capture_output=True,timeout=90)
    if result.returncode:
        raise ValueError('GitHub verification failed: '+result.stderr.decode(errors='replace').strip())
    if len(result.stdout)!=size:raise ValueError('GitHub file size differs from its metadata')
    return result.stdout


def fetch_bytes(url):
    request=urllib.request.Request(url,headers={'Cache-Control':'no-cache','User-Agent':'FloridaLitigator-publication-verification'})
    with urllib.request.urlopen(request,timeout=45) as response:
        raw=response.read(MAX_PUBLICATION_BYTES+1)
    if len(raw)>MAX_PUBLICATION_BYTES:raise ValueError('Live publication response exceeds verification limit')
    return raw


def fetch_json(url):
    """Read the existing size-bounded public JSON interface."""
    return json.loads(fetch_bytes(url))


def release_checkout(config):
    """Use this run's prepared Git worktree when it shares the pinned repo."""
    pinned = Path(config['checkout']).resolve()
    worktree = Path(config['run_dir'])/'workflow'/'release-checkout'
    if not worktree.exists():
        return pinned
    if worktree.is_symlink() or not (worktree/'.git').is_file():
        raise ValueError('The prepared release checkout must be a linked Git worktree')
    args = ['git','rev-parse','--path-format=absolute','--git-common-dir']
    common = [subprocess.check_output(args,cwd=root,text=True).strip()
              for root in (pinned,worktree)]
    if common[0]!=common[1]:
        raise ValueError('The release worktree belongs to a different Git repository')
    return worktree.resolve()


def plan(run_dir):
    """Persist a release branch and exact file list before external Git steps."""
    config=w.load(run_dir)
    with w.locked(config),h.database(config['database']) as conn:
        integrated=next(iter(reversed(w.events(conn,config,kinds=('publication_integrated',)))),None)
        if not integrated:raise ValueError('Integrate the publication before preparing its Git release')
        saved=next((e for e in reversed(w.events(conn,config,kinds=('git_release_plan',)))
                    if e['identity']==integrated['identity']),None)
        if saved:return saved
        pinned=Path(config['checkout']).resolve();paths=[]
        for item in integrated['files']:
            path=Path(item['destination']).resolve()
            if h.sha(path.read_bytes())!=item['sha256']:raise ValueError('Integrated publication file changed')
            try:paths.append(str(path.relative_to(pinned)))
            except ValueError:raise ValueError('Publication files must reside in the selected release checkout') from None
        root=release_checkout(config)
        head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
        branch='publish/flwu-'+integrated['identity'][:16]
        event=dict(kind='git_release_plan',identity=integrated['identity'],checkout=str(root),base_commit=head,
                   branch=branch,files=paths,
                   commands=[shlex.join(['git','switch','-c',branch]),shlex.join(['git','add','--',*paths]),
                             shlex.join([__import__('sys').executable,'scripts/check_public_credentials.py']),
                             shlex.join(['git','commit','--only','-m','Publish reviewed Florida Litigator update','--',*paths]),
                             shlex.join(['git','push','-u','origin',branch]),
                             shlex.join(['gh','pr','list','--head',branch,'--state','all','--json','number,url,state'])],
                   recovery='On retry inspect the recorded branch, Git status/log and remote PR before repeating a mutation. Reuse an existing branch, commit or PR; never reset unrelated edits. After PR creation run workflow verify-deployment --pr NUMBER. Merge only under existing release authorization.')
        w.record(conn,config,event)
        return event


# Only delivery observations can follow a frozen candidate without rechecking
# the edition. New research, corrections and unrecognized events take the full path.
DELIVERY_EVENTS = ('release_manifest', 'git_release_plan', 'release_branch_pushed',
                   'release_execution_authorized', 'release_execution_checkpoint',
                   'release_observed', 'deployment_verified')


def _release_basis(conn):
    from flwu.workflow_release import verification_policy
    return dict(publication=derived_cache.dependencies(conn, ()),
                code=derived_cache.policy(), verification=verification_policy())


def _release_current(conn, config, manifest):
    if manifest['basis'] != _release_basis(conn):
        return False
    return _only_delivery_since(conn, config, manifest['after_seq'])


def _only_delivery_since(conn, config, after_seq):
    marks = ','.join('?' for _ in DELIVERY_EVENTS)
    changed = conn.execute(
        'SELECT 1 FROM captures WHERE seq>? AND (stream<>? OR '
        "coalesce(json_extract(payload,'$.workflow.kind'),'') NOT IN (" + marks + ')) LIMIT 1',
        (after_seq, w.stream(config), *DELIVERY_EVENTS),
    ).fetchone()
    return changed is None


def _approved_files(conn, config):
    previous = w.events(conn, config, kinds=('release_manifest',))
    if previous and _release_current(conn, config, previous[-1]):
        manifest = previous[-1]
    else:
        # Bind to the database snapshot preceding inspection. A concurrent
        # acquisition during inspection cannot be stamped as already checked.
        seq = conn.execute('SELECT coalesce(max(seq),0) FROM captures').fetchone()[0]
        basis = _release_basis(conn)
        state = w.inspect_locked(conn, config)
        if state['phase'] not in ('release_required','merge_required','deployment_verification','publication_complete'):
            raise ValueError('Integrate the current accepted publication bundle first')
        integrated = next(e for e in reversed(w.events(conn, config, kinds=('publication_integrated',)))
                          if e['identity'] == state['build_identity'])
        manifest = dict(kind='release_manifest', identity=integrated['identity'], files=integrated['files'],
                        basis=basis, after_seq=seq)
        if _release_current(conn, config, manifest):
            w.record(conn, config, manifest)
        else:
            raise ValueError('Publication inputs changed during release validation. Resume the release.')
    _check_local_files(manifest)
    return manifest


def _check_local_files(manifest):
    for item in manifest['files']:
        for key in ('source', 'destination'):
            path = Path(item[key])
            if not path.is_file() or h.sha(path.read_bytes()) != item['sha256']:
                raise ValueError('Integrated publication file changed; reconcile before release')


def completed_release(conn, config):
    """Resume an observed deployment under the approval policy used to ship it."""
    if config['mode'] != 'publish':
        return None
    row = conn.execute(
        "SELECT seq,json_extract(payload,'$.workflow') FROM captures "
        "WHERE stream GLOB 'workflow:*' AND stream=? AND json_extract(payload,'$.workflow.kind')="
        "'deployment_verified' ORDER BY seq DESC LIMIT 1", (w.stream(config),)).fetchone()
    if row is None or not _only_delivery_since(conn, config, row[0]):
        return None
    deployed = json.loads(row[1])
    integrated = w.events(conn, config, kinds=('publication_integrated',))
    if not integrated or integrated[-1]['identity'] != deployed['identity']:
        return None
    bundle = integrated[-1]
    proof = (bundle['identity'], deployed['repository'], deployed['pr'], deployed['commit'],
             h.sha(bundle['files']), 'MERGED')
    keys = ('identity', 'repository', 'pr', 'commit', 'bundle_sha256', 'state')
    if not any(tuple(event.get(k) for k in keys) == proof
               for event in w.events(conn, config, kinds=('release_observed',))):
        return None
    finalized = h.latest_finalized(conn, config['registry']['stream'])
    if not finalized:
        return None
    issue_name = 'update-' + finalized['capture_id'][:20] + '.json'
    issue_path = Path(config['archive']) / issue_name
    issue_file = next((f for f in bundle['files'] if Path(f['destination']) == issue_path), None)
    if not issue_file:
        return None
    _check_local_files(bundle)
    provenance = w.read(issue_file['source'])['provenance']
    if (provenance['capture_id'], provenance['report_sha256']) != (
            finalized['capture_id'], finalized['report_sha256']):
        return None
    return dict(phase='publication_complete', complete=True, publication_performed=True,
                build_identity=bundle['identity'], **{k:deployed[k] for k in
                ('commit','site','run_url','verified_at')})


def verify(run_dir,pr_number,run_id=None):
    if not isinstance(pr_number,int) or pr_number<=0:raise ValueError('A positive --pr number is required')
    config=w.load(run_dir)
    if config['mode']!='publish':raise ValueError('Deployment verification requires publish mode')
    with w.locked(config),h.database(config['database']) as conn:
        integrated = _approved_files(conn, config)
        repo=github(config,'repo','view','--json','nameWithOwner')['nameWithOwner']
        pr=github(config,'pr','view',str(pr_number),'--json','number,state,url,headRefOid,mergeCommit,baseRefName')
        if pr['baseRefName']!='main':raise ValueError('Release PR must target main')
        commit=pr['mergeCommit']['oid'] if pr.get('mergeCommit') else pr['headRefOid']
        bundle_sha256=h.sha(integrated['files'])
        prior=next((e for e in reversed(w.events(conn,config,kinds=('release_observed',)))
                    if e['identity']==integrated['identity'] and e['pr']==pr_number
                    and e.get('repository')==repo and e['commit']==commit and e.get('bundle_sha256')==bundle_sha256),None)
        # Commit-pinned remote bytes are immutable. Reuse that exact proof during
        # CI waits; a new head/merge commit or bundle must be checked afresh.
        if not prior:
            root = Path(config['checkout']).resolve()
            def verify_file(item):
                path = Path(item['destination']).resolve()
                try:
                    relative = path.relative_to(root).as_posix()
                except ValueError:
                    raise ValueError('Integrated publication destination is outside the release checkout') from None
                raw = github_file(config, f'repos/{repo}/contents/{relative}?ref={commit}')
                if h.sha(raw) != item['sha256']:
                    raise ValueError('Release commit does not contain the exact integrated publication files')

            with ThreadPoolExecutor(max_workers=4) as pool:
                for _ in pool.map(verify_file, integrated['files']):
                    pass
        observation=dict(kind='release_observed',identity=integrated['identity'],repository=repo,
                         pr=pr_number,url=pr['url'],state=pr['state'],commit=commit,bundle_sha256=bundle_sha256)
        if not _release_current(conn, config, integrated):
            raise ValueError('Publication inputs changed during commit verification. Resume the release.')
        w.record(conn,config,observation)
        if pr['state']!='MERGED':
            return dict(phase='merge_required',complete=False,publication_performed=False,pr=pr['url'])
        if run_id is None:
            return dict(phase='deployment_verification',complete=False,publication_performed=False,
                        next_instruction='Supply the successful main GitHub Pages workflow run using --deployment-run.')
        run=github(config,'run','view',str(run_id),'--json','databaseId,headSha,headBranch,event,status,conclusion,workflowName,url,jobs')
        if (run['headSha']!=commit or run['headBranch']!='main' or run['workflowName']!='GitHub Pages'
            or run['event'] not in ('push','workflow_dispatch') or run['status']!='completed'
            or run['conclusion']!='success' or not any(j['name']=='deploy' and j['conclusion']=='success' for j in run['jobs'])):
            raise ValueError('Expected a successful GitHub Pages deployment of the exact merged release commit')
        origin='https://thefloridalitigator.com/'
        pointer=fetch_json(origin+'assets/current-archive.json')
        name=pointer.get('archive','')
        if not re.fullmatch(r'archive-[0-9a-f]{16}\.json',name):raise ValueError('Invalid live archive pointer')
        raw = fetch_bytes(origin+'assets/'+name)
        if name != 'archive-' + h.sha(raw)[:16] + '.json':
            raise ValueError('Live current publication archive bytes differ from the pointer')
        live=json.loads(raw)
        if live.get('preview') is not False:raise ValueError('Live site is not a production archive')
        for item in integrated['files']:
            raw_source = Path(item['source']).read_bytes()
            if h.sha(raw_source) != item['sha256']:
                raise ValueError('Release export changed during live verification')
            expected = json.loads(raw_source)
            if 'sections' in expected:
                matches=[v for v in live.get('issues',[]) if v.get('id')==expected['id']]
            else:
                matches=[v for v in live.get('county_directories',[]) if
                         (v.get('county'),v.get('court_scope'))==(expected.get('county'),expected.get('court_scope'))]
            if len(matches)!=1 or matches[0]!=expected:raise ValueError('Live current publication data does not match the released bundle')
        from bs4 import BeautifulSoup
        for page, path in (('updates', ''), ('directory', 'directory.html')):
            document = BeautifulSoup(fetch_bytes(origin+path), 'html.parser')
            archive_link = document.select_one('#archive-data')
            if (not document.select_one(f'body[data-page="{page}"] main#report') or not archive_link
                    or archive_link.get('href') != 'assets/'+name):
                raise ValueError('Live current publication page does not load the reviewed archive: '+page)
        event=dict(kind='deployment_verified',identity=integrated['identity'],repository=repo,pr=pr_number,
                   commit=commit,run_id=run_id,run_url=run['url'],site=origin,archive=name,
                   live_data_sha256=h.sha(live),verified_at=h.now())
        if not _release_current(conn, config, integrated):
            raise ValueError('Publication inputs changed during live verification. Resume the release.')
        w.record(conn,config,event)
        return dict(phase='publication_complete',complete=True,publication_performed=True,**{k:event[k] for k in ('commit','run_url','site')})
