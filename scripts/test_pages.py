"""Select Pages checks from the complete Git diff of the candidate being built."""
from pathlib import Path
import os
import re
import subprocess
import sys


DATA_FILE = re.compile(rb"website/(updates|county-directories|court-directories)/[a-zA-Z0-9_-]+\.json")
PUBLIC_TESTS = [
    "tests/test_publication.py", "tests/test_publication_evidence_gates.py",
    "tests/test_directory.py", "tests/test_directory_links.py", "tests/test_navigation_search.py",
    "tests/test_release_file_bytes.py", "tests/test_public_coverage_credentials.py",
    "tests/test_public_credentials.py",
]


def data_only(base):
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        return False
    if subprocess.run(["git", "merge-base", "--is-ancestor", base, "HEAD"]).returncode:
        return False
    diff = subprocess.run(["git", "diff", "--no-renames", "--name-only", "-z", base, "HEAD"],
                          capture_output=True, check=True).stdout
    paths = diff.rstrip(b"\0").split(b"\0")
    return all(DATA_FILE.fullmatch(name) and Path(os.fsdecode(name)).is_file()
               and not Path(os.fsdecode(name)).is_symlink() for name in paths)


if __name__ == "__main__":
    selected = PUBLIC_TESTS if data_only(os.environ.get("PAGES_BASE", "")) else []
    print("Running", "publication tests" if selected else "full suite", flush=True)
    sys.exit(subprocess.call([sys.executable, "-m", "pytest", "-q", *selected]))
