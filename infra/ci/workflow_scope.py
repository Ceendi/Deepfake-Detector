"""Path selection within always-triggered workflows; an unreadable list runs everything."""

import fnmatch
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

NON_DETECTOR_IMAGES = (
    'gateway',
    'eureka-server',
    'orchestrator',
    'file-service',
    'frontend',
    'keycloak',
    'postgres',
    'keycloak-config-cli',
    'alloy',
)
DETECTOR_IMAGES = ('audio-detector', 'video-detector')
ALL_CUSTOM_IMAGES = NON_DETECTOR_IMAGES + DETECTOR_IMAGES

# Changes to any of these run every custom image, all upstream images, config scan and SBOM.
PR_FULL_PATTERNS = (
    'docker-compose.yml',
    '.env.example',
    'infra/security/**',
    'infra/ci/**',
    '.github/workflows/**',
    'scripts/**',
)

# Per-image build and verification inputs (must stay synchronized with docker-compose.yml).
PR_IMAGE_PATTERNS = {
    'gateway': ('gateway/**',),
    'eureka-server': ('eureka-server/**',),
    'orchestrator': ('orchestrator/**',),
    'file-service': ('file-service/**',),
    'frontend': ('frontend/**',),
    'keycloak': ('infra/keycloak/Dockerfile', 'frontend/**'),
    'postgres': ('infra/postgres/**',),
    'keycloak-config-cli': ('infra/keycloak-config-cli/**',),
    'alloy': ('infra/alloy/**',),
    'audio-detector': (
        'audio-detector/**',
        'detector-runtime/**',
        'orchestrator/src/test/resources/contracts/**',
    ),
    'video-detector': (
        'video-detector/**',
        'detector-runtime/**',
    ),
}

# Changes outside individual custom images that still affect Trivy config scan or SBOM.
PR_CONFIG_SBOM_PATTERNS = (
    'Dockerfile',
    '**/Dockerfile',
    'infra/**',
    'tools/**',
    '**/pom.xml',
    '**/package-lock.json',
    '**/uv.lock',
    '**/requirements*.txt',
)


def _matches(paths, patterns):
    return any(fnmatch.fnmatchcase(path, pattern)
               for path in paths for pattern in patterns)


def selected(paths, patterns):
    return not paths or _matches(paths, patterns)


def pr_image_scope(paths):
    """Select which custom images, upstream images, and repo scans a PR needs."""
    if not paths or _matches(paths, PR_FULL_PATTERNS):
        return {
            'non_detectors': list(NON_DETECTOR_IMAGES),
            'detectors': list(DETECTOR_IMAGES),
            'upstream': True,
            'config_and_sbom': True,
        }
    non_detectors = [
        image for image in NON_DETECTOR_IMAGES
        if _matches(paths, PR_IMAGE_PATTERNS[image])
    ]
    detectors = [
        image for image in DETECTOR_IMAGES
        if _matches(paths, PR_IMAGE_PATTERNS[image])
    ]
    config_and_sbom = bool(non_detectors or detectors) or _matches(paths, PR_CONFIG_SBOM_PATTERNS)
    return {
        'non_detectors': non_detectors,
        'detectors': detectors,
        'upstream': False,
        'config_and_sbom': config_and_sbom,
    }


def pr_image_outputs(paths, *, now=None):
    plan = pr_image_scope(paths)
    day = (now or datetime.now(timezone.utc)).strftime('%Y-%m-%d')
    return {
        'non_detectors': json.dumps(plan['non_detectors']),
        'has_non_detectors': str(bool(plan['non_detectors'])).lower(),
        'detectors': json.dumps(plan['detectors']),
        'has_detectors': str(bool(plan['detectors'])).lower(),
        'upstream': str(plan['upstream']).lower(),
        'config_and_sbom': str(plan['config_and_sbom']).lower(),
        'trivy_day': day,
    }


if __name__ == '__main__':
    paths = [line.strip() for line in sys.stdin if line.strip()]
    if sys.argv[1] == '--pr-images':
        for key, value in pr_image_outputs(paths).items():
            print(f'{key}={value}')
    else:
        patterns = json.loads(Path(__file__).with_name('workflow_paths.json').read_text())
        print('run=' + str(selected(paths, patterns[sys.argv[1]])).lower())
