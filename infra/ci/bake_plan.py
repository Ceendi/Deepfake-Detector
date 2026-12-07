"""Generate a Buildx Bake plan and third-party pull list from docker-compose.yml.

Keeps CI image builds synchronized with docker-compose.yml and reuses the GHA
build-cache scopes populated by build-push.yml while tagging every built image
with a local-only tag so tests never fall back to published GHCR images.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = 'ghcr.io/ceendi/deepfake-detector/'
IMAGE_RE = re.compile(re.escape(REGISTRY) + r'([a-z0-9-]+):(.+)$')
LOCAL_TAG_RE = re.compile(r'^ci-local(?:-[a-z0-9._-]+)?$')


def validate_local_tag(tag):
    if not LOCAL_TAG_RE.match(tag):
        raise ValueError(
            f'Refusing non-local CI image tag {tag!r}; expected ci-local or ci-local-<suffix>',
        )
    return tag


def keycloak_base_image():
    return re.findall(r'(?m)^FROM (\S+)', (ROOT / 'infra/keycloak/Dockerfile').read_text())[-1]


def compose_model(tag):
    env = {**os.environ, 'DEEPFAKE_IMAGE_TAG': tag}
    env.pop('COMPOSE_PROFILES', None)
    output = subprocess.check_output(
        ['docker', 'compose', '--env-file', str(ROOT / '.env.example'),
         '--profile', '*', 'config', '--format', 'json'],
        cwd=ROOT, env=env, text=True,
    )
    return json.loads(output)


def _posix_rel(path):
    return os.path.relpath(Path(path).resolve(), ROOT.resolve()).replace('\\', '/')


def build_plan(services=(), profiles=(), tag='ci-local', cache_to=False, extra_pulls=()):
    validate_local_tag(tag)
    model = compose_model(tag)
    all_services = model['services']

    selected = []
    seen = set()
    if profiles:
        wanted = set(profiles)
        for name, service in all_services.items():
            svc_profiles = set(service.get('profiles', []))
            if (not svc_profiles or svc_profiles & wanted) and name not in seen:
                selected.append(name)
                seen.add(name)
    for name in services:
        if name not in all_services:
            raise KeyError(f'Unknown Compose service: {name}')
        if name not in seen:
            selected.append(name)
            seen.add(name)

    targets = {}
    pulls = set()
    for name in selected:
        service = all_services[name]
        build = service.get('build')
        image = service['image']
        if build:
            match = IMAGE_RE.match(image)
            if not match:
                raise ValueError(f'Built service {name} has unexpected image {image!r}')
            scope = match.group(1)
            if scope in targets:
                continue
            target = {
                'context': _posix_rel(build['context']),
                'dockerfile': build.get('dockerfile', 'Dockerfile').replace('\\', '/'),
                'tags': [image],
                'cache-from': [f'type=gha,scope={scope}'],
            }
            if build.get('additional_contexts'):
                target['contexts'] = {
                    key: _posix_rel(value)
                    for key, value in build['additional_contexts'].items()
                }
            if cache_to:
                target['cache-to'] = [f'type=gha,mode=max,scope={scope}']
            targets[scope] = target
        else:
            pulls.add(image)

    for item in extra_pulls:
        pulls.add(keycloak_base_image() if item == 'keycloak-base' else item)

    bake = {
        'group': {'default': {'targets': list(targets)}},
        'target': targets,
    }
    return bake, sorted(pulls)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('services', nargs='*', help='Compose service names to include')
    parser.add_argument('--profile', action='append', default=[], help='Compose profile to include')
    parser.add_argument('--tag', default='ci-local', help='Local-only image tag (must start with ci-local)')
    parser.add_argument('--output', type=Path, help='Path to write Buildx Bake JSON')
    parser.add_argument('--pull-file', type=Path, help='Path to write third-party image list')
    parser.add_argument('--built-images-file', type=Path,
                        help='Path to write built local image references (or "-" for stdout)')
    parser.add_argument('--extra-pull', action='append', default=[],
                        help='Extra image to include in pull-file (or "keycloak-base")')
    parser.add_argument('--cache-to', action='store_true', help='Also export type=gha,mode=max cache')
    args = parser.parse_args(argv)

    if not args.services and not args.profile and not args.extra_pull:
        parser.error('Specify at least one service, --profile, or --extra-pull')

    bake, pulls = build_plan(
        services=args.services,
        profiles=args.profile,
        tag=args.tag,
        cache_to=args.cache_to,
        extra_pulls=args.extra_pull,
    )
    if args.output:
        args.output.write_text(json.dumps(bake, indent=2) + '\n', encoding='utf-8')
    if args.pull_file:
        args.pull_file.write_text('\n'.join(pulls) + ('\n' if pulls else ''), encoding='utf-8')
    if args.built_images_file:
        images = [image for target in bake['target'].values() for image in target['tags']]
        if not images:
            raise ValueError('No locally built images matched the requested services/profiles')
        text = '\n'.join(images) + '\n'
        if str(args.built_images_file) == '-':
            sys.stdout.write(text)
        else:
            args.built_images_file.write_text(text, encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
