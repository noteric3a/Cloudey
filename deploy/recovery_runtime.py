"""Record the running database and cache and select their images for recovery."""

import json
import re
import sys


IMAGE_DIGEST = r'[a-f0-9]{64}'
BACKENDS = (
    ('db', 'mariadb', 'Database image ', 'DB_IMAGE='),
    ('cache', 'redis', 'Cache image ', 'CACHE_IMAGE='),
)


def pinned_image(reference, repository):
    return bool(re.fullmatch(rf'{repository}:[A-Za-z0-9_.-]+@sha256:{IMAGE_DIGEST}', reference))


def observed_backends(containers, *, project='ee-clouddrive-production'):
    if not isinstance(containers, list) or len(containers) != len(BACKENDS):
        raise ValueError('Expected one running database and one running cache container.')
    observed = []
    for container, (role, repository, _, _) in zip(containers, BACKENDS, strict=True):
        config, state = container['Config'], container['State']
        labels = config['Labels']
        if (labels.get('com.docker.compose.project') != project
                or labels.get('com.docker.compose.service') != role
                or state.get('Running') is not True or state.get('Paused') is not False):
            raise ValueError(f'The {role} container must be running in the expected project.')
        container_id, reference, image_id = container['Id'], config['Image'], container['Image']
        if (not re.fullmatch(IMAGE_DIGEST, container_id) or not pinned_image(reference, repository)
                or not re.fullmatch('sha256:' + IMAGE_DIGEST, image_id)):
            raise ValueError(f'The {role} container must use a digest-pinned {repository} image.')
        observed.extend((container_id, reference, image_id))
    if observed[0] == observed[3]:
        raise ValueError('Database and cache containers must be distinct.')
    return observed


def select_backends(lines):
    lines = [line.rstrip('\n') for line in lines]
    has_runtime_pins = any(line.startswith(runtime.rstrip()) for line in lines for _, _, runtime, _ in BACKENDS)
    images = []
    for role, repository, runtime, legacy in BACKENDS:
        prefix = runtime if has_runtime_pins else legacy
        values = [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]
        if len(values) != 1 or not pinned_image(values[0], repository):
            raise ValueError(f'Expected one digest-pinned {role} image in the recovery metadata.')
        images.append(values[0])
    return images


if __name__ == '__main__':
    try:
        command, = sys.argv[1:]
        if command == 'observe':
            values = observed_backends(json.load(sys.stdin))
        elif command == 'select':
            values = select_backends(sys.stdin)
        else:
            raise ValueError('Use the observe or select command.')
    except (AttributeError, KeyError, TypeError):
        raise SystemExit('Invalid CloudDrive recovery runtime metadata.') from None
    except json.JSONDecodeError:
        raise SystemExit('Invalid running container metadata.') from None
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print(*values)
