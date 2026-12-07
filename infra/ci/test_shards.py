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
FORKS = 2  # forkCount in the service's pom.xml


def test_classes(service):
    base = ROOT / service / 'src/test/java'
    return sorted(path.relative_to(base).as_posix() for path in base.rglob('*.java')
                  if TEST_NAME.match(path.name))


def shards(service, count):
    timings_file = ROOT / 'infra/ci' / f'{service}-test-seconds.json'
    timings = json.loads(timings_file.read_text()) if timings_file.exists() else {}
    weight = {path: timings.get(Path(path).stem, DEFAULT_SECONDS) for path in test_classes(service)}
    buckets = [[] for _ in range(count)]

    # Surefire starts classes in file order, not by duration, so the longest class of a shard
    # may start only after the other forks drained the rest: (sum - longest) / FORKS + longest.
    def worst_case(paths):
        times = [weight[p] for p in paths]
        return (sum(times) - max(times, default=0)) / FORKS + max(times, default=0)

    # Longest first, each into the shard whose worst case grows the least.
    for path in sorted(weight, key=lambda p: (-weight[p], p)):
        min(buckets, key=lambda b: (worst_case(b + [path]), len(b))).append(path)
    return [sorted(paths) for paths in buckets]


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
