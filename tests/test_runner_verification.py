"""Runner-owned checks use independent, disposable Git copies, never reviewer writes."""
from pathlib import Path
import sys

import pytest
import test_runner as fixtures

runner = fixtures.runner
setup = fixtures.setup


def configure(cfg, source):
    cfg['verification'] = {'commands': [[sys.executable, '-c', source]], 'timeout_seconds': 3}


def prepared(setup):
    cfg, state, path, job = setup
    job.update(head_commit=runner.git(cfg, 'rev-parse', 'HEAD'), round=1)
    return cfg, state, path, job


@pytest.mark.parametrize('scratch_only', [False, True])
def test_no_sandbox_exception_without_required_commands(setup, scratch_only):
    cfg, state, _, job = prepared(setup)
    if scratch_only:
        cfg['verification'] = {'scratch_dir': str(state)}
    prompt = runner.prompt_for(cfg, job, 'worker')
    assert 'Sandbox-only' not in prompt
    assert 'ready_for_review only once the required checks pass' in prompt
    assert 'Failures unrelated to your changes also stop' in prompt


def test_sandbox_exception_requires_clear_cause_and_coverage(setup):
    cfg, _, _, job = prepared(setup)
    configure(cfg, 'pass')
    prompt = runner.prompt_for(cfg, job, 'worker')
    rule = prompt.split('Sandbox-only', 1)[1]
    assert 'check cannot run' in rule and 'unrelated failures' in rule
    assert 'ready_for_review' in rule and 'all other required checks pass' in rule
    assert 'sandbox refused' in rule and 'required commands include' in rule
    assert 'If either is uncertain, stop' in rule
    assert 'run the other tests' in rule and 'limitations' in rule
    assert 'failed_tests' in rule and 'null' in rule


@pytest.mark.parametrize('action,run_status,job_status', [
    ('pass', 'passed', 'ready_for_integration'),
    ('raise AssertionError', 'failed', 'blocked'),
    ('import time; time.sleep(20)', 'blocked', 'blocked'),
])
def test_sandbox_report_still_requires_runner_pass(setup, monkeypatch, action, run_status, job_status):
    cfg, _, path, _ = setup
    configure(cfg, f'def test_local_bind():\n    {action}\ntest_local_bind()')
    cfg['verification']['timeout_seconds'] = 1
    prompts = {}

    def execute(config, state, path, job, role):
        prompts[role] = runner.prompt_for(config, job, role)
        result = fixtures.execute_delivery(config, state, path, job, role)
        if role == 'worker':
            result.update(limitations=['Sandbox refused local bind in test_local_bind'], failed_tests=None)
        return result

    monkeypatch.setattr(runner, 'execute', execute)
    runner.run_once(cfg)
    job = runner.read(path)
    run, = job['verification_runs']
    assert run['head'] == job['head_commit'] and run['status'] == run_status
    assert job['status'] == job_status
    if run_status == 'blocked':
        assert 'time limit' in run['reason'] and 'reviewer' not in prompts
    else:
        review = prompts['reviewer']
        assert 'Sandbox refused local bind in test_local_bind' in review
        assert 'RUNNER-OWNED REQUIRED TEST EVIDENCE' in review
        assert 'required commands cover' in review and 'skipped' in review and 'P1' in review


def test_pass_receipt_prompt_and_reviewed_worktree_unchanged(setup, monkeypatch):
    cfg, state, path, _ = setup
    repo = Path(cfg['worktree'])
    (repo / 'ignored.txt').write_text('private fixture\n')
    (repo / '.git/info/exclude').write_text('ignored.txt\n')
    git_config = (repo / '.git/config').read_bytes()
    configure(cfg, '''import pathlib, subprocess, tempfile, unittest
assert pathlib.Path('delivery.txt').read_text() == 'delivery\\n'
assert not pathlib.Path('ignored.txt').exists()
assert not pathlib.Path('.git/objects/info/alternates').exists()
subprocess.run(['git', 'config', 'trial.only', 'copy'], check=True)
pathlib.Path('delivery.txt').write_text('test mutation')
with tempfile.TemporaryDirectory() as tmp:
    pathlib.Path(tmp, 'test.txt').write_text('temporary fixture')
unittest.TextTestRunner().run(unittest.TestSuite([unittest.FunctionTestCase(lambda: None)]))
''')
    calls = []
    def execute(config, state, path, job, role):
        calls.append(role)
        if role == 'reviewer':
            evidence = job['verification_runs'][-1]
            assert evidence['head'] == job['head_commit']
            assert evidence['status'] == 'passed'
            assert evidence['results'][0]['reported_counts'] == {'total': 1}
            prompt = runner.prompt_for(config, job, role)
            assert 'RUNNER-OWNED REQUIRED TEST EVIDENCE' in prompt
            assert 'Do not rerun' in prompt
            assert (repo / 'delivery.txt').read_text() == 'delivery\n'
        return fixtures.execute_delivery(config, state, path, job, role)
    monkeypatch.setattr(runner, 'execute', execute)
    runner.run_once(cfg)
    job = runner.read(path)
    assert job['status'] == 'ready_for_integration'
    assert calls == ['worker', 'reviewer']
    assert (repo / '.git/config').read_bytes() == git_config
    receipt = runner.read(state / 'receipts/task.json')
    result = receipt['verification_runs'][0]['results'][0]
    assert result['argv'] == cfg['verification']['commands'][0]
    assert result['exit_code'] == 0 and result['output_sha256']
    assert 'Ran 1 test' in result['output_tail']
    assert not list((state / 'verification').iterdir())
    assert 'verification_runs' not in runner.public_receipt(receipt)


