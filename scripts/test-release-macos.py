#!/usr/bin/env python3
"""Exercise both archive layouts and conditional credential validation offline."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
APPLE = {'APPLE_SIGNING_KEY_P12', 'APPLE_SIGNING_KEY_P12_PASSWORD', 'AC_PASSWORD', 'AC_PROVIDER'}


def load():
    return json.loads(subprocess.check_output(['yq', '.', str(ROOT / '.github/workflows/release.yaml')]))


class MacosTests(unittest.TestCase):
    def test_optional_declarations_and_conditional_validation(self):
        workflow = load()
        call = workflow['on']['workflow_call']
        self.assertEqual(call['inputs']['macos']['type'], 'boolean')
        self.assertIs(call['inputs']['macos']['default'], True)
        for secret in APPLE | {'RELENG_GITHUB_TOKEN'}:
            self.assertIs(call['secrets'][secret]['required'], False)
        self.assertIs(call['secrets']['DATADOG_API_KEY']['required'], True)
        steps = workflow['jobs']['validate-inputs']['steps']
        for name, condition in [('Validate Apple secrets when macos enabled', 'inputs.macos == true'),
                                ('Validate Homebrew token when brew enabled', 'inputs.brew == true')]:
            step = next(s for s in steps if s['name'] == name)
            self.assertEqual(step['if'], condition)
            env = {key: 'true' for key in step['env']}
            self.assertEqual(subprocess.run(['bash', '-c', step['run']], env=env, capture_output=True).returncode, 0)
            for key in env:
                missing = {**env, key: 'false'}
                self.assertNotEqual(subprocess.run(['bash', '-c', step['run']], env=missing, capture_output=True).returncode, 0)

    def test_linux_only_refuses_homebrew_even_with_token(self):
        steps = load()['jobs']['validate-inputs']['steps']
        token = next(s for s in steps if s['name'] == 'Validate Homebrew token when brew enabled')
        guard = next(s for s in steps if s['name'] == 'Validate Homebrew requires macos')
        self.assertLess(steps.index(token), steps.index(guard))
        self.assertEqual(guard['if'], 'inputs.macos == false && inputs.brew == true')
        # Supply the presence boolean, not a token. A valid token must not
        # allow a Linux-only formula to replace the macOS formula.
        result = subprocess.run(['bash', '-c', token['run']], env={'HAS_TOKEN': 'true'}, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run(['bash', '-c', guard['run']], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('macos=false requires brew=false', result.stdout)

    def test_both_layouts_have_exact_authority_and_no_linux_apple_references(self):
        workflow = load()
        binary = workflow['jobs']['goreleaser-binaries']
        self.assertEqual(binary['runs-on'], "${{ inputs.macos && 'macos-latest-xlarge' || 'ubuntu-latest' }}")
        self.assertEqual(binary['permissions'], {'contents': 'read'})
        tools = next(s for s in binary['steps'] if s.get('id') == 'tools')
        self.assertEqual(tools['with']['tools'], "${{ inputs.macos && 'go,gon,syft,goreleaser' || 'go,syft,goreleaser' }}")
        # Resolve only the two explicit macos conditions; every reference must be
        # in a skipped step in the Linux layout, across the entire workflow.
        for macos in (False, True):
            for job in workflow['jobs'].values():
                active = []
                for step in job.get('steps', []):
                    if step.get('if') == ('inputs.macos == true' if not macos else 'inputs.macos == false'):
                        continue
                    active.append(step)
                secrets = set(re.findall(r'secrets\.([A-Z_0-9]+)', json.dumps(active))) & APPLE
                expected = APPLE if macos and job in (workflow['jobs']['validate-inputs'], binary) else set()
                self.assertEqual(secrets, expected)
        linux_run = next(s for s in binary['steps'] if s['name'] == 'Run Linux GoReleaser')
        self.assertEqual(linux_run['if'], 'inputs.macos == false')
        self.assertEqual(set(linux_run['env']), {'GORELEASER_CURRENT_TAG'})

    def test_actual_config_generation_for_both_layouts(self):
        step = next(s for s in load()['jobs']['goreleaser-binaries']['steps'] if s['name'] == 'Generate configs for binaries')
        for macos in (False, True):
            with self.subTest(macos=macos), tempfile.TemporaryDirectory() as directory:
                env = {**os.environ, 'GENERATED_DIR': directory, 'REPO_NAME': 'example', 'GO_MAIN_PACKAGE': './',
                       'BREW_TAP': 'homebrew-baton', 'GITHUB_RELEASE_PRERELEASE': 'false',
                       'MACOS_ENABLED': str(macos).lower()}
                result = subprocess.run(['bash', '-c', step['run']], cwd=ROOT, env=env, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                config = json.loads(subprocess.check_output(['yq', '.', directory + '/.goreleaser.binaries.yaml']))
                self.assertEqual({platform for build in config['builds'] for platform in build['goos']},
                                 {'linux', 'darwin'} if macos else {'linux'})
                self.assertEqual(len(config['builds']), 3 if macos else 1)
                self.assertEqual((Path(directory) / '.gon-amd64.json').exists(), macos)
                self.assertEqual((Path(directory) / '.gon-arm64.json').exists(), macos)
                if not macos:
                    self.assertNotIn('gon', json.dumps(config))
                self.assertTrue(config['checksum']['disable'])
                self.assertEqual(config['sboms'], [{'artifacts': 'archive'}])


if __name__ == '__main__':
    unittest.main()
