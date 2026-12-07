"""Split a Maven service's test classes into balanced CI shards.

Usage: test_shards.py <service> <shard> <shards>  -> prints a Surefire -Dtest value.

Every class Surefire would run by default lands in exactly one shard, so a new test file is
picked up without editing anything; measured durations only improve the balance.
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Surefire's default includes; abstract helpers and probes stay out of the list.
TEST_NAME = re.compile(r'^(Test\w*|\w*Test|\w*Tests|\w*TestCase)\.java$')
DEFAULT_SECONDS = 3


def test_classes(service):
    base = ROOT / service / 'src/test/java'
    return sorted(path.relative_to(base).as_posix() for path in base.rglob('*.java')
                  if TEST_NAME.match(path.name))


def shards(service, count):
    timings_file = ROOT / 'infra/ci' / f'{service}-test-seconds.json'
    timings = json.loads(timings_file.read_text()) if timings_file.exists() else {}
    weight = {path: timings.get(Path(path).stem, DEFAULT_SECONDS) for path in test_classes(service)}
    buckets = [[0, []] for _ in range(count)]
    # Longest first into the least loaded shard keeps the slowest shard close to the average.
    for path in sorted(weight, key=lambda p: (-weight[p], p)):
        bucket = min(buckets, key=lambda b: b[0])
        bucket[0] += weight[path]
        bucket[1].append(path)
    return [sorted(paths) for _, paths in buckets]


def main(argv):
    service, shard, count = argv[1], int(argv[2]), int(argv[3])
    if not 1 <= shard <= count:
        raise SystemExit(f'shard {shard} is outside 1..{count}')
    selected = shards(service, count)[shard - 1]
    if not selected:
        raise SystemExit(f'shard {shard}/{count} of {service} has no test classes')
    print(','.join(selected))


if __name__ == '__main__':
    main(sys.argv)