def test_exact_head_copy_has_independent_index_and_no_untracked_files(setup):
    cfg, state, path, job = prepared(setup)
    repo = Path(cfg['worktree'])
    (repo / 'tracked.txt').write_text('tracked')
    runner.git(cfg, 'add', 'tracked.txt')
    job['head_commit'] = fixtures.commit(cfg)
    (repo / 'untracked.txt').write_text('not in reviewed commit')
    before = runner.fingerprint(cfg)
    index = (repo / '.git/index').read_bytes()
    configure(cfg, "import pathlib, subprocess; assert pathlib.Path('tracked.txt').read_text() == 'tracked'; "
              "assert not pathlib.Path('untracked.txt').exists(); "
              "assert subprocess.check_output(['git','rev-parse','HEAD'], text=True).strip() == " + repr(job['head_commit']) + "; "
              "pathlib.Path('tracked.txt').write_text('changed'); subprocess.run(['git','add','tracked.txt'], check=True)")
    assert runner.verify_required_tests(cfg, state, path, job)['status'] == 'passed'
    assert runner.fingerprint(cfg) == before
    assert (repo / '.git/index').read_bytes() == index


def test_failed_tests_passed_to_reviewer_cannot_be_approved(setup, monkeypatch):
    cfg, state, path, _ = setup
    configure(cfg, "print('1 failed in 0.01s'); raise SystemExit(1)")
    roles = []
    def execute(config, state, path, job, role):
        roles.append(role)
        if role == 'reviewer':
            assert job['verification_runs'][-1]['status'] == 'failed'
        return fixtures.execute_delivery(config, state, path, job, role)
    monkeypatch.setattr(runner, 'execute', execute)
    runner.run_once(cfg)
    job = runner.read(path)
    assert job['status'] == 'blocked'
    assert roles == ['worker', 'reviewer']
    result = job['verification_runs'][0]['results'][0]
    assert result['status'] == 'failed' and result['exit_code'] == 1
    assert result['reported_counts'] == {'failed': 1}


@pytest.mark.parametrize('missing', ['directory', 'capacity'])
def test_unavailable_scratch_blocks_before_reviewer(setup, monkeypatch, missing):
    cfg, state, path, _ = setup
    configure(cfg, 'pass')
    if missing == 'directory':
        cfg['verification']['scratch_dir'] = str(state / 'missing')
    else:
        def unavailable(*args, **kwargs):
            raise OSError('synthetic no space')
        monkeypatch.setattr(runner.tempfile, 'mkdtemp', unavailable)
    def execute(config, state, path, job, role):
        assert role == 'worker'
        return fixtures.execute_delivery(config, state, path, job, role)
    monkeypatch.setattr(runner, 'execute', execute)
    runner.run_once(cfg)
    job = runner.read(path)
    assert job['status'] == 'blocked'
    assert job['verification_runs'][0]['status'] == 'blocked'
    assert not (state / 'missing').exists()


@pytest.mark.parametrize('mode', ['timeout', 'cancel', 'launch'])
def test_execution_unavailable_is_blocked_and_copy_is_removed(setup, mode):
    cfg, state, path, job = prepared(setup)
    configure(cfg, 'import time; time.sleep(20)')
    cfg['verification']['timeout_seconds'] = 1
    if mode == 'cancel':
        (state / 'CANCEL').touch()
    if mode == 'launch':
        cfg['verification']['commands'] = [['/not-an-executable']]
    before = runner.fingerprint(cfg)
    with pytest.raises(runner.Blocked):
        runner.verify_required_tests(cfg, state, path, job)
    assert job['verification_runs'][0]['status'] == 'blocked'
    assert runner.fingerprint(cfg) == before
    assert not list((state / 'verification').iterdir())


def test_interrupted_test_attempt_not_replayed(setup):
    cfg, state, path, job = prepared(setup)
    configure(cfg, 'pass')
    job['verification_runs'] = [{'status': 'running'}]
    with pytest.raises(runner.Blocked, match='reconciliation'):
        runner.verify_required_tests(cfg, state, path, job)
    assert len(job['verification_runs']) == 1


def test_changed_reviewed_worktree_blocks_without_restoring_it(setup):
    cfg, state, path, job = prepared(setup)
    target = Path(cfg['worktree']) / 'unapproved.txt'
    configure(cfg, 'from pathlib import Path; Path(' + repr(str(target)) + ").write_text('mutation')")
    with pytest.raises(runner.Blocked, match='worktree changed'):
        runner.verify_required_tests(cfg, state, path, job)
    assert target.read_text() == 'mutation'
    assert job['verification_runs'][0]['reason'] == 'reviewed_worktree_changed'


def test_environment_does_not_forward_agent_credentials(setup, monkeypatch):
    cfg, state, path, job = prepared(setup)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-secret')
    monkeypatch.setenv('API_KEY', 'synthetic-secret')
    configure(cfg, "import os; assert 'GH_TOKEN' not in os.environ; assert 'API_KEY' not in os.environ; assert os.environ['HOME'] == str(__import__('pathlib').Path(os.environ['TMPDIR']).parent)")
    assert runner.verify_required_tests(cfg, state, path, job)['status'] == 'passed'


