"""Guard the one-command run: Compose pulls only images that build-push.yml publishes.

Run with Python 3.9+ and the Docker Compose CLI: python3 infra/tests/test_compose_images.py
Only `docker compose config` is used; no image is pulled or built.
"""

import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_discovery import ROOT, resolved_compose

BAKE_SPEC = importlib.util.spec_from_file_location('bake_plan', ROOT / 'infra/ci/bake_plan.py')
BAKE_PLAN = importlib.util.module_from_spec(BAKE_SPEC)
BAKE_SPEC.loader.exec_module(BAKE_PLAN)

REGISTRY = 'ghcr.io/ceendi/deepfake-detector/'
IMAGE = re.compile(re.escape(REGISTRY) + r'([a-z0-9-]+):(.+)$')


def compose_config(**environment):
    # Shell variables take precedence over the --env-file values in Compose interpolation.
    return json.loads(subprocess.check_output([
        'docker', 'compose', '--env-file', str(ROOT / '.env.example'),
        '--profile', '*', 'config', '--format', 'json',
    ], cwd=ROOT, text=True, env={**os.environ, **environment}))


def compose_services(*profiles):
    # A COMPOSE_PROFILES set in the shell would override the one from the env file.
    environment = {key: value for key, value in os.environ.items() if key != 'COMPOSE_PROFILES'}
    flags = [flag for profile in profiles for flag in ('--profile', profile)]
    return set(subprocess.check_output([
        'docker', 'compose', '--env-file', str(ROOT / '.env.example'), *flags, 'config', '--services',
    ], cwd=ROOT, text=True, env=environment).split())


def published_builds():
    """Build inputs of every image build-push.yml publishes, keyed by image name."""
    workflow = (ROOT / '.github/workflows/build-push.yml').read_text()
    image = workflow.split('\n  image:\n', 1)[1].split('\n  publish:', 1)[0]
    matrix = image[image.index('      matrix:'):image.index('    steps:')]
    names = re.search(r'service: \[([^\]]+)\]', matrix).group(1).split(',')
    entries = {name.strip(): {} for name in names}
    for block in re.split(r'\n          - ', matrix)[1:]:
        fields = dict(re.findall(r'(?m)^\s*([a-z-]+): (\S+)$', block))
        entries.setdefault(fields.pop('service'), {}).update(fields)
    builds = {}
    for name, fields in entries.items():
        context = (ROOT / fields.get('context', './' + name)).resolve()
        builds[name] = {
            'context': context,
            'dockerfile': (ROOT / fields['file']).resolve() if 'file' in fields
            else context / 'Dockerfile',
            'contexts': {key: (ROOT / value).resolve() for key, value in (
                item.split('=', 1) for item in fields.get('build-contexts', '').split(',') if item)},
        }
    return builds


def compose_build(service):
    build = service['build']
    context = Path(build['context']).resolve()
    return {
        'context': context,
        'dockerfile': (context / build.get('dockerfile', 'Dockerfile')).resolve(),
        'contexts': {key: Path(value).resolve()
                     for key, value in build.get('additional_contexts', {}).items()},
    }


class ComposeImagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.services = resolved_compose()['services']
        cls.built = {name: service for name, service in cls.services.items() if service.get('build')}

    def test_every_built_service_pulls_its_published_image_by_default(self):
        self.assertTrue(self.built)
        for name, service in self.built.items():
            with self.subTest(service=name):
                match = IMAGE.match(service.get('image', ''))
                self.assertIsNotNone(match, service.get('image'))
                self.assertEqual('latest', match.group(2))
                # Pull when absent; `up --build` still builds the checkout.
                self.assertEqual('missing', service.get('pull_policy'))

    def test_published_images_are_exactly_the_built_compose_images(self):
        builds = published_builds()
        images = {}
        for name, service in self.built.items():
            images.setdefault(IMAGE.match(service['image']).group(1), []).append(name)
        self.assertEqual(sorted(builds), sorted(images))
        for image, names in images.items():
            for name in names:
                with self.subTest(image=image, service=name):
                    self.assertEqual(builds[image], compose_build(self.services[name]))

    def test_tag_variable_selects_one_published_build_for_every_image(self):
        services = compose_config(DEEPFAKE_IMAGE_TAG='sha-0123abc')['services']
        for name, service in services.items():
            with self.subTest(service=name):
                if name in self.built:
                    self.assertTrue(service['image'].endswith(':sha-0123abc'), service['image'])
                else:
                    self.assertEqual(self.services[name]['image'], service['image'])
        self.assertRegex((ROOT / '.env.example').read_text(), r'(?m)^DEEPFAKE_IMAGE_TAG=latest$')

    def test_plain_up_starts_the_application_and_explicit_profiles_win(self):
        members = {}
        for name, service in self.services.items():
            for profile in service.get('profiles', ['']):
                members.setdefault(profile, set()).add(name)
        always = members.get('', set())
        # `docker compose up -d` after `cp .env.example .env`: the whole application, no monitoring.
        self.assertEqual(always | members['core'] | members['auth'] | members['ml'], compose_services())
        # Tests and CI pass --profile; that list replaces COMPOSE_PROFILES instead of adding to it.
        self.assertEqual(always | members['core'], compose_services('core'))

    def test_frontend_is_served_with_the_login_stack_on_loopback(self):
        frontend = self.services['frontend']
        self.assertEqual(['auth'], frontend['profiles'])
        self.assertTrue(frontend['read_only'])
        self.assertEqual(['ALL'], frontend['cap_drop'])
        # nginx (UID 101) renders its config from the template at start; root-owned tmpfs fails.
        self.assertIn('USER 101', (ROOT / 'frontend/Dockerfile').read_text())
        [conf] = [mount for mount in frontend['tmpfs'] if mount.startswith('/etc/nginx/conf.d:')]
        self.assertIn('uid=101', conf)
        [port] = frontend['ports']
        self.assertEqual(('127.0.0.1', 8080), (port['host_ip'], port['target']))
        # The browser must be sent to the same Keycloak URL that tokens are issued for.
        self.assertEqual(self.services['keycloak']['environment']['KC_HOSTNAME'],
                         frontend['environment']['KEYCLOAK_URL'])
        # CSP media-src must follow the host that presigned preview URLs are issued for.
        endpoint = 'https://media.example.test/s3'
        services = compose_config(STORAGE_PUBLIC_ENDPOINT=endpoint)['services']
        self.assertEqual(endpoint, services['file-service']['environment']['STORAGE_PUBLIC_ENDPOINT'])
        self.assertEqual(endpoint, services['frontend']['environment']['MEDIA_URL'])
        origin = 'http://localhost:' + port['published']
        for variant in ('realm-export.json', 'dev/realm-export.json'):
            realm = json.loads((ROOT / 'infra/keycloak' / variant).read_text())
            [client] = [client for client in realm['clients'] if client['clientId'] == 'deepfake-web']
            with self.subTest(realm=variant):
                self.assertIn(origin + '/*', client['redirectUris'])
                self.assertIn(origin, client['webOrigins'])

    def test_source_build_checks_never_run_published_images(self):
        e2e = (ROOT / '.github/workflows/e2e.yml').read_text()
        self.assertIn('infra/ci/bake_plan.py --tag ci-local', e2e)
        self.assertIn('docker/bake-action@', e2e)
        self.assertIn('source: .', e2e)
        self.assertIn('load: true', e2e)
        self.assertIn('DEEPFAKE_IMAGE_TAG=ci-local', e2e)
        self.assertIn('$COMPOSE up -d --no-build --pull never --wait', e2e)

        keycloak = (ROOT / 'infra/tests/test_keycloak.py').read_text()
        self.assertIn('apply_prebuilt_images(services)', keycloak)
        self.assertIn("self.compose('up', '-d', *build_args)", keycloak)

        smoke = (ROOT / '.github/workflows/infra-smoke.yml').read_text()
        jobs = dict(re.findall(r'(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:|\Z)',
                               smoke.split('\njobs:\n', 1)[1]))
        self.assertIn('images', jobs)
        images_job = jobs['images']
        self.assertIn('infra/ci/bake_plan.py --tag ci-local', images_job)
        self.assertIn('docker/bake-action@', images_job)
        self.assertIn('source: .', images_job)
        self.assertIn('load: true', images_job)
        self.assertIn('docker save', images_job)
        self.assertIn('actions/upload-artifact@', images_job)
        self.assertIn('compression-level: 0', images_job)
        self.assertIn('overwrite: true', images_job)
        uploaded = set(re.findall(r'(?m)^\s*name: (infra-images-[\w-]+)$', images_job))
        self.assertTrue(uploaded)

        consumers = 0
        for name, block in jobs.items():
            if 'DEEPFAKE_PREBUILT_TAG:' in block:
                consumers += 1
                with self.subTest(job=name):
                    self.assertIn('DEEPFAKE_PREBUILT_TAG: ci-local', block)
                    self.assertIn('needs: [changes, images]', block)
                    self.assertIn("needs.images.result == 'success'", block)
                    self.assertIn('actions/download-artifact@', block)
                    self.assertIn('docker load', block)
                    self.assertNotIn('docker/bake-action@', block)
                    downloaded = re.findall(r'(?m)^\s*name: (infra-images-[\w-]+)$', block)
                    self.assertEqual(1, len(downloaded))
                    self.assertIn(downloaded[0], uploaded)
        self.assertGreaterEqual(consumers, 6)

    def test_bake_plan_matches_compose_and_published_build_scopes(self):
        builds = published_builds()
        bake, pulls = BAKE_PLAN.build_plan(services=sorted(self.built), tag='ci-local')
        self.assertEqual([], pulls)
        self.assertEqual(sorted(builds), sorted(bake['target']))
        self.assertEqual(sorted(builds), sorted(bake['group']['default']['targets']))
        for name, target in bake['target'].items():
            with self.subTest(target=name):
                context = (ROOT / target['context']).resolve()
                resolved = {
                    'context': context,
                    'dockerfile': (context / target['dockerfile']).resolve(),
                    'contexts': {key: (ROOT / value).resolve()
                                 for key, value in target.get('contexts', {}).items()},
                }
                self.assertEqual(builds[name], resolved)
                self.assertEqual([REGISTRY + name + ':ci-local'], target['tags'])
                self.assertEqual([f'type=gha,scope={name}'], target['cache-from'])
        for bad_tag in ('latest', 'sha-0123abc', '', 'main'):
            with self.subTest(bad_tag=bad_tag), self.assertRaises(ValueError):
                BAKE_PLAN.validate_local_tag(bad_tag)
        with tempfile.TemporaryDirectory() as directory:
            built_file = Path(directory) / 'built.txt'
            self.assertEqual(0, BAKE_PLAN.main([
                '--tag', 'ci-local', '--built-images-file', str(built_file),
                'keycloak', 'keycloak-db', 'keycloak-config-cli',
            ]))
            self.assertEqual(
                [REGISTRY + name + ':ci-local' for name in ('keycloak', 'postgres', 'keycloak-config-cli')],
                built_file.read_text(encoding='utf-8').splitlines(),
            )
            with self.assertRaises(ValueError):
                BAKE_PLAN.main(['--tag', 'ci-local', '--built-images-file', str(built_file), 'redis'])

    def test_real_model_e2e_runs_only_published_images(self):
        # The opposite rule on purpose: it checks what a plain `docker compose up` deploys.
        workflow = (ROOT / '.github/workflows/e2e-ml.yml').read_text()
        self.assertNotIn('--build', workflow)
        self.assertIn('$COMPOSE pull', workflow)
        self.assertEqual(2, workflow.count('up -d --no-build --pull never'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
