"""Regression guards for required checks and the image publication boundary."""

import importlib.util
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def jobs(name):
    source = (ROOT / f'.github/workflows/{name}.yml').read_text()
    return dict(re.findall(r'(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:|\Z)',
                           source.split('\njobs:\n', 1)[1]))


class CiGatesTest(unittest.TestCase):
    def test_every_workflow_gate_waits_for_every_job_and_rejects_failure_or_cancel(self):
        workflow_gates = (
            ('ci', ('ci-ok',)),
            ('e2e', ('e2e-ok',)),
            ('infra-smoke', ('infra-ok',)),
            ('security-scan', ('security-ok',)),
            ('build-push', ('images-ok',)),
            ('pr-images-security', ('images-ok', 'security-ok')),
        )
        for workflow, gates in workflow_gates:
            blocks = jobs(workflow)
            for gate in gates:
                with self.subTest(workflow=workflow, gate=gate):
                    self.assertIn(gate, blocks)
                    block = blocks[gate]
                    self.assertIn('if: always()', block)
                    needs = re.search(r'needs: \[([^\]]+)\]', block).group(1)
                    self.assertEqual(set(blocks) - set(gates), set(needs.replace(' ', '').split(',')))
                    self.assertIn('toJSON(needs)', block)
                    self.assertIn('infra/ci/check_jobs.py', block)

    def test_required_workflows_have_no_trigger_path_filter(self):
        for workflow in ('ci', 'e2e', 'infra-smoke', 'security-scan', 'build-push', 'pr-images-security'):
            source = (ROOT / f'.github/workflows/{workflow}.yml').read_text()
            self.assertNotIn('paths:', source.split('\npermissions:', 1)[0])

    def test_pr_image_pipeline_owns_pull_request_triggers_and_guards(self):
        for workflow in ('build-push', 'security-scan'):
            triggers = (ROOT / f'.github/workflows/{workflow}.yml').read_text().split('\npermissions:', 1)[0]
            self.assertNotRegex(triggers, r'(?m)^  pull_request:', workflow)

        pr_workflow = (ROOT / '.github/workflows/pr-images-security.yml').read_text()
        triggers = pr_workflow.split('\npermissions:', 1)[0]
        self.assertRegex(triggers, r'(?m)^  pull_request:')
        self.assertNotIn('--cache-to', pr_workflow)
        self.assertNotIn('packages: write', pr_workflow)
        self.assertIn('infra/ci/bake_plan.py --tag ci-local', pr_workflow)
        self.assertIn('infra/ci/scan_images.py built --tag ci-local', pr_workflow)
        self.assertIn('infra/ci/scan_images.py upstream', pr_workflow)
        self.assertIn('infra/ci:/smoke:ro', pr_workflow)
        self.assertIn('/smoke/model_smoke.py', pr_workflow)
        self.assertIn('scripts/check-detector-image.sh', pr_workflow)
        self.assertIn('trivy convert --format sarif', pr_workflow)
        self.assertIn('category: trivy-config', pr_workflow)
        self.assertIn('anchore/sbom-action@', pr_workflow)
        self.assertIn('github.event.pull_request.head.repo.full_name == github.repository', pr_workflow)

        scan_script = (ROOT / 'infra/ci/scan_images.py').read_text()
        self.assertIn('--image-src', scan_script)
        self.assertIn('trivy convert', scan_script)
        self.assertIn('accepted-risks.json', scan_script)

    def test_scan_images_inventory_and_sarif_category_stamping(self):
        import tempfile

        spec = importlib.util.spec_from_file_location('scan_images', ROOT / 'infra/ci/scan_images.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        built, upstream = module.compose_inventory('ci-local')
        self.assertEqual(11, len(built))
        self.assertEqual(9, len(upstream))
        self.assertEqual('trivy-compose-keycloak-db', built['postgres']['category'])
        self.assertEqual('ghcr.io/ceendi/deepfake-detector/postgres:ci-local', built['postgres']['image'])
        upstream_categories = {entry['category'] for entry in upstream}
        self.assertIn('trivy-compose-rabbitmq-init', upstream_categories)
        self.assertNotIn('trivy-compose-seaweedfs-init', upstream_categories)

        with tempfile.TemporaryDirectory() as directory:
            sarif = Path(directory) / 'sample.sarif'
            sarif.write_text(json.dumps({'version': '2.1.0', 'runs': [{'tool': {'driver': {'name': 'Trivy'}}}]}))
            module.stamp_sarif_category(sarif, 'trivy-compose-keycloak-db')
            stamped = json.loads(sarif.read_text())
            self.assertEqual('trivy-compose-keycloak-db/', stamped['runs'][0]['automationDetails']['id'])

            report = Path(directory) / 'trivy.json'
            report.write_text(json.dumps({
                'ArtifactName': 'ghcr.io/ceendi/deepfake-detector/audio-detector:ci-local',
                'Results': [{'Target': 'os', 'Vulnerabilities': [
                    {'Severity': 'HIGH', 'VulnerabilityID': 'CVE-fixed', 'PkgName': 'p',
                     'InstalledVersion': '1', 'FixedVersion': '2'},
                ]}],
            }))
            default_run = subprocess.run([sys.executable, str(ROOT / 'infra/security/report.py'), str(report)],
                                         text=True, capture_output=True, check=False)
            self.assertEqual(0, default_run.returncode)
            strict_run = subprocess.run(
                [sys.executable, str(ROOT / 'infra/security/report.py'), str(report), '--fail-on-fixed-high'],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(1, strict_run.returncode)
            self.assertIn('BLOCKING (fixed HIGH)', strict_run.stdout)

    def test_static_guards_and_title_lint_are_unconditionally_in_ci(self):
        blocks = jobs('ci')
        self.assertIn('static-guards', blocks)
        self.assertNotIn('\n    if:', blocks['static-guards'])
        self.assertIn('infra/tests/run_static.py', blocks['static-guards'])
        self.assertIn('commitlint', blocks)
        self.assertIn('github.event.pull_request.title', blocks['commitlint'])
        self.assertIn('--strict', blocks['commitlint'])
        self.assertIn('fail_on_failure: true', blocks['test-report'])
        self.assertIn('FORK_PR:', blocks['ci-ok'])

    def test_dependency_scan_and_e2e_run_after_selection_or_java_failure(self):
        self.assertIn("if: ${{ !cancelled() }}", jobs('ci')['dependencies'])
        self.assertIn("!cancelled() && needs.changes.outputs.app != 'false'", jobs('e2e')['playwright'])

    def test_job_results_policy(self):
        script = ROOT / 'infra/ci/check_jobs.py'
        for result, code in (('success', 0), ('skipped', 0), ('failure', 1), ('cancelled', 1)):
            with self.subTest(result=result):
                process = subprocess.run([sys.executable, str(script)], input=json.dumps({
                    'test': {'result': result}}), text=True, capture_output=True, check=False)
                self.assertEqual(code, process.returncode, process.stderr)

    def test_fork_sonar_omission_is_explicit(self):
        import os

        process = subprocess.run([sys.executable, str(ROOT / 'infra/ci/check_jobs.py')],
                                 input=json.dumps({'sonar': {'result': 'skipped'}}),
                                 env={**os.environ, 'FORK_PR': 'true'}, text=True,
                                 capture_output=True, check=False)
        self.assertEqual(0, process.returncode, process.stderr)
        self.assertIn('Sonar', process.stdout)
        self.assertIn('fork', process.stdout)


class PublishingTest(unittest.TestCase):
    def test_scanned_archive_can_be_uploaded_again_in_a_rerun(self):
        block = jobs('build-push')['image'].split('name: scanned-', 1)[1]
        self.assertIn('overwrite: true', block)

    def test_publication_reuses_the_scanned_image_and_defers_privileges(self):
        blocks = jobs('build-push')
        self.assertNotIn('packages: write', blocks['image'])
        self.assertNotIn('id-token: write', blocks['image'])
        self.assertEqual(1, blocks['image'].count('docker/build-push-action@'))
        self.assertIn('docker save', blocks['image'])
        self.assertIn('docker load', blocks['publish'])
        self.assertIn('publishing.py push', blocks['publish'])
        self.assertIn('needs: [select, image]', blocks['publish'])
        self.assertIn("github.event_name != 'pull_request'", blocks['publish'])
        self.assertIn('needs: [select, image, publish, attest]', blocks['promote'])
        self.assertIn('needs: [select, image, publish]', blocks['attest'])
        self.assertIn('actions/attest@', blocks['attest'])
        self.assertIn('imagetools', (ROOT / 'infra/ci/publishing.py').read_text())

    def test_verified_commit_and_immutable_tags(self):
        spec = importlib.util.spec_from_file_location('publishing', ROOT / 'infra/ci/publishing.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sha = 'a' * 40
        green = {'headSha': sha, 'conclusion': 'success', 'event': 'push', 'headBranch': 'main'}
        self.assertEqual(sha, module.green_sha([green]))
        for bad in ({**green, 'event': 'pull_request'}, {**green, 'conclusion': 'failure'},
                    {**green, 'headBranch': 'other'}):
            with self.assertRaises(ValueError):
                module.green_sha([bad])
        self.assertEqual('sha-aaaaaaa-r42-a2', module.run_tag(sha, '42', '2'))
        self.assertFalse(module.is_current_main(sha, 'b' * 40))
        self.assertTrue(module.is_current_main(sha, sha))


if __name__ == '__main__':
    unittest.main(verbosity=2)