@pytest.mark.parametrize('location', ['worktree', 'public'])
def test_unsafe_scratch_rejected_without_changing_permissions(setup, tmp_path, location):
    cfg, state, path, job = prepared(setup)
    scratch = Path(cfg['worktree']) / 'scratch' if location == 'worktree' else tmp_path / 'public'
    scratch.mkdir(mode=0o700 if location == 'worktree' else 0o755)
    scratch.chmod(0o700 if location == 'worktree' else 0o755)
    configure(cfg, 'pass')
    cfg['verification']['scratch_dir'] = str(scratch)
    original_mode = scratch.stat().st_mode
    with pytest.raises(runner.Blocked):
        runner.verify_required_tests(cfg, state, path, job)
    assert scratch.stat().st_mode == original_mode


def test_escaping_symlink_is_not_executed(setup):
    cfg, state, path, job = prepared(setup)
    (Path(cfg['worktree']) / 'escape').symlink_to(state)
    runner.git(cfg, 'add', 'escape')
    job['head_commit'] = fixtures.commit(cfg)
    configure(cfg, 'pass')
    with pytest.raises(runner.Blocked):
        runner.verify_required_tests(cfg, state, path, job)
    assert 'escaping symlink' in job['verification_runs'][0]['reason']


@pytest.mark.parametrize(('output', 'counts'), [('2 passed, 1 skipped in 0.10s', {'passed': 2, 'skipped': 1}),
                                               ('Ran 2 tests in 0.1s\nOK', {'total': 2}),
                                               ('all fine', None)])
def test_counts_are_reported_or_unavailable(output, counts):
    assert runner.verification_counts(output) == counts


def test_review_only_verifies_preserved_head_without_worker_replay(setup, monkeypatch):
    cfg, state, _, _ = setup
    head = runner.git(cfg, 'rev-parse', 'HEAD')
    configure(cfg, 'print("1 passed in 0.01s")')
    review_path = runner.enqueue(cfg, 'review-only', 'Review existing work', kind='review', base=head, head=head)
    def review(config, state, path, job, role):
        assert role == 'reviewer'
        assert job['verification_runs'][0]['head'] == head
        return fixtures.result('ready_for_integration', role)
    monkeypatch.setattr(runner, 'execute', review)
    before = runner.fingerprint(cfg)
    runner.run_once(cfg, task_id='review-only')
    assert runner.read(review_path)['status'] == 'ready_for_integration'
    assert runner.read(review_path).get('runner_commits', []) == []
    assert runner.fingerprint(cfg) == before


def test_failed_test_correction_gets_fresh_head_bound_evidence(setup, monkeypatch):
    cfg, state, path, _ = setup
    configure(cfg, "from pathlib import Path; import sys; sys.exit(Path('delivery.txt').read_text().count('delivery') != 2)")
    def execute(config, state, path, job, role):
        if role == 'reviewer':
            status = 'needs_changes' if job['verification_runs'][-1]['status'] == 'failed' else 'ready_for_integration'
            return fixtures.result(status, role)
        return fixtures.execute_delivery(config, state, path, job, role)
    monkeypatch.setattr(runner, 'execute', execute)
    runner.run_once(cfg)
    job = runner.read(path)
    assert job['status'] == 'ready_for_integration'
    first, second = job['verification_runs']
    assert first['status'] == 'failed' and second['status'] == 'passed'
    assert first['head'] != second['head'] == job['reviewed_head']


@pytest.mark.parametrize('flag', ['--assume-unchanged', '--skip-worktree'])
def test_index_flags_cannot_hide_original_source_mutation(setup, flag):
    cfg, state, path, job = prepared(setup)
    repo = Path(cfg['worktree'])
    tracked = repo / 'tracked.txt'
    tracked.write_text('original')
    runner.git(cfg, 'add', 'tracked.txt')
    job['head_commit'] = fixtures.commit(cfg)
    configure(cfg, "import subprocess; from pathlib import Path; subprocess.run(['git','-C'," + repr(str(repo)) +
              ",'update-index'," + repr(flag) + ",'tracked.txt'], check=True); Path(" + repr(str(tracked)) + ").write_text('mutation')")
    with pytest.raises(runner.Blocked, match='worktree changed'):
        runner.verify_required_tests(cfg, state, path, job)
    assert tracked.read_text() == 'mutation'  # preserve evidence, never reset
    assert job['verification_runs'][0]['source_unchanged'] is False


def test_original_git_config_mutation_blocks_without_post_test_git_execution(setup, monkeypatch):
    cfg, state, path, job = prepared(setup)
    config_file = Path(cfg['worktree']) / '.git/config'
    configure(cfg, 'from pathlib import Path; p=Path(' + repr(str(config_file)) + "); p.write_text(p.read_text() + '\\n[trial]\\nchanged = true\\n')")
    original_snapshot = runner.verification_snapshot
    calls = []
    def snapshot(boundary):
        calls.append(True)
        if len(calls) == 2:
            # Boundary comparison must not consult executable Git configuration.
            monkeypatch.setattr(runner, 'trusted_git', lambda *a, **kw: pytest.fail('no Git after tests before detecting drift'))
        return original_snapshot(boundary)
    monkeypatch.setattr(runner, 'verification_snapshot', snapshot)
    with pytest.raises(runner.Blocked, match='worktree changed'):
        runner.verify_required_tests(cfg, state, path, job)
    assert 'changed = true' in config_file.read_text()


