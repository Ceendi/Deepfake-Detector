"""Test the real Compose registry boundary and authenticated lb:// gateway routes.

Run with Python 3.9+ and Docker Compose: python3 infra/tests/test_discovery.py
No ML checkpoints or developer .env files are used. All resources are disposable.
"""

import base64
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[2]
LOCAL_PREBUILT_TAG_RE = re.compile(r'^ci-local(?:-[a-z0-9._-]+)?$')


def keycloak_base_image():
    return re.findall(r'(?m)^FROM (\S+)', (ROOT / 'infra/keycloak/Dockerfile').read_text())[-1]


def prebuilt_tag():
    tag = os.environ.get('DEEPFAKE_PREBUILT_TAG', '').strip()
    if not tag:
        return None
    if not LOCAL_PREBUILT_TAG_RE.match(tag):
        raise ValueError(
            f'DEEPFAKE_PREBUILT_TAG must be a local-only ci-local* tag, got {tag!r}',
        )
    return tag


def apply_prebuilt_images(services, local_retag=()):
    """Use locally prebuilt ci-local* images when CI built them, else keep --build.

    Rejects published tags and enforces pull_policy=never on every built service so
    source-build tests can never silently fall back to GHCR.
    """
    tag = prebuilt_tag()
    if not tag:
        for name, target in local_retag:
            if name in services:
                services[name]['image'] = target
        return ['--build']
    checked = set()
    for name, service in services.items():
        if 'build' not in service:
            continue
        repo = service['image'].rsplit(':', 1)[0]
        image = f'{repo}:{tag}'
        if image not in checked:
            result = subprocess.run(
                ['docker', 'image', 'inspect', image],
                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False,
            )
            if result.returncode:
                raise RuntimeError(
                    f'Prebuilt image {image} for service {name} is missing locally: {result.stderr.strip()}',
                )
            checked.add(image)
        service['image'] = image
        service['pull_policy'] = 'never'
        service.pop('build', None)
    return ['--no-build']


def tune_disposable_services(services, *, lift_cpu=(), healthcheck_interval=None,
                             healthcheck_retries=60):
    """Shorten healthcheck polling and lift init CPU caps in disposable test stacks only."""
    for name in lift_cpu:
        service = services.get(name)
        if not service:
            continue
        limits = service.get('deploy', {}).get('resources', {}).get('limits')
        if isinstance(limits, dict):
            limits.pop('cpus', None)
    if healthcheck_interval is not None:
        for name, service in services.items():
            hc = service.get('healthcheck')
            if not isinstance(hc, dict) or not hc.get('test'):
                continue
            interval = (healthcheck_interval.get(name) if isinstance(healthcheck_interval, dict)
                        else healthcheck_interval)
            if interval:
                hc['interval'] = interval
                hc['retries'] = max(int(hc.get('retries') or 0), healthcheck_retries)


def run_tests_in_parallel(script_path, test_groups):
    """Run independent unittest groups concurrently in isolated subprocesses."""
    total = len(test_groups)

    def _run_one(index, names):
        env = {**os.environ, 'TEST_PORT_SHARD': f'{index}/{total}'}
        return subprocess.run(
            [sys.executable, str(script_path), *names],
            cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            check=False,
        )

    with ThreadPoolExecutor(max_workers=total) as pool:
        futures = [(names, pool.submit(_run_one, index, names))
                   for index, names in enumerate(test_groups)]
        failed = False
        for names, future in futures:
            result = future.result()
            header = ' '.join(names)
            print(f'=== [{header}] exit={result.returncode} ===', flush=True)
            if result.stdout:
                print(result.stdout, end='' if result.stdout.endswith('\n') else '\n', flush=True)
            if result.returncode:
                failed = True
        return 1 if failed else 0


HTTP = build_opener(ProxyHandler({}))


