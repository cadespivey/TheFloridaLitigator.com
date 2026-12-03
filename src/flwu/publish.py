"""Validated artifact build and real GitHub Pages workflow generation."""
from pathlib import Path
import json
from flwu.site import build_site


# Check the runner-bundled runtime before any JavaScript action, not PATH Node.
NODE_RUNTIME_PREFLIGHT = {'name': 'Verify patched Actions Node runtime', 'shell': 'bash', 'run': "python3 - <<'PYGUARD'\nimport os, re, subprocess, hashlib, platform, tarfile, tempfile\nfrom pathlib import Path\npid = os.getpid()\nseen = set()\nwhile pid > 1 and pid not in seen:\n    seen.add(pid)\n    process = Path('/proc') / str(pid)\n    executable = (process / 'exe').resolve(strict=True)\n    if executable.name == 'Runner.Worker':\n        node = executable.parent.parent / 'externals/node24/bin/node'\n        version = subprocess.check_output([str(node), '--version'], text=True).strip()\n        match = re.fullmatch(r'v(\\d+)\\.(\\d+)\\.(\\d+)', version)\n        parsed = tuple(map(int, match.groups())) if match else ()\n        if parsed and parsed[0] == 24 and parsed < (24, 22, 1):\n            if platform.system() != 'Linux' or platform.machine() != 'x86_64':\n                raise SystemExit('Runtime patch supports Linux x86_64 hosted runners only')\n            with tempfile.TemporaryDirectory(prefix='actions-node-security-') as work:\n                archive = Path(work) / 'node.tar.xz'\n                subprocess.run(['curl', '--fail', '--silent', '--show-error', '--proto', '=https',\n                                '--tlsv1.2', '--max-time', '120', '--output', str(archive),\n                                'https://nodejs.org/dist/v24.22.1/node-v24.22.1-linux-x64.tar.xz'], check=True)\n                expected = '6c172a9ab6718f7b801fb5a7bd486af2ee5e32758086a04b84fcce2aa77095e6'\n                if hashlib.sha256(archive.read_bytes()).hexdigest() != expected:\n                    raise SystemExit('Node archive checksum mismatch; refusing installation')\n                with tarfile.open(archive, 'r:xz') as bundle:\n                    member = bundle.getmember('node-v24.22.1-linux-x64/bin/node')\n                    if not member.isfile():\n                        raise SystemExit('Node archive binary is not a regular file')\n                    replacement = Path(work) / 'node'\n                    replacement.write_bytes(bundle.extractfile(member).read())\n                replacement.chmod(0o755)\n                if subprocess.check_output([str(replacement), '--version'], text=True).strip() != 'v24.22.1':\n                    raise SystemExit('Downloaded Node version mismatch')\n                subprocess.run(['sudo', '-n', 'install', '-m', '755', str(replacement), str(node)], check=True)\n            version = subprocess.check_output([str(node), '--version'], text=True).strip()\n            match = re.fullmatch(r'v(\\d+)\\.(\\d+)\\.(\\d+)', version)\n            parsed = tuple(map(int, match.groups())) if match else ()\n        if not parsed or parsed[0] != 24 or parsed < (24, 22, 1):\n            raise SystemExit('Unsafe or unrecognized Actions runtime: ' + version)\n        print('Verified Actions Node runtime:', version, 'at', node)\n        break\n    status = (process / 'status').read_text()\n    pid = int(next(line.split()[1] for line in status.splitlines() if line.startswith('PPid:')))\nelse:\n    raise SystemExit('Cannot locate Actions runner runtime; refusing JavaScript actions')\nPYGUARD"}


class PublishError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(f'[{code}] {message}')


def build_deployable(archive_dir, output_dir):
    """Build from reviewed public exports, never copy arbitrary private folders."""
    return build_site(archive_dir, Path(output_dir) / 'dist')