def test_original_index_only_mutation_is_detected(setup):
    cfg, state, path, job = prepared(setup)
    repo = Path(cfg['worktree'])
    (repo / 'tracked.txt').write_text('original')
    runner.git(cfg, 'add', 'tracked.txt')
    job['head_commit'] = fixtures.commit(cfg)
    configure(cfg, "import subprocess; subprocess.run(['git','-C'," + repr(str(repo)) + ",'update-index','--skip-worktree','tracked.txt'], check=True)")
    with pytest.raises(runner.Blocked, match='worktree changed'):
        runner.verify_required_tests(cfg, state, path, job)


def test_cleanup_failure_blocks_and_preserves_scratch_for_reconciliation(setup, monkeypatch):
    cfg, state, path, job = prepared(setup)
    configure(cfg, 'pass')
    real_cleanup = runner.shutil.rmtree
    retained = []
    def unavailable(folder):
        retained.append(folder)
        raise OSError('synthetic cleanup unavailable')
    monkeypatch.setattr(runner.shutil, 'rmtree', unavailable)
    try:
        with pytest.raises(runner.Blocked, match='cleanup unavailable'):
            runner.verify_required_tests(cfg, state, path, job)
        assert job['verification_runs'][0]['reason'] == 'verification_cleanup_unavailable'
        assert retained[0].is_dir()
    finally:
        for folder in retained:
            real_cleanup(folder)


def test_unrelated_branch_advance_does_not_invalidate_source_boundary(setup):
    cfg, state, path, job = prepared(setup)
    runner.git(cfg, 'branch', 'peer', job['head_commit'])
    job['head_commit'] = fixtures.commit(cfg)
    configure(cfg, "import subprocess; subprocess.run(['git','-C'," + repr(cfg['worktree']) +
              ",'update-ref','refs/heads/peer'," + repr(job['head_commit']) + "], check=True)")
    assert runner.verify_required_tests(cfg, state, path, job)['status'] == 'passed'
    assert runner.git(cfg, 'rev-parse', 'peer') == job['head_commit']


@pytest.mark.parametrize('mode', ['missing', 'nonexecutable', 'shell_string'])
def test_command_preflight_blocks_before_worker(setup, monkeypatch, tmp_path, mode):
    cfg, state, path, _ = setup
    tool = tmp_path / 'private tool'
    if mode == 'nonexecutable':
        tool.write_text('not executable')
        tool.chmod(0o600)
    cfg['verification'] = {'commands': [[str(tool)]]}
    if mode == 'shell_string':
        cfg['verification']['commands'] = [str(tool) + ' --check']
    monkeypatch.setattr(runner, 'execute', lambda *a: pytest.fail('no worker dispatch'))
    runner.run_once(cfg)
    job = runner.read(path)
    assert job['status'] in {'blocked', 'failed'}
    if mode != 'shell_string':
        assert job['status'] == 'blocked'
        receipt = runner.public_receipt(runner.read(state / 'receipts/task.json'))
        assert receipt['blocked_reason'] == {
            'reason_code': 'prerequisite_failed',
            'reason': 'Configured required check 1 program missing or not executable'}
        assert str(tmp_path) not in str(receipt)
    assert not job.get('runner_commits')


def test_private_argv_space_path_preflight_does_not_execute(setup, tmp_path, monkeypatch):
    cfg, _, _, job = setup
    tool = tmp_path / 'tool directory' / 'python'
    tool.parent.mkdir()
    tool.symlink_to(sys.executable)
    marker = tmp_path / 'must-not-exist'
    args = [str(tool), '-c', 'from pathlib import Path; Path(' + repr(str(marker)) + ').touch()']
    cfg['verification'] = {'commands': [args]}
    monkeypatch.setenv('PATH', '/unavailable-path')
    assert runner.verification_commands(cfg) == [args]
    prompt = runner.prompt_for(cfg, job, 'worker')
    assert 'TRUSTED VERIFICATION CONFIGURATION' in prompt
    assert runner.json.dumps([args]) in prompt
    assert not marker.exists()
    assert 'Exploratory commands' in prompt and 'recover and continue' in prompt
    assert 'Required checks (preflight, build, story tests and runner checks)' in prompt


@pytest.mark.parametrize('check', [None, *runner.WORKER_BLOCKED_CHECKS])
def test_worker_block_preserves_dirty_work_and_receipt_without_replay(setup, monkeypatch, check):
    cfg, state, path, _ = setup
    calls = []
    def blocked(config, state, path, job, role):
        calls.append(role)
        fixtures.deliver(config)
        value = fixtures.result('blocked')
        value['summary'] = '/private/secret/check failed with credentials'
        if check:
            value['blocked_check'] = check
        return value
    monkeypatch.setattr(runner, 'execute', blocked)
    runner.run_once(cfg)
    receipt_path = state / 'receipts/task.json'
    receipt = receipt_path.read_bytes()
    public = runner.public_receipt(runner.read(receipt_path))
    expected = runner.block_reason('worker_' + check if check else 'worker_reported_blocked')
    assert public['blocked_reason'] == expected
    if check:
        assert expected['reason'] != runner.block_reason('worker_reported_blocked')['reason']
        assert len(set(runner.WORKER_BLOCKED_CHECKS.values())) == len(runner.WORKER_BLOCKED_CHECKS)
    assert '/private/secret' not in str(public)
    assert 'delivery.txt' in runner.dirty_paths(cfg)
    runner.run_once(cfg)
    assert receipt_path.read_bytes() == receipt
    assert calls == ['worker']
    assert not runner.read(path).get('runner_commits')


