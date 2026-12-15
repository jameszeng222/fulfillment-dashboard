"""Read-only GitHub preflight or local packaging. Never publishes or reads site credentials.

From the fulfillment-dashboard checkout:
    python deploy/hub_release_preflight.py
    python deploy/hub_release_preflight.py --live-sha <running commit> --approved-sha <40 hex> --out <new folder>

Obtain the approved SHA after merging the hub PR. Compare the new manifest with
both running services before and after deployment. Review the allowlist when
adding runtime dependencies. This command cannot grant production approval.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile

URL = 'https://github.com/jameszeng222/fulfillment-dashboard.git'
REF = 'refs/heads/ops/logistics-dashboard-hub'
include='app/ public/ templates/ static/ sql/ reference/ deploy/hub_scheduler.py deploy/apply_hub_fulfillment.py deploy/import_wms_fulfillment.py deploy/carrier_incremental.py deploy/run_site.py requirements.txt alerts.py init_ops.py track17.py rolling_update.py build_orders.py ingest.py backfill_tracking.py'.split()
def git(*args):
    return subprocess.check_output(['git', *args])

def remote_head():
    row = git('ls-remote','--exit-code',URL,REF).decode().strip().split()
    if len(row)!=2 or row[1]!=REF or not re.fullmatch('[0-9a-f]{40}',row[0]):
        raise SystemExit('Unexpected hub reference')
    return row[0]

def verify(sha):
    if not re.fullmatch('[0-9a-f]{40}',sha) or sha!=remote_head():
        raise SystemExit('Stop: approved commit differs from GitHub hub branch tip')

def package(sha):
    # Read tracked blobs from the immutable commit. Do not copy the working tree.
    if git('rev-parse','--verify',sha+'^{commit}').decode().strip()!=sha:
        raise SystemExit('Fetch the hub branch before packaging')
    raw = git('archive','--format=tar.gz',sha,*include)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for item in archive:
            if item.isdir():
                continue
            path = Path(item.name)
            if not item.isfile() or path.is_absolute() or '..' in path.parts or item.name in files:
                raise SystemExit('Unexpected entry in release')
            if path.name.startswith('.env') or path.suffix.lower() in {'.db','.sqlite','.sqlite3','.duckdb','.pyc','.pem','.key','.log','.parquet'}:
                raise SystemExit('Release contains non-runtime files')
            files[item.name] = hashlib.sha256(archive.extractfile(item).read()).hexdigest()
    return raw, {'source':URL,'ref':REF,'commit':sha,'archive_sha256':hashlib.sha256(raw).hexdigest(),'files':files}

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--live-sha')
    parser.add_argument('--approved-sha')
    parser.add_argument('--out',type=Path)
    args=parser.parse_args()
    if not args.approved_sha and args.out is None and not args.live_sha:
        sha=remote_head()
        local=git('rev-parse','HEAD').decode().strip()
        print('GitHub hub',sha)
        print('Local HEAD',local)
        print('Working tree dirty:',bool(git('status','--porcelain')))
        print('HEAD matches GitHub:',sha==local)
        print('No files generated')
        return
    if not args.approved_sha or args.out is None or not args.live_sha:
        parser.error('Use --live-sha, --approved-sha and --out together')
    verify(args.approved_sha)
    if not re.fullmatch('[0-9a-f]{40}',args.live_sha) or subprocess.run(
            ['git','merge-base','--is-ancestor',args.live_sha,args.approved_sha]).returncode:
        raise SystemExit('Stop: running commit is not an ancestor of the proposed release')
    raw,manifest=package(args.approved_sha)
    verify(args.approved_sha)
    args.out.mkdir(exist_ok=False,parents=True)
    (args.out/'manifest.json').write_text(json.dumps(manifest,indent=2,ensure_ascii=False),encoding='utf-8')
    (args.out/'release.tgz').write_bytes(raw)
    print('Local package only',manifest['commit'],len(manifest['files']),manifest['archive_sha256'])

if __name__=='__main__':
    main()