def publish_workflow_config(branch='main'):
    return {
        'name': 'GitHub Pages',
        'on': {'push': {'branches': [branch], 'paths': ['website/updates/**', 'website/county-directories/**', 'website/court-directories/**', 'src/flwu/**', 'pyproject.toml', '.github/workflows/pages.yml', 'scripts/test_pages.py']},
               'pull_request': {'paths': ['website/updates/**', 'website/county-directories/**', 'website/court-directories/**', 'src/flwu/**', 'tests/**', 'pyproject.toml', '.github/workflows/pages.yml', 'scripts/test_pages.py']},
               'workflow_dispatch': {}},
        'permissions': {'contents': 'read'},
        'concurrency': {'group': 'pages-${{ github.ref }}', 'cancel-in-progress': "${{ github.event_name == 'pull_request' }}"},
        'jobs': {
            'build': {'runs-on': 'ubuntu-latest', 'steps': [
                dict(NODE_RUNTIME_PREFLIGHT),
                {'uses': 'actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1', 'with': {'fetch-depth': 2}},
                {'uses': 'actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0', 'with': {'python-version': '3.13'}},
                {'name': 'Install', 'run': 'python -m pip install . pytest'},
                {'name': 'Test', 'run': 'PYTHONDONTWRITEBYTECODE=1 python scripts/test_pages.py',
                 'env': {'PAGES_BASE': '${{ github.event.pull_request.base.sha || github.event.before }}'}},
                {'name': 'Build reviewed public archive', 'run': 'PYTHONDONTWRITEBYTECODE=1 flwu publish --archive website/updates --output build/site --county-directory website/county-directories/alachua.json --county-directory website/county-directories/bay.json --county-directory website/county-directories/brevard.json --county-directory website/county-directories/broward.json --county-directory website/county-directories/charlotte.json --county-directory website/county-directories/citrus.json --county-directory website/county-directories/collier.json --county-directory website/county-directories/columbia.json --county-directory website/county-directories/duval.json --county-directory website/county-directories/escambia.json --county-directory website/county-directories/flagler.json --county-directory website/county-directories/hendry.json --county-directory website/county-directories/hernando.json --county-directory website/county-directories/highlands.json --county-directory website/county-directories/hillsborough.json --county-directory website/county-directories/indian-river.json --county-directory website/county-directories/levy.json --county-directory website/county-directories/jackson.json --county-directory website/county-directories/lake.json --county-directory website/county-directories/lee.json --county-directory website/county-directories/leon.json --county-directory website/county-directories/manatee.json --county-directory website/county-directories/marion.json --county-directory website/county-directories/martin.json --county-directory website/county-directories/sumter.json --county-directory website/county-directories/suwannee.json --county-directory website/county-directories/gadsden.json --county-directory website/county-directories/okeechobee.json --county-directory website/county-directories/wakulla.json --county-directory website/county-directories/desoto.json --county-directory website/county-directories/baker.json --county-directory website/county-directories/bradford.json --county-directory website/county-directories/washington.json --county-directory website/county-directories/hardee.json --county-directory website/county-directories/taylor.json --county-directory website/county-directories/gilchrist.json --county-directory website/county-directories/holmes.json --county-directory website/county-directories/madison.json --county-directory website/county-directories/dixie.json --county-directory website/county-directories/union.json --county-directory website/county-directories/jefferson.json --county-directory website/county-directories/gulf.json --county-directory website/county-directories/hamilton.json --county-directory website/county-directories/calhoun.json --county-directory website/county-directories/glades.json --county-directory website/county-directories/franklin.json --county-directory website/county-directories/lafayette.json --county-directory website/county-directories/liberty.json --county-directory website/county-directories/clay.json --county-directory website/county-directories/st-johns.json --county-directory website/county-directories/miami-dade.json --county-directory website/county-directories/monroe.json --county-directory website/county-directories/nassau.json --county-directory website/county-directories/okaloosa.json --county-directory website/county-directories/orange.json --county-directory website/county-directories/osceola.json --county-directory website/county-directories/palm-beach.json --county-directory website/county-directories/pasco.json --county-directory website/county-directories/pinellas.json --county-directory website/county-directories/polk.json --county-directory website/county-directories/putnam.json --county-directory website/county-directories/santa-rosa.json --county-directory website/county-directories/sarasota.json --county-directory website/county-directories/seminole.json --county-directory website/county-directories/st-lucie.json --county-directory website/county-directories/volusia.json --county-directory website/county-directories/walton.json --directory-supplement website/court-directories/fifth-dca-seniors.json'},
                {'uses': 'actions/upload-pages-artifact@fc324d3547104276b827a68afc52ff2a11cc49c9', 'with': {'path': 'build/site'}},
            ]},
            'deploy': {
                'if': "github.event_name != 'pull_request' && github.ref == 'refs/heads/" + branch + "'",
                'needs': 'build', 'runs-on': 'ubuntu-latest',
                'permissions': {'pages': 'write', 'id-token': 'write'},
                'environment': {'name': 'github-pages', 'url': '${{ steps.deployment.outputs.page_url }}'},
                'steps': [dict(NODE_RUNTIME_PREFLIGHT), {'uses': 'actions/configure-pages@45bfe0192ca1faeb007ade9deae92b16b8254a0d'},
                          {'name': 'Deploy', 'id': 'deployment', 'uses': 'actions/deploy-pages@368f82528645a54fb793d4d04e342629a3f51346'}],
            },
        },
    }


def write_github_workflow(workflow_dir):
    """JSON is a YAML 1.2 subset and is accepted by GitHub workflow parsing."""
    workflow_dir = Path(workflow_dir)
    workflow_dir.mkdir(parents=True, exist_ok=True)
    path = workflow_dir / 'pages.yml'
    path.write_text(json.dumps(publish_workflow_config(), indent=2) + '\n', encoding='utf-8')
    return path