@pytest.mark.parametrize('check', ['/private/secret/tool', 'arbitrary worker text', '', [], {}])
def test_worker_blocked_check_rejects_untrusted_identifiers(check):
    value = fixtures.result('blocked')
    value['blocked_check'] = check
    with pytest.raises(ValueError, match='Invalid blocked check'):
        runner.validate_result(value, 'worker')
    unsafe = {'reason_code': 'worker_reported_blocked', 'reason': check}
    assert runner.public_block_reason(unsafe) == runner.block_reason('assignment_preflight')


@pytest.mark.parametrize('lifecycle', [False, True])
@pytest.mark.parametrize('pool', [False, True])
def test_worker_blocked_check_schema_and_status_validation(lifecycle, pool):
    spec = runner.schema('worker', lifecycle=lifecycle, pool=pool)
    assert set(spec['properties']) == set(spec['required'])
    assert spec['properties']['blocked_cause']['anyOf'][1]['enum'] == list(runner.WORKER_BLOCKED_CAUSES)
    field = spec['properties']['blocked_check']
    assert field['anyOf'][0] == {'type': 'null'}
    assert field['anyOf'][1]['enum'] == list(runner.WORKER_BLOCKED_CHECKS)
    value = fixtures.result('ready_for_review')
    assert 'blocked_check' not in value
    runner.validate_result(value, 'worker')
    value['blocked_check'] = None
    runner.validate_result(value, 'worker')
    value['blocked_check'] = 'build'
    with pytest.raises(ValueError, match='Invalid blocked check'):
        runner.validate_result(value, 'worker')


def test_bare_program_resolved_using_path(setup, tmp_path, monkeypatch):
    cfg, _, _, job = setup
    tool = tmp_path / 'synthetic-python'
    tool.symlink_to(sys.executable)
    monkeypatch.setenv('PATH', str(tmp_path))
    cfg['verification'] = {'commands': [['synthetic-python', '-m', 'pytest']]}
    assert runner.verification_commands(cfg) == [[str(tool), '-m', 'pytest']]
    assert str(tool) in runner.prompt_for(cfg, job, 'worker')


def test_program_access_error_blocks_safely(setup, monkeypatch):
    cfg, _, _, _ = setup
    cfg['verification'] = {'commands': [[sys.executable, '-m', 'pytest']]}
    def unavailable(*args):
        raise PermissionError('synthetic private access detail')
    monkeypatch.setattr(runner.os, 'access', unavailable)
    with pytest.raises(runner.CommandUnavailable, match='required check 1') as error:
        runner.verification_commands(cfg)
    assert 'synthetic private access detail' not in str(error.value.blocked_reason)


@pytest.mark.parametrize('cause', [*runner.WORKER_BLOCKED_CAUSES, None])
def test_worker_blocked_cause_validated_and_legacy_compatible(cause):
    value = fixtures.result('blocked')
    runner.validate_result(value, 'worker')
    value.update(blocked_check='story_tests', blocked_cause=cause)
    runner.validate_result(value, 'worker')
    if cause is not None:
        value['blocked_check'] = None
        with pytest.raises(ValueError, match='Invalid blocked cause'):
            runner.validate_result(value, 'worker')
        value.update(blocked_check='story_tests', status='ready_for_review')
        with pytest.raises(ValueError):
            runner.validate_result(value, 'worker')


@pytest.mark.parametrize('cause', ['/private/secret/tool', '', [], {}, True, 3])
def test_worker_blocked_cause_rejects_untrusted_values(cause):
    value = fixtures.result('blocked')
    value.update(blocked_check='story_tests', blocked_cause=cause)
    with pytest.raises(ValueError, match='Invalid blocked cause'):
        runner.validate_result(value, 'worker')


def isolated_config(cfg, tmp_path):
    scratch = tmp_path / 'isolated-build'
    scratch.mkdir(mode=0o700)
    cfg['build_user'] = 'fixture-build'
    cfg['verification'] = {'scratch_dir': str(scratch),
                           'commands': [[sys.executable, '-c', 'pass']], 'timeout_seconds': 2}
    return scratch


def test_build_user_bundle_handover_and_cleanup(setup, tmp_path, monkeypatch):
    cfg, state, path, job = prepared(setup)
    scratch = isolated_config(cfg, tmp_path)
    cfg['verification']['commands'] = [[sys.executable, '-c',
        "import os,pathlib; assert pathlib.Path(os.environ['HOME']) == pathlib.Path.cwd().parent; "
        "assert not pathlib.Path('.git/objects/info/alternates').exists()"]]
    calls = []
    original = runner.build_argv

    def capture(config, env, argv):
        calls.append((dict(env), list(argv)))
        return original(config, env, argv)

    monkeypatch.setattr(runner, 'build_argv', capture)
    monkeypatch.setattr(runner, 'stop_group', lambda _: pytest.fail('must not signal sudo'))
    assert runner.verify_required_tests(cfg, state, path, job)['status'] == 'passed'
    assert calls[0][1] == ['/usr/bin/true']
    test = next(argv for _, argv in calls if argv[:3] == ['/bin/sh', '-c', runner.BUILD_SHELL]
                and argv[4].endswith('/checkout'))
    assert test[5:] == cfg['verification']['commands'][0]
    kill = next(argv for _, argv in calls if argv[0] == '/bin/kill')
    assert kill[:4] == ['/bin/kill', '-KILL', '--', kill[3]] and kill[3].startswith('-')
    cleanup = calls[-1][1]
    assert cleanup[:3] == ['/bin/rm', '-rf', '--']
    assert Path(cleanup[3]).parent == scratch
    assert not list(scratch.iterdir())


