#!/usr/bin/env python3
"""Execute the workflow's JavaScript boundaries, not a second implementation."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = json.loads(subprocess.check_output(['yq', '.', str(ROOT / '.github/workflows/release.yaml')]))
HARNESS = r'''
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const context = {repo: {owner: 'ConductorOne', repo: 'example'}, runId: 123, sha: 'verified-source'};
for (const key of ['ACTIONS_ID_TOKEN_REQUEST_URL','ACTIONS_ID_TOKEN_REQUEST_TOKEN']) delete process.env[key];
Object.assign(process.env, input.env);
const calls = [];
const core = {
  getIDToken: async (audience) => {
    calls.push(['oidc', audience]);
    if (input.tokenError) throw new Error(input.tokenError);
    return 'synthetic-token';
  },
  setSecret: () => calls.push(['masked'])
};
const github = {rest: {actions: {
  getArtifact: async ({artifact_id}) => { calls.push(['artifact', artifact_id]); return {data: input.artifacts[artifact_id]}; },
  listJobsForWorkflowRunAttempt: async ({attempt_number}) => {
    calls.push(['attempt', attempt_number]);
    return {data: {total_count: 1, jobs: [{steps: [{name: 'Publication started', conclusion: input.published ? 'success' : 'skipped'}]}]}};
  }
}}};
(async () => {
  let error = null;
  try { await new (Object.getPrototypeOf(async function(){}).constructor)('core', 'github', 'context', input.script)(core, github, context); }
  catch (caught) { error = caught.message; }
  console.log(JSON.stringify({error, calls}));
})();
'''


def step(job, name):
    return next(item for item in WORKFLOW['jobs'][job]['steps'] if item.get('name') == name)


def invoke(script, **values):
    result = subprocess.run(['node', '-e', HARNESS], input=json.dumps({'script': script, 'env': {}, **values}), text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


class BoundaryTests(unittest.TestCase):
    def test_binary_handoff_optional_formula_argument_path(self):
        script = step('goreleaser-binaries', 'Prepare binary handoff')['run']
        for brew in (False, True):
            with self.subTest(brew=brew), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / '_workflows').symlink_to(ROOT, target_is_directory=True)
                dist = root / '_caller/dist'
                dist.mkdir(parents=True)
                for platform, extension in (('darwin-amd64', 'zip'), ('darwin-arm64', 'zip'),
                                             ('linux-amd64', 'tar.gz'), ('linux-arm64', 'tar.gz')):
                    name = f'example-v1.2.3-{platform}.{extension}'
                    (dist / name).write_text('archive')
                    (dist / (name + '.sbom.json')).write_text(json.dumps({'spdxVersion': 'SPDX-2.3', 'name': name}))
                (dist / 'CHANGELOG.md').write_text('notes')
                if brew:
                    formula = dist / 'homebrew/Formula/example.rb'
                    formula.parent.mkdir(parents=True)
                    formula.write_text('formula')
                env = {**os.environ, 'REPO_NAME': 'example', 'RELEASE_TAG': 'v1.2.3',
                       'BREW_ENABLED': str(brew).lower(), 'GITHUB_OUTPUT': str(root / 'outputs')}
                result = subprocess.run(['bash', '-c', script], cwd=root, env=env, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((root / '_handoff/example.rb').exists(), brew)
                self.assertRegex((root / 'outputs').read_text(), r'^handoff_sha256=[0-9a-f]{64}\n$')

    def test_negative_and_positive_oidc_controls(self):
        for job in ('release-preflight', 'goreleaser-binaries', 'goreleaser-windows', 'goreleaser-docker'):
            script = step(job, 'Assert no signing identity')['with']['script']
            result = invoke(script, tokenError='Unable to get ACTIONS_ID_TOKEN_REQUEST_URL env variable')
            self.assertIsNone(result['error'])
            self.assertEqual(len(result['calls']), 1)
            for key in ('ACTIONS_ID_TOKEN_REQUEST_URL', 'ACTIONS_ID_TOKEN_REQUEST_TOKEN'):
                self.assertIsNotNone(invoke(script, env={key: 'synthetic'})['error'])
            self.assertIsNotNone(invoke(script)['error'], 'unexpected successful token must fail')
            self.assertIsNotNone(invoke(script, tokenError='unrelated transport failure')['error'])
        script = step('publish-release-manifest', 'Assert signing identity is available')['with']['script']
        result = invoke(script, env={'ACTIONS_ID_TOKEN_REQUEST_URL': 'synthetic', 'ACTIONS_ID_TOKEN_REQUEST_TOKEN': 'synthetic'})
        self.assertIsNone(result['error'])
        self.assertEqual(result['calls'], [['oidc', 'gw6-isolation-probe'], ['masked']])
        self.assertIsNotNone(invoke(script)['error'])

    def test_identity_options_and_rerun_matrix(self):
        script = step('publish-release-manifest', 'Validate artifact identities and recovery boundary')['with']['script']
        for msi in (False, True):
            for docker in (False, True):
                for lambda_ in (False, True):
                    env = {'GITHUB_RUN_ATTEMPT': '2', 'BINARIES_ID': '10', 'WINDOWS_ID': '11' if msi else '',
                           'DOCKER_ID': '12' if docker or lambda_ else '', 'MSI_ENABLED': str(msi).lower(),
                           'PUBLIC_IMAGE': str(docker).lower(), 'LAMBDA_IMAGE': str(lambda_).lower()}
                    artifacts = {str(id_): {'name': f'gw6-{producer}-1', 'expired': False,
                        'workflow_run': {'id': 123, 'head_sha': 'verified-source'}}
                        for id_, producer in ((10, 'binaries'), (11, 'windows'), (12, 'docker'))}
                    result = invoke(script, env=env, artifacts=artifacts)
                    self.assertIsNone(result['error'], result)
                    self.assertEqual([call[1] for call in result['calls'] if call[0] == 'artifact'],
                                     [10] + ([11] if msi else []) + ([12] if docker or lambda_ else []))
                    self.assertIsNotNone(invoke(script, env=env, artifacts=artifacts, published=True)['error'])
                    for bad in ('', '0', '-1', '1,2', 'unsafe', '9007199254740992'):
                        self.assertIsNotNone(invoke(script, env={**env, 'BINARIES_ID': bad}, artifacts=artifacts)['error'])
                    for field, value in (('name', 'gw6-windows-1'), ('name', 'gw6-binaries-3'), ('expired', True),
                                         ('workflow_run', {'id': 999, 'head_sha': 'verified-source'}),
                                         ('workflow_run', {'id': 123, 'head_sha': 'false-source'})):
                        changed = {**artifacts, '10': {**artifacts['10'], field: value}}
                        self.assertIsNotNone(invoke(script, env=env, artifacts=changed)['error'])
                    if not msi:
                        self.assertIsNotNone(invoke(script, env={**env, 'WINDOWS_ID': '11'}, artifacts=artifacts)['error'])
                    else:
                        self.assertIsNotNone(invoke(script, env={**env, 'WINDOWS_ID': '10'}, artifacts=artifacts)['error'])


if __name__ == '__main__':
    unittest.main()
