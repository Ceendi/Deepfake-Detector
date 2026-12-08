"""Keep path selection inside workflows so every PR emits the required status checks."""

import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('workflow_scope', ROOT / 'infra/ci/workflow_scope.py')
scope = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scope)
PATTERNS = json.loads((ROOT / 'infra/ci/workflow_paths.json').read_text())


class WorkflowScopeTest(unittest.TestCase):
    def test_empty_or_unreadable_selection_runs_every_workflow(self):
        for patterns in PATTERNS.values():
            self.assertTrue(scope.selected([], patterns))

    def test_docs_skip_expensive_jobs_but_ci_policy_changes_do_not(self):
        for patterns in PATTERNS.values():
            self.assertFalse(scope.selected(['docs/ci-cd.md'], patterns))
            self.assertTrue(scope.selected(['infra/ci/publishing.py'], patterns))

    def test_old_name_selects_stack_tests_when_a_file_moves_to_docs(self):
        self.assertTrue(scope.selected(['docs/config.yaml', 'infra/prometheus/prometheus.yml'],
                                       PATTERNS['infra-smoke']))

    def test_pr_image_scope_empty_or_global_triggers_run_everything(self):
        for paths in (
            [],
            ['docker-compose.yml'],
            ['.env.example'],
            ['infra/security/accepted-risks.json'],
            ['infra/ci/bake_plan.py'],
            ['.github/workflows/pr-images-security.yml'],
            ['scripts/check-detector-image.sh'],
        ):
            with self.subTest(paths=paths):
                plan = scope.pr_image_scope(paths)
                self.assertEqual(list(scope.NON_DETECTOR_IMAGES), plan['non_detectors'])
                self.assertEqual(list(scope.DETECTOR_IMAGES), plan['detectors'])
                self.assertTrue(plan['upstream'])
                self.assertTrue(plan['config_and_sbom'])

    def test_pr_image_scope_docs_skip_everything(self):
        plan = scope.pr_image_scope(['docs/ci-cd.md', 'README.md'])
        self.assertEqual([], plan['non_detectors'])
        self.assertEqual([], plan['detectors'])
        self.assertFalse(plan['upstream'])
        self.assertFalse(plan['config_and_sbom'])

    def test_pr_image_scope_selects_only_affected_services(self):
        gateway = scope.pr_image_scope(['gateway/src/main/java/App.java'])
        self.assertEqual(['gateway'], gateway['non_detectors'])
        self.assertEqual([], gateway['detectors'])
        self.assertFalse(gateway['upstream'])
        self.assertTrue(gateway['config_and_sbom'])

        frontend = scope.pr_image_scope(['frontend/src/App.tsx'])
        self.assertEqual(['frontend', 'keycloak'], frontend['non_detectors'])
        self.assertEqual([], frontend['detectors'])
        self.assertFalse(frontend['upstream'])

        kc_dockerfile = scope.pr_image_scope(['infra/keycloak/Dockerfile'])
        self.assertEqual(['keycloak'], kc_dockerfile['non_detectors'])
        self.assertEqual([], kc_dockerfile['detectors'])

        kc_realm = scope.pr_image_scope(['infra/keycloak/realm-export.json'])
        self.assertEqual([], kc_realm['non_detectors'])
        self.assertEqual([], kc_realm['detectors'])
        self.assertTrue(kc_realm['config_and_sbom'])

        audio = scope.pr_image_scope(['audio-detector/src/inference.py'])
        self.assertEqual([], audio['non_detectors'])
        self.assertEqual(['audio-detector'], audio['detectors'])
        self.assertFalse(audio['upstream'])

        runtime = scope.pr_image_scope(['detector-runtime/detector_runtime/consumer.py'])
        self.assertEqual([], runtime['non_detectors'])
        self.assertEqual(['audio-detector', 'video-detector'], runtime['detectors'])
        self.assertFalse(runtime['upstream'])

        contracts = scope.pr_image_scope(['orchestrator/src/test/resources/contracts/audio.json'])
        self.assertEqual(['orchestrator'], contracts['non_detectors'])
        self.assertEqual(['audio-detector'], contracts['detectors'])
        self.assertFalse(contracts['upstream'])

    def test_pr_image_scope_covers_every_built_compose_image(self):
        scan_spec = importlib.util.spec_from_file_location('scan_images', ROOT / 'infra/ci/scan_images.py')
        scan_images = importlib.util.module_from_spec(scan_spec)
        scan_spec.loader.exec_module(scan_images)
        built, _ = scan_images.compose_inventory('ci-local')
        self.assertEqual(set(built), set(scope.ALL_CUSTOM_IMAGES))
        self.assertEqual(set(built), set(scope.PR_IMAGE_PATTERNS))


if __name__ == '__main__':
    unittest.main(verbosity=2)
