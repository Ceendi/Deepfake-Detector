"""Scan built or upstream Compose images once with Trivy, convert to SARIF, and enforce the gate.

Uses a single `trivy image --format json` pass per image, converts the JSON to SARIF with
`trivy convert`, stamps each run's `automationDetails.id` to match `trivy-compose-<service>/`
(identical to security-scan.yml), and evaluates findings via `infra/security/report.py`.
"""

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bake_plan  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
REPORT_SCRIPT = ROOT / 'infra/security/report.py'
ACCEPTED_RISKS = ROOT / 'infra/security/accepted-risks.json'
JAVA_IMAGES = frozenset({
    'gateway',
    'eureka-server',
    'orchestrator',
    'file-service',
    'keycloak',
    'keycloak-config-cli',
})


def compose_inventory(tag='ci-local'):
    """Return canonical built and upstream image entries matching security-scan.yml categories.

    Services sharing an image (postgres + keycloak-db, rabbitmq-init + seaweedfs-init) are
    scanned once under the alphabetically first Compose service name.
    """
    bake_plan.validate_local_tag(tag)
    model = bake_plan.compose_model(tag)
    raw = []
    for service_name, config in model['services'].items():
        image = config.get('image')
        if image:
            raw.append((service_name, image, bool(config.get('build'))))
    raw.sort(key=lambda item: item[0])

    seen_images = set()
    built = {}
    upstream = []
    for service_name, image, is_built in raw:
        if image in seen_images:
            continue
        seen_images.add(image)
        entry = {
            'service': service_name,
            'category': f'trivy-compose-{service_name}',
            'image': image,
        }
        if is_built:
            match = bake_plan.IMAGE_RE.match(image)
            if not match:
                raise ValueError(f'Built service {service_name} has unexpected image {image!r}')
            scope = match.group(1)
            entry['scope'] = scope
            built[scope] = entry
        else:
            upstream.append(entry)
    return built, upstream


def stamp_sarif_category(sarif_path, category):
    """Set run.automationDetails.id so multi-file upload-sarif preserves trivy-compose-<service>."""
    data = json.loads(Path(sarif_path).read_text(encoding='utf-8'))
    automation_id = category if category.endswith('/') else f'{category}/'
    for run in data.get('runs') or []:
        run['automationDetails'] = {'id': automation_id}
    Path(sarif_path).write_text(json.dumps(data), encoding='utf-8')


def warm_trivy_dbs(cache_dir, *, need_java_db):
    cache_path = Path(cache_dir)
    cache_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ['trivy', 'image', '--download-db-only',
         '--cache-dir', str(cache_path), '--skip-version-check'],
        check=True,
    )
    if need_java_db:
        subprocess.run(
            ['trivy', 'image', '--download-java-db-only',
             '--cache-dir', str(cache_path), '--skip-version-check'],
            check=True,
        )


def _pull_images(entries, *, workers=6):
    def pull_one(image):
        subprocess.run(['docker', 'pull', '-q', image], check=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(pull_one, entry['image']) for entry in entries]
        for future in futures:
            future.result()


def _scan_one(entry, *, cache_dir, out_dir, local_only, skip_java_db_update,
              accepted_risks, fail_on_fixed_high):
    json_dir = Path(out_dir) / 'json'
    sarif_dir = Path(out_dir) / 'sarif'
    json_path = json_dir / f'{entry["service"]}.json'
    sarif_path = sarif_dir / f'{entry["service"]}.sarif'

    # Give each parallel Trivy process its own fanal layer cache directory while sharing the
    # pre-warmed read-only vuln DB and Java DB so BoltDB never contends on fanal.db locks.
    worker_cache = Path(tempfile.mkdtemp(prefix=f'trivy-{entry["service"]}-'))
    try:
        cache_path = Path(cache_dir).resolve()
        for sub in ('db', 'java-db'):
            src = cache_path / sub
            if src.exists():
                os.symlink(src, worker_cache / sub)

        scan_cmd = [
            'trivy', 'image',
            '--cache-dir', str(worker_cache),
            '--skip-db-update',
            '--skip-version-check',
            '--scanners', 'vuln',
            '--pkg-types', 'os,library',
            '--severity', 'HIGH,CRITICAL',
            '--format', 'json',
            '--output', str(json_path),
            '--exit-code', '0',
        ]
        if skip_java_db_update:
            scan_cmd.append('--skip-java-db-update')
        if local_only:
            scan_cmd.extend(['--image-src', 'docker'])
        scan_cmd.append(entry['image'])
        subprocess.run(scan_cmd, check=True)

        subprocess.run(
            ['trivy', 'convert', '--format', 'sarif', '--skip-version-check',
             '--output', str(sarif_path), str(json_path)],
            check=True,
        )
        stamp_sarif_category(sarif_path, entry['category'])
    finally:
        shutil.rmtree(worker_cache, ignore_errors=True)

    report_cmd = [
        sys.executable, str(REPORT_SCRIPT), str(json_path),
        '--accepted-risks', str(accepted_risks),
    ]
    if fail_on_fixed_high:
        report_cmd.append('--fail-on-fixed-high')
    env = {key: value for key, value in os.environ.items() if key != 'GITHUB_STEP_SUMMARY'}
    proc = subprocess.run(report_cmd, env=env, text=True, capture_output=True, check=False)
    return entry, proc.returncode, proc.stdout, proc.stderr


