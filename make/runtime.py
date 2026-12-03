"""Run named NMRNet deployments with the shared Compose lifecycle."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from make.bootstrap.acquisition.tools.work import checkout_image_lease

# repo-check: script-owned-checkout -- Operate the checkout containing this launcher, independent of the caller's directory or Git environment.
ROOT = Path(__file__).resolve().parents[1]


class Runtime:
    def __init__(self, host, deployment):
        if not host:
            raise ValueError('Select a local Docker host socket explicitly for runtime operations')

        self.environment = {
            key: value
            for (key, value) in os.environ.items()
            if
            not key.startswith(('COMPOSE_', 'BUILDX_')) and
            (key not in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'))
        }

        self.docker = ['docker', '--host', host]
        self.deployment = deployment
        self.directory = ROOT / 'deployments' / deployment

        if deployment and (not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment) or not self.directory.is_dir()):
            raise ValueError(f'Cannot select DEPLOYMENT={deployment!r}: choose an existing deployments directory')

    def run(self, command, **kwargs):
        try:
            return subprocess.run(command, cwd=ROOT, env=self.environment, check=True, **kwargs)
        except subprocess.CalledProcessError as error:
            if error.stderr:
                print(error.stderr, file=sys.stderr, end='')

            raise

    def compose(self):
        if not self.deployment:
            raise ValueError('Select DEPLOYMENT explicitly for Compose operations')

        command = self.docker + [
            'compose',
            '--project-directory',
            str(ROOT),
            '--env-file',
            '/dev/null',
            '-f',
            str(ROOT / 'compose/inference.yaml'),
            '-f',
            str(self.directory / 'compose.yaml'),
        ]

        command += ['-f', str(ROOT / 'compose/provider.yaml'), '-f', str(self.directory / 'provider.yaml')]

        return command

    def config(self):
        return json.loads(
            self.run(self.compose() + ['config', '--format', 'json'], capture_output=True, text=True).stdout
        )

    def containers(self, plan):
        identifiers = self.run(
            self.compose() + ['ps', '--all', '--quiet'],
            capture_output=True,
            text=True
        ).stdout.split()

        if not identifiers:
            return []

        containers = json.loads(
            self.run(self.docker + ['container', 'inspect', *identifiers], capture_output=True, text=True).stdout
        )

        for container in containers:
            labels = container['Config']['Labels']

            if (
                (labels.get('com.docker.compose.project.working_dir') != str(ROOT)) or
                (
                    labels.get('com.docker.compose.project') != plan['name']
                )
            ):
                raise ValueError(f'Cannot change {plan["name"]!r}: container {container["Id"]} belongs to another checkout or project')

        return containers

    def up(self):
        with checkout_image_lease(ROOT, exclusive=True):
            self._up()

    def _up(self):
        plan = self.config()
        command = self.compose()

        selected = self.run(
            [
                sys.executable,
                '-B',
                str(ROOT / 'make/images.py'),
                'selected',
                '--engine',
                self.docker[2],
                '--profile',
                'provider',
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()

        containers = self.containers(plan)

        providers = [
            container['Id']
            for container in containers
            if container['Config']['Labels'].get('com.docker.compose.service') == 'provider'
        ]

        if len(providers) > 1:
            raise ValueError('Cannot replace the workers: more than one provider owns the selected deployment')

        if (not providers) and containers:
            raise RuntimeError('Cannot replace workers: the provider is absent, so SDK retirement is unconfirmed; inspect the retained services')

        # The selected image admits the exact config, signer, endpoints and model
        # declarations before the incumbent provider receives a stop request.
        roles = ('provider', 'prediction', 'reader', 'smiles')

        images = [plan['services'][role]['image'] for role in roles]

        inspected = json.loads(
            self.run(self.docker + ['image', 'inspect', *images], capture_output=True, text=True).stdout
        )

        if inspected[0]['Id'] != selected:
            raise ValueError('Cannot start NMRNet: the Compose provider image differs from the latest successful build for this engine')

        (reader, smiles) = [image['Id'] for image in inspected[2:]]

        if reader != smiles:
            raise ValueError('Cannot start NMRNet: reader and SMILES must use the same declared geometry image')

        self.run(
            command
            + ['run', '--rm', '--no-deps', '-T', 'provider', *plan['services']['provider']['command'], '--check-config']
        )

        for role in ('prediction', 'reader', 'smiles'):
            self.run(
                command + ['run', '--rm', '--no-deps', '-T', role, *plan['services'][role]['command'], '--check-config']
            )

        if providers:
            provider = providers[0]

            self.run(self.docker + ['stop', '--signal', 'SIGTERM', '--timeout', '-1', provider])

            state = json.loads(
                self.run(
                    self.docker + ['container', 'inspect', '--format', '{{json .State}}', provider],
                    capture_output=True,
                    text=True,
                ).stdout
            )

            if state['Running'] or (state['ExitCode'] != 0):
                raise RuntimeError(f'Cannot replace the workers: provider {provider} did not confirm SDK retirement; {state["ExitCode"]=}')

        try:
            self.run(command + ['up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '150'])
        except subprocess.CalledProcessError as error:
            error.add_note(
                'Startup did not confirm readiness. The old provider may already be retired and replacement services may exist. Use make status and make logs with the same DEPLOYMENT/DOCKER_CONTEXT; preserve volumes and resolve the reported failure before retrying up. No rollback was attempted.'
            )

            raise

    def down(self):
        with checkout_image_lease(ROOT, exclusive=True):
            self._down()

    def _down(self):
        command = self.compose()
        containers = self.containers(self.config())

        providers = [
            container['Id']
            for container in containers
            if container['Config']['Labels'].get('com.docker.compose.service') == 'provider'
        ]

        if len(providers) > 1:
            raise ValueError('Cannot stop NMRNet: more than one provider owns the selected deployment')

        if (not providers) and containers:
            raise RuntimeError('Cannot stop NMRNet workers: the provider is absent, so SDK retirement is unconfirmed; inspect the retained services')

        for provider in providers:
            self.run(self.docker + ['stop', '--signal', 'SIGTERM', '--timeout', '-1', provider])

            state = json.loads(
                self.run(
                    self.docker + ['container', 'inspect', '--format', '{{json .State}}', provider],
                    capture_output=True,
                    text=True,
                ).stdout
            )

            if state['Running'] or (state['ExitCode'] != 0):
                raise RuntimeError(f'Cannot stop workers: provider {provider} did not confirm SDK retirement; {state["ExitCode"]=}')

        self.run(command + ['down'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument('action', choices=('up', 'down', 'config', 'status', 'logs'))
    parser.add_argument('--host', required=True)
    parser.add_argument('--deployment', required=True)
    options = parser.parse_args()
    runtime = Runtime(options.host, options.deployment)

    if options.action == 'config':
        print(json.dumps(runtime.config(), indent=2))
    elif options.action == 'status':
        runtime.run(runtime.compose() + ['ps', '--all'])
    elif options.action == 'logs':
        runtime.run(runtime.compose() + ['logs', '--follow', '--tail', '100'])
    else:
        getattr(runtime, options.action)()


if __name__ == '__main__':
    main()
