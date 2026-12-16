#!/usr/bin/env python3
"""Release isolation lint with a negative control for every enforced rule."""
import copy
import json
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent.parent
BUILD_JOBS = ('release-preflight', 'goreleaser-binaries', 'goreleaser-windows', 'goreleaser-docker')
PERMISSIONS = {
    'validate-inputs': {'contents': 'read'},
    'determine-workflows-ref': {'actions': 'read', 'contents': 'read'},
    **{name: {'contents': 'read'} for name in BUILD_JOBS},
    'publish-release-manifest': {'actions': 'read', 'contents': 'write', 'id-token': 'write'},
    'verify-release': {'contents': 'read', 'id-token': 'write'},
    'record-registry-api': {'contents': 'read', 'id-token': 'write'},
    'notify-release-failure': {'contents': 'read', 'actions': 'read', 'checks': 'read'},
}
SECRETS = {name: set() for name in PERMISSIONS}
SECRETS.update({
    # Existence only. Credential values never enter validation.
    'validate-inputs': {'GORELEASER_PRO_KEY', 'RELENG_GITHUB_TOKEN',
                        'APPLE_SIGNING_KEY_P12', 'APPLE_SIGNING_KEY_P12_PASSWORD', 'AC_PASSWORD', 'AC_PROVIDER'},
    'goreleaser-binaries': {'APPLE_SIGNING_KEY_P12', 'APPLE_SIGNING_KEY_P12_PASSWORD', 'AC_PASSWORD', 'AC_PROVIDER'},
    'goreleaser-windows': {'GORELEASER_PRO_KEY'},
    'publish-release-manifest': {'RELENG_GITHUB_TOKEN'},
    'notify-release-failure': {'DATADOG_API_KEY'},
})
DENIAL_PROBE = "Unable to get ACTIONS_ID_TOKEN_REQUEST_URL env variable"


def load():
    return json.loads(subprocess.check_output(['yq', '.', str(ROOT / '.github/workflows/release.yaml')]))


def expanded_run_source(run):
    """Follow static pinned-tree script references so a wrapper cannot hide a build."""
    pending = [run]
    seen = set()
    sources = []
    while pending:
        source = pending.pop()
        sources.append(source)
        for path in re.findall(r'(?<![A-Za-z0-9_./-])(?:\./|_workflows/)?(scripts/[A-Za-z0-9_.-]+\.(?:sh|py))', source):
            if path not in seen and (ROOT / path).is_file():
                seen.add(path)
                pending.append((ROOT / path).read_text())
    return '\n'.join(sources)


def layout_errors(workflow, macos):
    result = set()
    for name, job in workflow.get('jobs', {}).items():
        active = {**job, 'steps': [step for step in job.get('steps', []) if step.get('if') !=
                                  ('inputs.macos == false' if macos else 'inputs.macos == true')]}
        expected = SECRETS.get(name, set()).copy()
        if not macos:
            expected -= {'APPLE_SIGNING_KEY_P12', 'APPLE_SIGNING_KEY_P12_PASSWORD', 'AC_PASSWORD', 'AC_PROVIDER'}
        # Include inherited environment and all job fields, not just steps.
        # A known secret moved to job.env must not disappear from this check.
        actual = set(re.findall(r'secrets\.([A-Z_0-9]+)', json.dumps([workflow.get('env', {}), active])))
        if actual != expected:
            result.add('layout job secrets')
    return result