def run_scans(entries, *, cache_dir, out_dir, workers, local_only, need_java_db,
              accepted_risks, fail_on_fixed_high, warm_dbs=True):
    Path(out_dir, 'json').mkdir(parents=True, exist_ok=True)
    Path(out_dir, 'sarif').mkdir(parents=True, exist_ok=True)

    if warm_dbs:
        warm_trivy_dbs(cache_dir, need_java_db=need_java_db)

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(entries)))) as pool:
        futures = [
            pool.submit(
                _scan_one, entry,
                cache_dir=cache_dir,
                out_dir=out_dir,
                local_only=local_only,
                skip_java_db_update=need_java_db,
                accepted_risks=accepted_risks,
                fail_on_fixed_high=fail_on_fixed_high,
            )
            for entry in entries
        ]
        for future in futures:
            results.append(future.result())

    results.sort(key=lambda item: item[0]['service'])
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    failed = False
    for entry, returncode, stdout, stderr in results:
        if stdout:
            sys.stdout.write(stdout)
            if summary_path:
                summary_lines = [
                    line for line in stdout.splitlines(keepends=True)
                    if not line.startswith('::warning::')
                ]
                with open(summary_path, 'a', encoding='utf-8') as stream:
                    stream.writelines(summary_lines)
        if stderr:
            sys.stderr.write(stderr)
        if returncode != 0:
            failed = True
            print(f'::error::Security gate failed for {entry["service"]} ({entry["image"]})')
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='mode', required=True)

    for mode_name in ('built', 'upstream'):
        sub = subparsers.add_parser(mode_name)
        sub.add_argument('--tag', default='ci-local', help='Local-only tag for built images')
        sub.add_argument('--cache-dir', type=Path, default=Path('/tmp/trivy-cache'))
        sub.add_argument('--out-dir', type=Path, default=Path('trivy-out'))
        sub.add_argument('--workers', type=int, default=4)
        sub.add_argument('--accepted-risks', type=Path, default=ACCEPTED_RISKS)
        sub.add_argument('--fail-on-fixed-high', action='store_true')
        if mode_name == 'built':
            sub.add_argument('scopes', nargs='+', help='Built image scope names to scan')

    args = parser.parse_args(argv)
    built, upstream = compose_inventory(args.tag)

    if args.mode == 'built':
        entries = []
        for scope in args.scopes:
            if scope not in built:
                raise KeyError(f'Unknown built image scope: {scope}')
            entries.append(built[scope])
        need_java_db = any(scope in JAVA_IMAGES for scope in args.scopes)
        return run_scans(
            entries,
            cache_dir=args.cache_dir,
            out_dir=args.out_dir,
            workers=args.workers,
            local_only=True,
            need_java_db=need_java_db,
            accepted_risks=args.accepted_risks,
            fail_on_fixed_high=args.fail_on_fixed_high,
        )

    # Pull upstream images and warm the Trivy vuln DB in parallel before scanning locally.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        pull_future = pool.submit(_pull_images, upstream, workers=6)
        db_future = pool.submit(warm_trivy_dbs, args.cache_dir, need_java_db=False)
        pull_future.result()
        db_future.result()

    return run_scans(
        upstream,
        cache_dir=args.cache_dir,
        out_dir=args.out_dir,
        workers=args.workers,
        local_only=True,
        need_java_db=False,
        accepted_risks=args.accepted_risks,
        fail_on_fixed_high=args.fail_on_fixed_high,
        warm_dbs=False,
    )


if __name__ == '__main__':
    sys.exit(main())