def command(*args):
    result = subprocess.run(args, cwd=ROOT, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    if result.returncode:
        print(result.stdout, flush=True)
        result.check_returncode()
    return result.stdout.strip()


def resolved_compose():
    return json.loads(command(
        'docker', 'compose', '--env-file', str(ROOT / '.env.example'),
        '--profile', '*', 'config', '--format', 'json',
    ))


def available_test_ports(count):
    # Docker's published=0 allocator can race with outbound sockets on Linux.
    # Reserve distinct unused ports outside the host's ephemeral source-port range.
    linux_range = Path('/proc/sys/net/ipv4/ip_local_port_range')
    if sys.platform == 'win32':
        output = command('netsh', 'interface', 'ipv4', 'show', 'dynamicport', 'tcp')
        first, count_ports = map(int, re.findall(r':\s*(\d+)\s*$', output, re.MULTILINE))
        last = first + count_ports - 1
    elif linux_range.exists():
        first, last = map(int, linux_range.read_text().split())
    else:
        first, last = map(int, command(
            'sysctl', '-n', 'net.inet.ip.portrange.first', 'net.inet.ip.portrange.last',
        ).split())
    shard = os.environ.get('TEST_PORT_SHARD', '').strip()
    shard_index, shard_total = (map(int, shard.split('/', 1)) if shard else (0, 1))
    reservations = []
    ports = []
    try:
        for _ in range(1000 * shard_total):
            port = 10000 + secrets.randbelow(55536)
            if first <= port <= last or port % shard_total != shard_index:
                continue
            reservation = socket.socket()
            try:
                reservation.bind(('0.0.0.0', port))
            except OSError:
                reservation.close()
                continue
            reservations.append(reservation)
            ports.append(port)
            if len(ports) == count:
                return ports
        raise RuntimeError('Could not reserve unused test ports outside the ephemeral range')
    finally:
        for reservation in reservations:
            reservation.close()


class DiscoveryConfigurationTest(unittest.TestCase):
    def test_registry_is_internal_and_gateway_is_loopback_only(self):
        services = resolved_compose()['services']
        self.assertFalse(services['eureka-server'].get('ports'),
                         'The registry must not publish any host port')
        self.assertEqual(1, len(services['gateway']['ports']))
        port = services['gateway']['ports'][0]
        self.assertEqual('127.0.0.1', port.get('host_ip'))
        self.assertEqual(8080, port['target'])
        for name in ('gateway', 'file-service', 'orchestrator'):
            self.assertEqual('http://discovery:changeme_dev_discovery@eureka-server:8761/eureka/',
                             services[name]['environment']['EUREKA_CLIENT_SERVICE_URL_DEFAULTZONE'])
            self.assertIn('deepfake', services[name]['networks'])
            self.assertEqual(services['eureka-server']['environment']['EUREKA_CSRF_TOKEN'],
                             services[name]['environment']['EUREKA_CSRF_TOKEN'])


class DiscoveryIntegrationTest(unittest.TestCase):
    def compose(self, *args):
        return command('docker', 'compose', '--project-name', self.project,
                       '-f', str(self.compose_file), *args)

    def request(self, base, path, data=None, headers=None):
        with HTTP.open(Request(base + path, data=data, headers=headers or {}), timeout=10) as response:
            return json.load(response)

    def eventually(self, check, timeout=240):
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                return check()
            except (URLError, AssertionError, OSError, subprocess.CalledProcessError) as error:
                last_error = error
                if isinstance(error, HTTPError):
                    error.close()
                time.sleep(0.5)
        self.fail(f'Discovery did not satisfy the check: {last_error}')

    def setUp(self):
        config = resolved_compose()
        self.assertFalse(config['services']['eureka-server'].get('ports'))
        self.assertEqual('127.0.0.1', config['services']['gateway']['ports'][0].get('host_ip'))
        # Never send a registration attempt to an existing developer registry.
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 8761))
        self.directory = tempfile.TemporaryDirectory(prefix='discovery-integration-')
        self.addCleanup(self.directory.cleanup)
        directory = Path(self.directory.name)
        self.compose_file = directory / 'compose.json'
        self.project = project = 'discovery-test-' + uuid.uuid4().hex[:12]
        names = (
            'postgres', 'redis', 'rabbitmq', 'rabbitmq-init', 'seaweedfs', 'seaweedfs-init',
            'seaweedfs-bucket-init', 'eureka-server', 'gateway', 'file-service',
            'orchestrator', 'keycloak', 'keycloak-db',
        )
        services = {name: config['services'][name] for name in names}
        gateway_port, identity_port, control_port = available_test_ports(3)
        issuer = 'http://keycloak:8080/realms/discovery-test'
        for name, service in services.items():
            service.pop('profiles', None)
            service['restart'] = 'no'
            if name in ('gateway', 'keycloak'):
                service['ports'][0]['published'] = str(
                    gateway_port if name == 'gateway' else identity_port,
                )
                # Keep the original host_ip, so the runtime test exercises its binding.
            else:
                # Infrastructure clients use Compose DNS; no host ports are needed.
                service.pop('ports', None)
            if name in ('gateway', 'file-service', 'orchestrator'):
                service['environment'].update({
                    'JWT_ISSUER_URI': issuer,
                    'JWK_SET_URI': issuer + '/protocol/openid-connect/certs',
                    'JWT_ALLOWED_CLIENTS': 'discovery-probe',
                    'OTEL_TRACING_EXPORT_ENABLED': 'false',
                })
        services['file-service']['deploy']['replicas'] = 1
        realm = directory / 'realm.json'
        realm.write_text(json.dumps({
            'realm': 'discovery-test', 'enabled': True,
            'roles': {'realm': [{'name': 'USER'}]},
            'clients': [{
                'clientId': 'discovery-probe', 'secret': 'disposable-test-secret',
                'enabled': True, 'serviceAccountsEnabled': True,
                'protocol': 'openid-connect', 'publicClient': False,
            }],
            'users': [{
                'username': 'service-account-discovery-probe',
                'enabled': True, 'serviceAccountClientId': 'discovery-probe',
                'realmRoles': ['USER'],
            }],
        }))
        # Only the disposable test realm is needed; no frontend theme build is required.
        services['keycloak']['volumes'] = [{
            'type': 'bind', 'source': str(realm),
            'target': '/opt/keycloak/data/import/realm.json', 'read_only': True,
        }]
        # No theme is needed here; use the base image instead of building it from frontend sources.
        services['keycloak'].pop('build')
        services['keycloak']['image'] = keycloak_base_image()
        services['keycloak']['command'] = ['start-dev', '--import-realm']
        services['keycloak']['environment']['KC_HOSTNAME'] = 'http://keycloak:8080'
        build_args = apply_prebuilt_images(
            services,
            local_retag=[(n, self.project + '-' + n)
                         for n in ('eureka-server', 'gateway', 'file-service', 'orchestrator')],
        )
        tune_disposable_services(
            services,
            lift_cpu=('seaweedfs-init', 'seaweedfs-bucket-init', 'keycloak', 'postgres', 'keycloak-db'),
            healthcheck_interval='2s',
        )
        self.probe_image = services['seaweedfs-init']['image']
        self.outside_network = project + '-outside'
        # Select a real host interface without sending traffic. Docker Desktop's
        # host.docker.internal can forward loopback ports and is not a LAN probe.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(('192.0.2.1', 9))
            self.host_address = probe.getsockname()[0]
        self.assertFalse(ipaddress.ip_address(self.host_address).is_loopback)
        services['probe-control'] = {
            'image': self.probe_image, 'command': ['nc', '-lk', '-p', '8089', '-e', 'cat'],
            'ports': [{'target': 8089, 'published': str(control_port), 'host_ip': '0.0.0.0'}],
            'networks': ['outside'],
        }
        config = {
            'name': project, 'services': services,
            'volumes': {name: {'name': project + '-' + name} for name in (
                'pgdata', 'redisdata', 'rabbitmqdata', 'seaweeddata',
                'seaweedconfig', 'keycloak-pgdata',
            )},
            'networks': {'deepfake': {'name': project + '-network'},
                         'outside': {'name': self.outside_network}},
        }
        self.compose_file.write_text(json.dumps(config))
        # Cleanup addresses only the generated project and its generated volumes/network.
        self.addCleanup(self.compose, 'down', '-t', '1', '--volumes', '--remove-orphans')
        self.addCleanup(self.failure_logs)
        print(f'Starting isolated Compose project {project}', flush=True)
        try:
            self.compose('up', '-d', *build_args, '--wait', '--wait-timeout', '300')
        except subprocess.CalledProcessError as error:
            print(self.compose('logs', '--tail', '60'), flush=True)
            self.fail(f'Isolated Compose startup failed:\n{error.output}')
        self.refresh_ports()

    def refresh_ports(self):
        self.gateway = 'http://' + self.compose('port', 'gateway', '8080')
        self.identity = 'http://' + self.compose('port', 'keycloak', '8080')

    def failure_logs(self):
        result = self._outcome.result
        if any(test is self for test, _ in result.failures + result.errors):
            print(self.compose('logs', '--tail', '60', 'eureka-server', 'gateway',
                               'file-service', 'orchestrator', 'keycloak'))

    def assert_boundary(self):
        for service in ('eureka-server', 'gateway'):
            state = json.loads(command('docker', 'inspect', self.compose('ps', '-q', service)))[0]
            bindings = state['HostConfig']['PortBindings'] or {}
            if service == 'eureka-server':
                self.assertFalse(bindings, 'Registry unexpectedly published a host port')
            else:
                self.assertEqual({'8080/tcp'}, set(bindings))
                self.assertEqual('127.0.0.1', bindings['8080/tcp'][0]['HostIp'])
        payload = json.dumps({'instance': {
            'instanceId': 'untrusted-probe', 'app': 'UNTRUSTED-PROBE',
            'hostName': 'untrusted.invalid', 'ipAddr': '192.0.2.1', 'status': 'UP',
            'port': {'$': 9999, '@enabled': 'true'},
            'dataCenterInfo': {'@class': 'com.netflix.appinfo.InstanceInfo$DefaultDataCenterInfo',
                               'name': 'MyOwn'},
        }}).encode()
        with self.assertRaises(URLError) as blocked:
            self.request('http://127.0.0.1:8761', '/eureka/apps/UNTRUSTED-PROBE',
                         payload, {'Content-Type': 'application/json'})
        self.assertNotIsInstance(blocked.exception, HTTPError,
                                 'Expected a closed socket, not an HTTP response')
        gateway_port = self.gateway.rsplit(':', 1)[1]
        # Confirm transport to the real host interface using a disposable, empty
        # TCP echo server on a wildcard test port before asserting closed ports.
        control_port = self.compose('port', 'probe-control', '8089').rsplit(':', 1)[1]
        def probe_port(port):
            return subprocess.run([
                'docker', 'run', '--rm', '--network', self.outside_network,
                self.probe_image, 'nc', '-z', '-v', '-w', '3', self.host_address, port,
            ], text=True, capture_output=True, check=False)
        control = probe_port(control_port)
        self.assertEqual(0, control.returncode,
                         f'Outside-network host transport failed: {control.stderr}')
        for port in ('8761', gateway_port):
            # A failed HTTP status is insufficient: require no TCP connection.
            result = probe_port(port)
            self.assertEqual(1, result.returncode,
                             f'Host port {port} reachable from the outside network: {result.stderr}')
        print(f'PASS: no registry host binding; host registration refused; '
              f'outside-network TCP probes to {self.host_address} blocked (positive control passed)',
              flush=True)

    def assert_internal_registration_requires_basic_auth(self):
        payload = json.dumps({'instance': {
            'instanceId': 'untrusted-probe', 'app': 'UNTRUSTED-PROBE',
            'hostName': 'untrusted.invalid', 'ipAddr': '192.0.2.1', 'status': 'UP',
            'port': {'$': 9999, '@enabled': 'true'},
            'dataCenterInfo': {'@class': 'com.netflix.appinfo.InstanceInfo$DefaultDataCenterInfo',
                               'name': 'MyOwn'},
        }})
        for auth in ('', 'Basic ' + base64.b64encode(b'discovery:wrong-password').decode()):
            def rejected():
                output = subprocess.run([
                    'docker', 'compose', '--project-name', self.project, '-f', str(self.compose_file),
                    'run', '--rm', '--no-deps', '--entrypoint', 'wget', 'seaweedfs-init',
                    '-S', '-O', '/dev/null', '--header=Content-Type: application/json',
                    '--header=Authorization: ' + auth, '--post-data=' + payload,
                    '--header=X-CSRF-TOKEN: changeme_dev_registry_csrf',
                    'http://eureka-server:8761/eureka/apps/UNTRUSTED-PROBE',
                ], cwd=ROOT, text=True, capture_output=True, check=False)
                self.assertNotEqual(0, output.returncode)
                self.assertIn('401', output.stderr)
            self.eventually(rejected)
    def assert_registration_and_routes(self):
        def registered():
            registry = json.loads(self.compose(
                'exec', '-T', 'gateway', 'sh', '-c',
                'wget -qO- --header="Accept: application/json" '
                '"${EUREKA_CLIENT_SERVICE_URL_DEFAULTZONE}apps"',
            ))
            apps = {app['name']: app for app in registry['applications']['application']}
            for name in ('GATEWAY', 'FILE-SERVICE', 'ORCHESTRATOR'):
                self.assertIn(name, apps)
                self.assertTrue(any(instance['status'] == 'UP' for instance in apps[name]['instance']))
            self.assertNotIn('UNTRUSTED-PROBE', apps)
        self.eventually(registered)
        token = self.eventually(lambda: self.request(
            self.identity, '/realms/discovery-test/protocol/openid-connect/token',
            urlencode({'grant_type': 'client_credentials', 'client_id': 'discovery-probe',
                       'client_secret': 'disposable-test-secret'}).encode(),
            {'Content-Type': 'application/x-www-form-urlencoded'},
        ))['access_token']
        claims = token.split('.')[1]
        owner = json.loads(base64.urlsafe_b64decode(claims + '=' * (-len(claims) % 4)))['sub']
        file_id = str(uuid.uuid4())
        self.compose('exec', '-T', 'postgres', 'psql', '-U', 'deepfake', '-d', 'fileservice',
                     '-v', 'ON_ERROR_STOP=1', '-c',
                     f"INSERT INTO file_metadata (file_id, object_key, user_id, original_name, mimetype, size_bytes) "
                     f"VALUES ('{file_id}', 'discovery-probe', '{owner}', 'discovery-probe.wav', 'audio/wav', 42)")
        def routed():
            headers = {'Authorization': 'Bearer ' + token}
            metadata = self.request(self.gateway, f'/api/files/{file_id}/metadata', headers=headers)
            self.assertEqual(file_id, metadata['fileId'])
            self.assertEqual('discovery-probe.wav', metadata['name'])
            analyses = self.request(self.gateway, '/api/analysis', headers=headers)
            self.assertEqual([], analyses['content'])
            self.assertEqual(0, analyses['page']['totalElements'])
        self.eventually(routed)
        print('PASS: real services registered UP; authenticated gateway lb:// routes reached both databases',
              flush=True)

    def test_registry_isolation_and_discovery_survive_restart(self):
        self.assert_boundary()
        self.assert_internal_registration_requires_basic_auth()
        self.assert_registration_and_routes()
        self.compose('restart', 'eureka-server', 'gateway', 'file-service', 'orchestrator')
        self.refresh_ports()
        self.assert_boundary()
        self.assert_internal_registration_requires_basic_auth()
        self.assert_registration_and_routes()
        print('LIMITATION: probes ran on one Docker host; no second physical LAN host was tested', flush=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
