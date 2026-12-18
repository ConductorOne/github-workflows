#!/usr/bin/env python3
"""Execute the workflow's JavaScript boundaries, not a second implementation."""
import copy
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
    if (input.historyError) throw new Error(input.historyError);
    return {data: input.history};
  }
}}};
(async () => {
  let error = null;
  const trustedRequire = path => {
    if (path !== './_workflows/scripts/release-recovery.cjs') throw new Error('Unexpected module');
    return require(input.root + '/scripts/release-recovery.cjs');
  };
  try { await new (Object.getPrototypeOf(async function(){}).constructor)('core', 'github', 'context', 'require', input.script)(core, github, context, trustedRequire); }
  catch (caught) { error = caught.message; }
  console.log(JSON.stringify({error, calls}));
})();
'''


def step(job, name):
    return next(item for item in WORKFLOW['jobs'][job]['steps'] if item.get('name') == name)


def recovery_history():
    names = [item['name'] for item in WORKFLOW['jobs']['publish-release-manifest']['steps']]
    failure = names.index('Generate predicates and sign verified archives') + 1
    steps = [{'number': 1, 'name': 'Set up job', 'status': 'completed', 'conclusion': 'success'}]
    for index, name in enumerate(names, 1):
        steps.append({'number': index + 1, 'name': name, 'status': 'completed',
                      'conclusion': 'success' if index < failure else 'failure' if index == failure else 'skipped'})
    steps.extend([{'number': len(steps) + 10, 'name': 'Post Checkout connector workflows',
                   'status': 'completed', 'conclusion': 'success'},
                  {'number': len(steps) + 11, 'name': 'Complete job', 'status': 'completed', 'conclusion': 'success'}])
    return {'total_count': 1, 'jobs': [{'id': 456, 'run_id': 123, 'run_attempt': 1,
            'name': 'release / publish-release-manifest', 'status': 'completed', 'conclusion': 'failure', 'steps': steps}]}


def invoke(script, **values):
    result = subprocess.run(['node', '-e', HARNESS], input=json.dumps({
        'script': script, 'env': {}, 'root': str(ROOT), 'history': recovery_history(), **values}),
        text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


class BoundaryTests(unittest.TestCase):
    def test_binary_handoff_excludes_formula_in_both_layouts(self):
        script = step('goreleaser-binaries', 'Prepare binary handoff')['run']
        for formula_present, macos in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(formula_present=formula_present, macos=macos), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / '_workflows').symlink_to(ROOT, target_is_directory=True)
                dist = root / '_caller/dist'
                dist.mkdir(parents=True)
                for platform, extension in (('darwin-amd64', 'zip'), ('darwin-arm64', 'zip'),
                                             ('linux-amd64', 'tar.gz'), ('linux-arm64', 'tar.gz')):
                    if platform.startswith('darwin') and not macos:
                        continue
                    name = f'example-v1.2.3-{platform}.{extension}'
                    (dist / name).write_text('archive')
                    (dist / (name + '.sbom.json')).write_text(json.dumps({'spdxVersion': 'SPDX-2.3', 'name': name}))
                (dist / 'CHANGELOG.md').write_text('notes')
                if formula_present:
                    formula = dist / 'homebrew/Formula/example.rb'
                    formula.parent.mkdir(parents=True)
                    formula.write_text('formula')
                env = {**os.environ, 'REPO_NAME': 'example', 'RELEASE_TAG': 'v1.2.3',
                       'MACOS_ENABLED': str(macos).lower(),
                       'GITHUB_OUTPUT': str(root / 'outputs')}
                result = subprocess.run(['bash', '-c', script], cwd=root, env=env, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((root / '_handoff/example.rb').exists())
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

    def test_recovery_step_inventory_matches_workflow(self):
        actual = subprocess.check_output(['node', '-e',
            'console.log(JSON.stringify(require("./scripts/release-recovery.cjs").signerSteps))'], cwd=ROOT)
        self.assertEqual(json.loads(actual), [item['name'] for item in WORKFLOW['jobs']['publish-release-manifest']['steps']])

    def test_recovery_refuses_incomplete_or_unsafe_history_before_artifact_access(self):
        script = step('publish-release-manifest', 'Validate artifact identities and recovery boundary')['with']['script']
        def mutate(change):
            history = recovery_history()
            change(history, history['jobs'][0], history['jobs'][0]['steps'])
            return history
        fixtures = {
            'null response': None, 'array response': [], 'empty response': {},
            'missing jobs': {'total_count': 1}, 'empty jobs': {'total_count': 0, 'jobs': []},
            'truncated jobs': mutate(lambda h, j, s: h.update(total_count=2)),
            'unbounded jobs': mutate(lambda h, j, s: h.update(total_count=101)),
            'wrong run': mutate(lambda h, j, s: j.update(run_id=999)),
            'future attempt': mutate(lambda h, j, s: j.update(run_attempt=2)),
            'unsettled job': mutate(lambda h, j, s: j.update(status='in_progress')),
            'missing signer': mutate(lambda h, j, s: j.update(name='goreleaser-binaries')),
            'missing steps': mutate(lambda h, j, s: j.pop('steps')),
            'empty steps': mutate(lambda h, j, s: j.update(steps=[])),
            'malformed step': mutate(lambda h, j, s: s.__setitem__(2, None)),
            'missing setup': mutate(lambda h, j, s: s.pop(0)),
            'missing completion': mutate(lambda h, j, s: s.pop()),
            'missing marker': mutate(lambda h, j, s: s.pop(17)),
            'missing workflow step': mutate(lambda h, j, s: s.pop(3)),
            'cancelled signer': mutate(lambda h, j, s: j.update(conclusion='cancelled')),
            'successful signer': mutate(lambda h, j, s: j.update(conclusion='success')),
            'ambiguous signer': mutate(lambda h, j, s: (h['jobs'].append({**copy.deepcopy(j), 'id': 457}), h.update(total_count=2))),
            'publication completed': mutate(lambda h, j, s: s[17].update(conclusion='success')),
            'publication cancelled': mutate(lambda h, j, s: s[17].update(conclusion='cancelled')),
            'publication unknown': mutate(lambda h, j, s: s[17].update(conclusion=None)),
            'later publication ran': mutate(lambda h, j, s: s[20].update(conclusion='success')),
            'skipped signer with steps': mutate(lambda h, j, s: j.update(conclusion='skipped')),
        }
        for name, history in fixtures.items():
            with self.subTest(fixture=name):
                result = invoke(script, env={'GITHUB_RUN_ATTEMPT': '2'}, history=history, artifacts={})
                self.assertIn('Recovery history is incomplete or unsafe', result['error'])
                self.assertEqual(result['calls'], [['attempt', 1]])
        result = invoke(script, env={'GITHUB_RUN_ATTEMPT': '2'}, historyError='HTTP 503', artifacts={})
        self.assertEqual(result['error'], 'HTTP 503')
        self.assertEqual(result['calls'], [['attempt', 1]])

    def test_historical_inventory_refused_and_current_projection_recovers(self):
        fixture = json.loads((ROOT / 'scripts/testdata/recovery-prepublication-jobs.json').read_text())
        history = fixture['response']
        script = step('publish-release-manifest', 'Validate artifact identities and recovery boundary')['with']['script']
        artifact = {'name': 'gw6-binaries-1', 'expired': False,
                    'workflow_run': {'id': 123, 'head_sha': 'verified-source'}}
        env = {'GITHUB_RUN_ATTEMPT': '2', 'BINARIES_ID': '10'}
        result = invoke(script, env=env, artifacts={'10': artifact}, history=history)
        self.assertIn('incomplete signer workflow step inventory', result['error'])
        self.assertEqual(result['calls'], [['attempt', 1]])
        # Keep the recorded response intact. This projection models the new
        # inventory; it is fixture proof, not a live attempt on this workflow.
        history = copy.deepcopy(history)
        signer = next(job for job in history['jobs'] if job['name'] == 'release / publish-release-manifest')
        signer['steps'] = [item for item in signer['steps'] if item['name'] != 'Publish Homebrew formula']
        result = invoke(script, env=env, artifacts={'10': artifact}, history=history)
        self.assertIsNone(result['error'], result)
        self.assertEqual(result['calls'], [['attempt', 1], ['artifact', 10]])
        self.assertEqual([step['number'] for step in signer['steps'][-4:]], [54, 55, 56, 57])
        marker = next(step for step in signer['steps'] if step['name'] == 'Publication started')
        for conclusion in ('success', 'cancelled', None):
            with self.subTest(marker=conclusion):
                changed = copy.deepcopy(history)
                changed_signer = next(job for job in changed['jobs'] if job['name'] == signer['name'])
                next(step for step in changed_signer['steps'] if step['name'] == marker['name'])['conclusion'] = conclusion
                self.assertIsNotNone(invoke(script, env=env, artifacts={'10': artifact}, history=changed)['error'])

    def test_explicit_skipped_signer_and_retained_jobs_allow_recovery(self):
        script = step('publish-release-manifest', 'Validate artifact identities and recovery boundary')['with']['script']
        artifact = {'name': 'gw6-binaries-1', 'expired': False,
                    'workflow_run': {'id': 123, 'head_sha': 'verified-source'}}
        env = {'GITHUB_RUN_ATTEMPT': '3', 'BINARIES_ID': '10'}
        history = recovery_history()
        history['jobs'][0].update(conclusion='skipped', steps=[])
        for prior in (history, recovery_history()):
            result = invoke(script, env=env, artifacts={'10': artifact}, history=prior)
            self.assertIsNone(result['error'], result)
            self.assertEqual(result['calls'], [['attempt', 1], ['attempt', 2], ['artifact', 10]])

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
                    published = recovery_history()
                    marker = next(s for s in published['jobs'][0]['steps'] if s['name'] == 'Publication started')
                    marker['conclusion'] = 'success'
                    self.assertIsNotNone(invoke(script, env=env, artifacts=artifacts, history=published)['error'])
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
