"""Sharded CI jobs must still run every test exactly once."""

import importlib.util
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'infra/ci/test_shards.py'
spec = importlib.util.spec_from_file_location('test_shards', SCRIPT)
test_shards = importlib.util.module_from_spec(spec)
spec.loader.exec_module(test_shards)


def workflow_shard_count():
    workflow = (ROOT / '.github/workflows/ci.yml').read_text()
    counts = set(re.findall(r'\{service: orchestrator, shard: \d+, shards: (\d+)\}', workflow))
    shards = re.findall(r'\{service: orchestrator, shard: (\d+), shards: \d+\}', workflow)
    return counts, sorted(map(int, shards))


class TestShardsTest(unittest.TestCase):
    def test_workflow_lists_every_orchestrator_shard_once(self):
        counts, shards = workflow_shard_count()
        self.assertEqual(1, len(counts), counts)
        self.assertEqual(list(range(1, int(counts.pop()) + 1)), shards)

    def test_shards_partition_every_surefire_test_class(self):
        everything = test_shards.test_classes('orchestrator')
        self.assertGreater(len(everything), 50)
        for count in (1, 2, 4, 7):
            with self.subTest(count=count):
                selected = [path for shard in test_shards.shards('orchestrator', count)
                            for path in shard]
                self.assertEqual(sorted(selected), everything)

    def test_helpers_without_a_test_suffix_are_not_selected(self):
        names = {Path(path).name for path in test_shards.test_classes('orchestrator')}
        self.assertNotIn('OutboxProcessProbe.java', names)
        self.assertNotIn('RegistryTestHarness.java', names)

    def test_cli_prints_a_surefire_selection_and_rejects_bad_shards(self):
        run = subprocess.run([sys.executable, str(SCRIPT), 'orchestrator', '1', '4'],
                             capture_output=True, text=True, check=True)
        self.assertRegex(run.stdout.strip(), r'^com/deepfake/\S+Tests?\.java(,\S+\.java)*$')
        bad = subprocess.run([sys.executable, str(SCRIPT), 'orchestrator', '5', '4'],
                             capture_output=True, text=True, check=False)
        self.assertNotEqual(0, bad.returncode)

    def test_worker_redelivery_halves_are_complementary(self):
        workflow = (ROOT / '.github/workflows/ci.yml').read_text()
        job = workflow[workflow.index('\n  detector-processes:'):workflow.index('\n  frontend:')]
        self.assertIn("for part in video audio; do\n"
                      "            [[ \"$part\" == video ]] && select='not audio' || select=audio", job)
        self.assertIn('run.sh -k "$select"', job)
        # Both halves must be awaited, or a failing half would pass silently.
        self.assertIn('for part in video audio; do\n'
                      '            until [[ -s "worker-logs/$part.status" ]]', job)


if __name__ == '__main__':
    unittest.main()