def errors(workflow):
    result = set()
    if workflow.get('permissions') != {}:
        result.add('workflow permissions')
    if re.search(r'secrets\.', json.dumps(workflow.get('env', {}))):
        result.add('workflow secret environment')
    for macos in (False, True):
        result.update(layout_errors(workflow, macos))
    jobs = workflow.get('jobs', {})
    if set(jobs) != set(PERMISSIONS):
        result.add('job inventory')
    for name, job in jobs.items():
        if job.get('permissions') != PERMISSIONS.get(name):
            result.add('job permissions')
        # Credentials (including presence tests) belong in gated steps only.
        # Job-level values are inherited by every step in both layouts.
        if re.search(r'secrets\.', json.dumps(job.get('env', {}))):
            result.add('job secret environment')
        secrets = set(re.findall(r'secrets\.([A-Z_0-9]+)', json.dumps(job)))
        if secrets != SECRETS.get(name):
            result.add('job secrets')
        steps = job.get('steps', [])
        if name in BUILD_JOBS:
            raw = json.dumps(job)
            if re.search(r'github\.token|secrets\.RELENG_GITHUB_TOKEN|aws-actions/|cosign', raw, re.I):
                result.add('build authority')
            probe = [index for index, step in enumerate(steps) if step.get('name') == 'Assert no signing identity']
            caller = [index for index, step in enumerate(steps) if step.get('with', {}).get('path') == '_caller']
            if len(probe) != 1 or not caller or probe[0] >= caller[0]:
                result.add('build probe')
            else:
                step = steps[probe[0]]
                script = step.get('with', {}).get('script', '')
                if step.get('if') or step.get('continue-on-error') or step.get('uses') != 'actions/github-script@3a2844b7e9c422d3c10d287c895573f7108da1b3' or any(value not in script for value in ('ACTIONS_ID_TOKEN_REQUEST_URL', 'ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'core.getIDToken', DENIAL_PROBE)):
                    result.add('build probe')
        for step in steps:
            uses = step.get('uses', '')
            if uses.startswith('actions/checkout@') and step.get('with', {}).get('persist-credentials') is not False:
                result.add('checkout credentials')
            if re.search(r'cache@|cache-(from|to)|type=gha', json.dumps(step)):
                result.add('release cache')
            if uses.startswith('docker/setup-qemu-action@') and step.get('with', {}).get('cache-image') is not False:
                result.add('qemu cache')
            if job.get('permissions', {}).get('id-token') == 'write':
                run = step.get('run', '')
                executed = expanded_run_source(run)
                if re.search(r'goreleaser\s+(?:release|build)|docker\s+buildx\s+build|go\s+(?:generate|install)', executed, re.I) or step.get('working-directory', '').startswith(('_caller', '_connector')) or uses.startswith(('./_caller', './_connector')):
                    result.add('privileged execution')
                if '${{' in run:
                    result.add('privileged interpolation')
            if name == 'validate-inputs':
                for secret in re.findall(r'secrets\.([A-Z_0-9]+)', json.dumps(step)):
                    presence = "${{ secrets." + secret + " != '' }}"
                    if presence not in step.get('env', {}).values() or len(re.findall(r'secrets\.' + secret + r'\b', json.dumps(step))) != 1:
                        result.add('secret existence only')
    signer = jobs.get('publish-release-manifest', {}).get('steps', [])
    if not signer or signer[-1].get('name') != 'Publish Homebrew formula' or signer[-1].get('env', {}).get('FORMULA_FILE') != '${{ github.workspace }}/_verified/binaries/${{ github.event.repository.name }}.rb':
        result.add('homebrew boundary')
    lookup = [name for name, job in jobs.items() if any(step.get('id') == 'github-release' for step in job.get('steps', []))]
    if lookup != ['determine-workflows-ref']:
        result.add('trusted release lookup')
    return result


class IsolationTests(unittest.TestCase):
    def test_workflow(self):
        self.assertEqual(errors(load()), set())

    def test_exact_authority_in_both_macos_layouts(self):
        workflow = load()
        for macos in (False, True):
            self.assertEqual(layout_errors(workflow, macos), set(), macos)
            for name, job in workflow['jobs'].items():
                self.assertEqual(job['permissions'], PERMISSIONS[name])

    def test_inherited_secret_environment_negative_controls(self):
        # Reusing an already permitted name evades a whole-job union check.
        for secret in SECRETS['goreleaser-binaries']:
            with self.subTest(secret=secret):
                changed = load()
                changed['jobs']['goreleaser-binaries']['env'][secret] = '${{ secrets.' + secret + ' }}'
                self.assertIn('layout job secrets', layout_errors(changed, False))
                self.assertIn('job secret environment', errors(changed))
        for secret in SECRETS['validate-inputs']:
            for scope in ('workflow', 'job'):
                with self.subTest(secret=secret, scope=scope):
                    changed = load()
                    target = changed if scope == 'workflow' else changed['jobs']['validate-inputs']
                    target.setdefault('env', {})['RAW_CREDENTIAL'] = '${{ secrets.' + secret + ' }}'
                    self.assertIn(scope + ' secret environment', errors(changed))
                    # Both layouts must include an inherited workflow environment.
                    if scope == 'workflow':
                        for macos in (False, True):
                            self.assertIn('layout job secrets', layout_errors(changed, macos))

    def test_negative_controls_per_rule(self):
        mutations = {
            'workflow permissions': lambda w: w.update(permissions={'contents': 'write'}),
            'workflow secret environment': lambda w: w['env'].update(KEY='${{ secrets.AC_PASSWORD }}'),
            'job secret environment': lambda w: w['jobs']['validate-inputs'].update(env={'KEY': '${{ secrets.AC_PASSWORD }}'}),
            'layout job secrets': lambda w: w['jobs']['goreleaser-binaries']['env'].update(AC_PASSWORD='${{ secrets.AC_PASSWORD }}'),
            'job inventory': lambda w: w['jobs'].update(unknown={}),
            'job permissions': lambda w: w['jobs']['goreleaser-binaries']['permissions'].update({'id-token': 'write'}),
            'job secrets': lambda w: w['jobs']['goreleaser-docker']['steps'].append({'env': {'KEY': '${{ secrets.RELENG_GITHUB_TOKEN }}'}}),
            'build authority': lambda w: w['jobs']['release-preflight']['steps'].append({'env': {'GH_TOKEN': '${{ github.token }}'}}),
            'build probe': lambda w: w['jobs']['goreleaser-windows']['steps'].pop(1),
            'checkout credentials': lambda w: w['jobs']['verify-release']['steps'][0]['with'].update({'persist-credentials': True}),
            'release cache': lambda w: w['jobs']['goreleaser-docker']['steps'].append({'uses': 'actions/cache@untrusted'}),
            'qemu cache': lambda w: next(step for step in w['jobs']['goreleaser-docker']['steps'] if step.get('name') == 'Set up QEMU')['with'].update({'cache-image': True}),
            'privileged execution': lambda w: w['jobs']['publish-release-manifest']['steps'].append({'run': 'go generate ./...'}),
            'privileged interpolation': lambda w: w['jobs']['record-registry-api']['steps'].append({'run': 'echo "${{ inputs.tag }}"'}),
            'secret existence only': lambda w: next(step for step in w['jobs']['validate-inputs']['steps'] if step.get('name') == 'Validate GORELEASER_PRO_KEY when msi enabled')['env'].update(HAS_KEY='${{ secrets.GORELEASER_PRO_KEY }}'),
            'homebrew boundary': lambda w: w['jobs']['publish-release-manifest']['steps'][-1]['env'].update(FORMULA_FILE='_caller/dist/formula.rb'),
            'trusted release lookup': lambda w: w['jobs']['release-preflight']['steps'].append({'id': 'github-release'}),
        }
        for rule, mutate in mutations.items():
            changed = copy.deepcopy(load())
            mutate(changed)
            with self.subTest(rule=rule):
                self.assertIn(rule, errors(changed))
        # Every job has exact grants and secrets; each unexpected grant must fail.
        for job in PERMISSIONS:
            changed = load()
            changed['jobs'][job]['permissions']['packages'] = 'write'
            self.assertIn('job permissions', errors(changed))
        for command in ('goreleaser release', 'docker buildx build .', 'go generate ./...', 'go install module@latest',
                        'bash _workflows/scripts/build-release-images.sh'):
            changed = load()
            changed['jobs']['publish-release-manifest']['steps'].append({'run': command})
            self.assertIn('privileged execution', errors(changed))

    def test_signing_scripts_are_once_and_trusted(self):
        for name in ('sign-release-files.sh', 'push-release-image.sh', 'finalize-release.sh'):
            source = (ROOT / 'scripts' / name).read_text().replace('\\\n', ' ')
            self.assertNotIn('cosign-retry.sh', source)
            for line in source.splitlines():
                if re.search(r'cosign (sign|sign-blob|attest|attest-blob) ', line):
                    self.assertIn('run-once.sh cosign', line)
                    self.assertIn('--fulcio-auth-flow=token', line)
                    self.assertIn('--oidc-provider=github-actions', line)
            self.assertNotRegex(source, r'goreleaser|docker buildx build|go generate|go install')
        signer = load()['jobs']['publish-release-manifest']['steps']
        names = [step['name'] for step in signer]
        self.assertLess(names.index('Verify complete handoffs before use'), names.index('Checkout caller repo as data'))
        self.assertLess(names.index('Generate predicates and sign verified archives'), names.index('Publication started'))
        self.assertLess(names.index('Publication started'), names.index('Configure Lambda ECR AWS credentials via OIDC'))
        self.assertEqual(names[-1], 'Publish Homebrew formula')


if __name__ == '__main__':
    unittest.main()