def test_exact_sudo_prefix_and_cwd(build_boundary, monkeypatch):
    cfg = {'build_user': 'fixture-build'}
    prefix = build_boundary.original_argv[id(runner)]
    argv = ['/usr/bin/true']
    assert prefix(cfg, {'HOME': '/run', 'PATH': '/tools'}, argv) == [
        '/usr/bin/sudo', '-n', '-u', 'fixture-build', '--', '/usr/bin/env', '-i',
        'HOME=/run', 'PATH=/tools', '/usr/bin/true']
    for command in (argv, ['/bin/kill', '-KILL', '--', '-2345'],
                    ['/bin/rm', '-rf', '--', '/scratch/check-one'],
                    runner.build_shell('/scratch/check-one/checkout', ['tool', '--test'])):
        seen = []
        monkeypatch.setattr(runner, 'build_argv', prefix)
        from types import SimpleNamespace
        def process(args, **kw):
            seen.append((args, kw))
            return SimpleNamespace(returncode=0, communicate=lambda data: (b'', None))
        monkeypatch.setattr(runner.subprocess, 'Popen', process)
        runner.build_run(cfg, {'HOME': '/run'}, command)
        assert seen[0][0] == prefix(cfg, {'HOME': '/run'}, command)
        assert seen[0][1]['cwd'] == '/' and seen[0][1]['env'] == {}
    assert runner.BUILD_SHELL == 'umask 077; cd -- "$1" || exit 126; shift; exec "$@"'


@pytest.mark.parametrize('case,message', [
    ('missing', 'Build user is required'),
    ('unknown', 'Build user does not exist'),
    ('root', 'Build user must not be root'),
    ('current', 'Build user must differ from the current user'),
    ('probe', 'Build user noninteractive probe failed'),
    ('mode', 'Required-test scratch must be 0700 and owned by the build user'),
    ('home', 'Required-test scratch must be outside the key user home'),
    ('parents', 'Required-test scratch parents must be searchable by the build user')])
def test_build_user_refusals(setup, tmp_path, monkeypatch, case, message):
    import os
    from types import SimpleNamespace
    cfg, _, _, _ = setup
    scratch = isolated_config(cfg, tmp_path)
    if case == 'missing':
        cfg.pop('build_user')
    elif case == 'unknown':
        cfg['build_user'] = 'unknown-build'
    elif case in {'root', 'current'}:
        uid = 0 if case == 'root' else runner.key_identity().pw_uid
        monkeypatch.setattr(runner, 'build_identity', lambda _: SimpleNamespace(pw_uid=uid, pw_gid=os.getgid()))
    elif case == 'probe':
        monkeypatch.setattr(runner, 'build_run', lambda *a, **kw: SimpleNamespace(returncode=1))
    elif case == 'mode':
        scratch.chmod(0o755)
    elif case == 'home':
        monkeypatch.setattr(runner, 'key_identity', lambda: SimpleNamespace(
            pw_uid=os.getuid() + 100000, pw_dir=str(tmp_path)))
    elif case == 'parents':
        original_stat = Path.stat
        def unsearchable(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if path == tmp_path:
                values = list(info)
                values[0] &= ~0o111
                return os.stat_result(values)
            return info
        monkeypatch.setattr(Path, 'stat', unsearchable)
    try:
        with pytest.raises(runner.Blocked, match=message):
            runner.build_preflight(cfg, required=True)
    finally:
        tmp_path.chmod(0o700)


@pytest.mark.parametrize('user,scratch', [(None, '/scratch'), (3, '/scratch'),
                                         ('fixture-build', None), ('fixture-build', 'relative')])
def test_build_user_config_presence_and_types(user, scratch):
    cfg = {'build_user': user, 'verification': {'scratch_dir': scratch}}
    with pytest.raises((runner.Blocked, ValueError)):
        runner.build_user_options(cfg, required=True)


def test_standalone_without_lifecycle_keeps_same_user():
    assert runner.build_preflight({}) is None


@pytest.mark.parametrize('code,message', list(runner.HANDOVER_FAILURES.items()))
def test_handover_fixed_exit_codes(setup, tmp_path, monkeypatch, code, message):
    from types import SimpleNamespace
    cfg, _, _, job = prepared(setup)
    scratch = isolated_config(cfg, tmp_path)
    monkeypatch.setattr(runner, 'build_run', lambda *a, **kw: SimpleNamespace(returncode=code))
    with pytest.raises(runner.Blocked, match=message):
        runner.build_copy(cfg, job['head_commit'], scratch / 'check-one')


def test_handover_script_checks_independence_and_head(tmp_path):
    import os
    import subprocess
    tools = tmp_path / 'tools'
    tools.mkdir()
    fake = tools / 'git'
    fake.write_text('''#!/bin/sh
case "$1" in
clone) mkdir -p checkout/.git/objects/info; if [ "$CASE" = alternates ]; then touch checkout/.git/objects/info/alternates; fi ;;
rev-parse) echo wrong-head ;;
esac
exit 0
''')
    fake.chmod(0o700)
    for case, code in [('alternates', 121), ('head', 122)]:
        folder = tmp_path / case
        result = subprocess.run(['/bin/sh', '-c', runner.HANDOVER, 'sh', str(folder), 'expected-head'],
                                cwd=tmp_path, env={'PATH': str(tools) + os.pathsep + os.environ['PATH'],
                                                  'CASE': case}, input=b'synthetic bundle')
        assert result.returncode == code
    assert subprocess.run(['/bin/sh', '-c', runner.HANDOVER, 'sh', str(tmp_path), 'head'],
                          cwd=tmp_path, input=b'').returncode == 120


def test_source_symlinks_resolve_components_before_parent_traversal(setup, monkeypatch):
    cfg, _, _, _ = setup
    # a/alias -> ../root, a/link -> alias/../../outside escapes only after following alias.
    links = {'alias': b'../root', 'link': b'alias/../../outside'}
    rows = b'120000 blob alias\ta/alias\0' + b'120000 blob link\ta/link\0'
    monkeypatch.setattr(runner, 'trusted_git', lambda c, *args:
                        rows if args[0] == 'ls-tree' else links[args[-1]])
    with pytest.raises(runner.Blocked, match='escaping symlink'):
        runner.source_tree_checks(cfg, 'a' * 40)


@pytest.mark.parametrize('alias, escapes', [
    (b'B/../x', True),       # B folds to link dir/b -> .., so ../x leaves the tree
    (b'B/x', False),         # same case-variant alias, resolving inside the tree
    (b'b/../x', True),       # exact spelling escapes the same way
])
def test_source_tree_combines_case_folding_with_escape_resolution(monkeypatch, alias, escapes):
    # Synthetic Git metadata only: dir/b -> .. stays inside the tree on its own;
    # dir/a reaches outside only if B is resolved case-insensitively as dir/b.
    head = 'a' * 40
    rows = b'120000 blob b\tdir/b\0' + b'120000 blob a\tdir/a\0'
    targets = {'b': b'..', 'a': alias}
    monkeypatch.setattr(runner, 'trusted_git', lambda cfg, op, *a: rows if op == 'ls-tree' else targets[a[-1]])
    if escapes:
        with pytest.raises(runner.Blocked, match='^Required-test copy contains an escaping symlink$'):
            runner.source_tree_checks({}, head)
    else:
        assert runner.source_tree_checks({}, head) is None


def test_source_symlink_alias_ignores_unreadable_build_user_scratch(setup, tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace
    cfg, _, _, _ = prepared(setup)
    scratch = isolated_config(cfg, tmp_path)
    repo = Path(cfg['worktree'])
    (repo / 'fixtures').mkdir()
    (repo / 'fixtures/note.txt').write_text('benign fixture\n')
    (repo / 'alias').symlink_to('FIXTURES/note.txt')
    runner.git(cfg, 'add', 'fixtures/note.txt', 'alias')
    head = fixtures.commit(cfg)
    original_stat = os.stat
    touched = []

    def build_owned_scratch(path, *args, **kwargs):
        name = Path(os.fsdecode(path)) if isinstance(path, (str, bytes, os.PathLike)) else None
        if name is not None and scratch in name.parents:
            touched.append(name)
            raise PermissionError
        info = original_stat(path, *args, **kwargs)
        if name == scratch:
            touched.append(name)
            values = list(info)
            values[4] = os.getuid() + 100000
            return os.stat_result(values)
        return info

    with monkeypatch.context() as check:
        check.setattr(os, 'stat', build_owned_scratch)
        check.setattr(runner, 'build_run', lambda *a, **kw: SimpleNamespace(returncode=0))
        assert runner.build_copy(cfg, head, scratch / 'check-one') == scratch / 'check-one/checkout'
    assert touched == []
    assert not list(scratch.iterdir())


@pytest.mark.parametrize('directories', [('Folder', 'folder'), ('café', 'cafe\u0301')])
def test_source_tree_refuses_ambiguous_directory_aliases(monkeypatch, directories):
    head = 'a' * 40
    rows = ''.join(f'100644 blob {index}\t{name}/note{index}.txt\0'
                   for index, name in enumerate(directories)).encode()

    calls = []

    def source_git(config, *args):
        calls.append(args)
        return rows

    monkeypatch.setattr(runner, 'trusted_git', source_git)
    with pytest.raises(runner.Blocked, match='^Required-test copy contains an escaping symlink$'):
        runner.source_tree_checks({}, head)
    assert calls == [('ls-tree', '-r', '-z', '--full-tree', head)]


@pytest.mark.parametrize('target', [b'/', b'..', b'link'])
def test_source_tree_refuses_invalid_link_metadata(monkeypatch, target):
    head = 'a' * 40
    rows = b'120000 blob synthetic\tlink\0'
    monkeypatch.setattr(runner, 'trusted_git', lambda cfg, op, *a: rows if op == 'ls-tree' else target)
    with pytest.raises(runner.Blocked, match='^Required-test copy contains an escaping symlink$'):
        runner.source_tree_checks({}, head)


def test_build_preflight_rejects_home_alias_by_directory_identity(setup, tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace
    cfg, _, _, _ = setup
    home_alias = tmp_path / 'HOME-FIXTURE'
    home_alias.mkdir()
    home = tmp_path / 'home-fixture'
    isolated_config(cfg, home_alias)
    original_stat, original_resolve = Path.stat, Path.resolve

    def synthetic_stat(path, *args, **kwargs):
        return original_stat(home_alias if path == home else path, *args, **kwargs)

    def synthetic_resolve(path, *args, **kwargs):
        return path if path == home else original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', synthetic_stat)
    monkeypatch.setattr(Path, 'resolve', synthetic_resolve)
    monkeypatch.setattr(runner, 'key_identity', lambda: SimpleNamespace(
        pw_uid=os.getuid() + 100000, pw_dir=str(home)))
    monkeypatch.setattr(runner, 'build_run', lambda *a, **kw: SimpleNamespace(returncode=0))
    with pytest.raises(runner.Blocked, match='^Required-test scratch must be outside the key user home$'):
        runner.build_preflight(cfg, required=True)


def test_private_cli_home_leaves_trusted_git_environment_unchanged(setup, monkeypatch):
    import os
    cfg, state, _, _ = setup
    monkeypatch.setenv('HOME', str(state / 'real-home'))
    before = runner.environment(cfg)
    env = runner.agent_environment(cfg)
    assert env['HOME'] == str(state / 'agent-cli-home')
    assert Path(env['HOME']).stat().st_mode & 0o777 == 0o700
    assert runner.environment(cfg) == before
    calls = []
    original = runner.subprocess.run

    def capture(argv, **kw):
        calls.append(kw['env'])
        return original(argv, **kw)

    monkeypatch.setattr(runner.subprocess, 'run', capture)
    runner.git(cfg, 'rev-parse', 'HEAD')
    assert calls[-1]['HOME'] == os.environ['HOME']


@pytest.mark.parametrize('mode', ['timeout', 'cancel', 'cleanup'])
def test_build_user_failure_recovery_targets_only_run(setup, tmp_path, monkeypatch, mode):
    from types import SimpleNamespace
    cfg, state, path, job = prepared(setup)
    scratch = isolated_config(cfg, tmp_path)
    other = scratch / 'other-run'
    other.mkdir(mode=0o700)
    (other / 'keep').write_text('independent run')
    cfg['verification']['commands'] = [[sys.executable, '-c',
        'import time; time.sleep(20)' if mode != 'cleanup' else 'pass']]
    cfg['verification']['timeout_seconds'] = 1
    if mode == 'cancel':
        (state / 'CANCEL').touch()
    original = runner.build_run
    calls = []

    def run(config, env, argv, **kw):
        calls.append(list(argv))
        if mode == 'cleanup' and argv[0] == '/bin/rm':
            return SimpleNamespace(returncode=1)
        return original(config, env, argv, **kw)

    monkeypatch.setattr(runner, 'build_run', run)
    with pytest.raises(runner.Blocked):
        runner.verify_required_tests(cfg, state, path, job)
    assert job['verification_runs'][-1]['status'] == 'blocked'
    assert (other / 'keep').read_text() == 'independent run'
    cleanup = next(argv for argv in calls if argv[0] == '/bin/rm')
    assert Path(cleanup[-1]).parent == scratch and Path(cleanup[-1]) != other
    if mode == 'cleanup':
        assert job['verification_runs'][-1]['reason'] == 'verification_cleanup_unavailable'
        assert Path(cleanup[-1]).is_dir()
        runner.shutil.rmtree(cleanup[-1])
    else:
        assert not Path(cleanup[-1]).exists()
        assert job['verification_runs'][-1]['results'][0]['exit_code'] == -9
        assert any(argv[:3] == ['/bin/kill', '-KILL', '--'] for argv in calls)


@pytest.mark.parametrize('case', ['missing', 'user_type', 'scratch_type', 'relative'])
def test_build_user_validated_at_runner_load(setup, tmp_path, monkeypatch, case):
    cfg, _, _, _ = setup
    isolated_config(cfg, tmp_path)
    path, settings = fixtures.populated_config(setup, tmp_path)
    settings['lifecycle_config'] = str(tmp_path / 'lifecycle.json')
    from types import SimpleNamespace
    monkeypatch.setattr(runner, '_LIFECYCLE', SimpleNamespace(load_config=lambda _: {}))
    if case == 'missing':
        settings.pop('build_user')
    elif case == 'user_type':
        settings['build_user'] = 3
    elif case == 'scratch_type':
        settings['verification']['scratch_dir'] = []
    else:
        settings['verification']['scratch_dir'] = 'relative'
    runner.save(path, settings)
    with pytest.raises(ValueError):
        runner.load_config(path)



def test_build_control_interruption_never_signals_sudo(monkeypatch):
    class Process:
        def communicate(self, data):
            raise KeyboardInterrupt

        def kill(self):
            pytest.fail('must not signal sudo')

        terminate = kill

    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *a, **kw: Process())
    with pytest.raises(KeyboardInterrupt):
        runner.build_run({'build_user': 'fixture-build'}, {}, ['/usr/bin/true'])
