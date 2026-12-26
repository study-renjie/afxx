"""Explicit updates preserve unselected components and preflight before installation."""
import json
from pathlib import Path

import pytest

from afxx import cli, common
from afxx.environment import cann
from afxx.environment import python as env
from test_af_python_env import env_cfg as env_cfg, managed

DEPENDENCY_CHANGES = env.dependency_changes


@pytest.mark.parametrize('rollback', [False, True])
@pytest.mark.parametrize('enable_mlir', [False, True])
def test_update_verification_uses_loaded_files_without_build_settings(cfg, tmp_path, monkeypatch, rollback, enable_mlir):
    runtime = env.workflow_runtime
    cfg['build'].update(enable_mlir=enable_mlir, llvm_build_dir=None, lld_bin=None)
    root = Path(cfg['runtime']['install_root'])
    root.mkdir()
    paths = {key: str(root / key) for key in ('pyautofuse', 'adapter', 'codegen', 'debugger')}
    for path in paths.values():
        Path(path).write_text(path)
    registry = tmp_path / 'deployments'
    registry.with_suffix('.json').touch()
    monkeypatch.setattr(runtime, 'registry', lambda c: registry)
    monkeypatch.setattr(runtime, 'venv_preflight', lambda *a: None)

    def capture(argv, **kwargs):
        if argv[0] == 'bash':
            return json.dumps({'LLVM_BUILD_DIR': '/inherited/llvm', 'LLD_BIN': '/inherited/ld.lld'})
        assert '--enable-mlir' not in argv
        assert not {'LLVM_BUILD_DIR', 'LLD_BIN'} & kwargs['env'].keys()
        return json.dumps(paths)

    monkeypatch.setattr(common, 'capture', capture)
    common.write(tmp_path / 'result.json', {'rollback': {'state': 'running'}})
    env.verify(cfg, tmp_path, rollback)
    report = common.read(tmp_path / 'result.json')
    output = report['rollback'] if rollback else report
    for key in ('pyautofuse', 'adapter', 'codegen'):
        assert output['runtime'][key] == {'path': paths[key], 'sha256': common.sha(paths[key])}


@pytest.mark.parametrize('selection', [
    {'ops': True}, {'cann': '20260230'}, {'torch_npu': 'yesterday'},
    {'torch': 'latest'}, {'afx': '--pre'},
])
def test_invalid_update_selection(selection):
    with pytest.raises(common.WorkflowError) as error:
        env.validate_selection(selection)
    assert error.value.code == 'INVALID_ARGUMENT'


def test_torch_change_requires_matching_daily_and_ignores_init_versions(env_cfg, tmp_path):
    before, _ = managed(env_cfg, tmp_path)
    with pytest.raises(common.WorkflowError, match='requires --torch-npu'):
        env.update_config(env_cfg, before, {'torch': '2.11.0'})
    result = env.update_config(env_cfg, before, {'torch': '2.11.0', 'torch_npu': 'latest'})
    assert result['python_env']['torch_npu']['version'] == '2.11.0'
    assert result['python_env']['torch_npu']['sha256'] is None
    assert 'torch==2.11.0' in result['python_env']['stable_requirements']
    assert result['python_env']['afx'] == before['artifacts']['afx']['source']
    assert env_cfg['python_env']['torch_npu']['version'] == '2.10.0'


def test_update_without_selection_rejected(env_cfg, tmp_path, monkeypatch):
    before, job = managed(env_cfg, tmp_path)
    current = dict(before['packages'], autofusex='0.3.0')
    monkeypatch.setattr(env, 'packages', lambda c: current)
    monkeypatch.setattr(env, 'artifact', lambda *a: pytest.fail('must not download'))
    monkeypatch.setattr(env, 'sync', lambda *a: pytest.fail('must not install'))
    with pytest.raises(common.WorkflowError, match='请指定具体组件') as error:
        env.update(env_cfg, job, {})
    assert error.value.code == 'INVALID_ARGUMENT'
    assert common.read(env.state_path(env_cfg)) == before


@pytest.fixture
def cann_update(tmp_path, monkeypatch):
    root = tmp_path/'Ascend'
    (root/'cann/compiler').mkdir(parents=True)
    (root/'cann/set_env.sh').touch()
    (root/'cann/compiler/version.info').write_text('Version=9.3.0\n')
    c = {'runtime': {'install_root': str(root)}, 'cann': {'ops': 'A3', 'nnal': True}}
    old = {'version': '9.3.0', 'release': '2026111201', 'components': [
        {'component': 'ops', 'version': '9.3.0', 'release': '2026111201', 'name': 'old-ops.run', 'sha256': 'old'}]}
    release = {'release': '2026112301', 'version': '9.3.0', 'base_url': 'https://packages.invalid/2026112301/',
               'packages': [('toolkit', 'toolkit.run')]}
    def select(cfg, family, architecture):
        assert not cfg['nnal'] and family is None
        return dict(release, packages=list(release['packages']))
    monkeypatch.setattr(cann, 'select_release', select)
    monkeypatch.setattr(cann.platform, 'machine', lambda: 'aarch64')
    monkeypatch.setattr(cann, 'download_release', lambda c,j,r,h: dict(r, artifacts=[], hardware=h))
    return c, old, tmp_path, release


def test_toolkit_only_preserves_ops_receipt(cann_update):
    c, old, job, _ = cann_update
    result = cann.prepare_update(c, job, 'latest', False, old)
    assert result['packages'] == [('toolkit', 'toolkit.run')]
    assert result['retained_components'] == old['components']


def test_ops_must_come_from_selected_toolkit_batch(cann_update, monkeypatch):
    c, old, job, _ = cann_update
    monkeypatch.setattr(cann, 'listing', lambda url: [])
    with pytest.raises(ValueError, match='matching OPS package missing'):
        cann.prepare_update(c, job, 'latest', True, old)
    name = 'Ascend-cann-A3-ops_9.3.0_linux-aarch64.run'
    monkeypatch.setattr(cann, 'listing', lambda url: [name])
    result = cann.prepare_update(c, job, 'latest', True, old)
    assert result['packages'][-1] == ('ops', name)
    assert result['retained_components'] == []


@pytest.mark.parametrize('ops', [False, True])
def test_cann_upgrade_commands_and_cleanup(cann_update, monkeypatch, ops):
    c, old, job, release = cann_update
    directory = job/'downloads'
    directory.mkdir()
    components = ['toolkit', 'ops'] if ops else ['toolkit']
    artifacts = []
    for component in components:
        path = directory/(component+'.run')
        path.write_bytes(b'package')
        artifacts.append({'path': str(path), 'component': component, 'sha256': 'hash'})
    report = dict(release, artifacts=artifacts, download_dir=str(directory), ops_upgrade=True,
                  retained_components=[] if ops else old['components'])
    calls=[]
    monkeypatch.setattr(common, 'run', lambda argv, **kw: calls.append(argv))
    monkeypatch.setattr(common, 'capture', lambda *a, **kw: '{}')
    cann.install_release(c, job, report, upgrade=True)
    assert all('--upgrade' in call and '--full' not in call for call in calls)
    if ops:
        assert '--type=toolkit' in calls[1]
    assert report['state'] == 'ready'
    assert len(report['components']) == 2
    assert not list(directory.glob('*.run'))


def test_cann_started_failure_does_not_claim_rollback(env_cfg, tmp_path, monkeypatch):
    before, job = managed(env_cfg, tmp_path)
    monkeypatch.setattr(env, 'packages', lambda c: before['packages'])
    monkeypatch.setattr(cann, 'prepare_update', lambda *a: {'release': '2026112301'})
    monkeypatch.setattr(cann, 'install_release', lambda *a, **kw: (_ for _ in ()).throw(ValueError('installer failed')))
    monkeypatch.setattr(env, 'sync', lambda *a: pytest.fail('no Python changes'))
    with pytest.raises(ValueError, match='installer failed'):
        env.update(env_cfg, job, {'cann': 'latest'})
    assert common.read(env.state_path(env_cfg))['state'] == 'invalid'
    assert common.read(job/'result.json')['rollback']['state'] == 'unavailable'


def test_cli_freezes_updates_and_rejects_ops_without_submission(env_cfg, monkeypatch):
    import sys
    from afxx import jobs
    monkeypatch.setattr(cli.workflow_config, 'config', lambda path: env_cfg)
    seen=[]
    monkeypatch.setattr(jobs, 'local_preflight', lambda *args: None)
    monkeypatch.setattr(jobs, 'submit', lambda c,r,k,d: seen.append(r) or {'job': 'test', 'dry_run': True})
    monkeypatch.setattr(sys, 'argv', ['afxx', 'env', 'update', '--dry-run', '--afx', 'latest', '--cann', '20261123', '--ops'])
    cli.main()
    assert seen[0]['updates'] == {'afx': 'latest', 'cann': '20261123', 'ops': True}
    monkeypatch.setattr(sys, 'argv', ['afxx', 'env', 'update', '--ops'])
    with pytest.raises(common.WorkflowError, match='--ops requires --cann'):
        cli.main()
    assert len(seen) == 1


def test_mcp_forwards_explicit_update_selection(monkeypatch):
    pytest.importorskip('mcp')
    from test_mcp_tools import call
    from afxx import mcp_server, mcp_operations
    seen=[]
    monkeypatch.setattr(mcp_operations, 'submit', lambda command,args,path,key: seen.append(args) or {'ok': True})
    call(mcp_server.create_server('/config'), 'afxx_run', {
        'command': 'env update', 'arguments': ['--torch', '2.11.0', '--torch-npu', 'latest']})
    assert seen == [['env', 'update', '--config', '/config', '--torch', '2.11.0', '--torch-npu', 'latest', '--detach']]


def test_version_query_does_not_wait_for_fuzz_execution_locks(env_cfg, tmp_path, monkeypatch):
    before, job = managed(env_cfg, tmp_path)
    monkeypatch.setattr(env, 'packages', lambda c: before['packages'])
    monkeypatch.setattr(env.workflow_runtime, 'venv_lock', lambda c: pytest.fail('query must not take execution locks'))
    monkeypatch.setattr(env.workflow_runtime, 'check_idle', lambda *a: pytest.fail('query must not require idle'))
    with pytest.raises(common.WorkflowError, match='请指定具体组件'):
        env.execute(env_cfg, job, 'update', {})
    assert common.read(job/'result.json')['error_code'] == 'INVALID_ARGUMENT'


def test_detached_update_status_exposes_versions_without_full_manifest():
    from afxx.job_view import status_view
    data = status_view({'task_type': 'update', 'state': 'success', 'result.json': {
        'installed': {'packages': {'torch': '2.11.0'}, 'cann': {'version': '9.3.0', 'date': '20261123', 'artifacts': ['large']}},
        'components': ['torch', 'torch-npu']}})
    assert data['update'] == {'packages': {'torch': '2.11.0'}, 'cann': {'version': '9.3.0', 'date': '20261123'}, 'components': ['torch', 'torch-npu']}


def test_frozen_cann_downloads_retained_ops_from_its_original_batch(cann_update, monkeypatch):
    import hashlib
    import io
    from pathlib import Path
    c, _, job, release = cann_update
    monkeypatch.undo()  # Exercise real downloads rather than the planning fixture stub.
    c['cann']['repository_url'] = 'https://packages.invalid/'
    digest = hashlib.sha256(b'package').hexdigest()
    components = [
        {'component': 'toolkit', 'name': 'toolkit.run', 'version': '9.3.0', 'release': '2026112301', 'sha256': digest},
        {'component': 'ops', 'name': 'ops.run', 'version': '9.2.0', 'release': '2026100101', 'sha256': digest}]
    release['packages'] = [(v['component'], v['name']) for v in components]
    directory = job/'downloads'
    directory.mkdir()
    monkeypatch.setattr(cann.tempfile, 'mkdtemp', lambda **kw: str(directory))
    addresses=[]
    def download(address, **kw):
        addresses.append(address)
        value=io.BytesIO(b'package')
        value.url=address
        return value
    monkeypatch.setattr(cann.urllib.request, 'urlopen', download)
    monkeypatch.setattr(common, 'run', lambda *a, **kw: None)
    pins = {'components': components, 'artifacts': [{'name': v['name'], 'sha256': digest} for v in components]}
    report = cann.download_release(c, job, release, [], pins)
    assert addresses == ['https://packages.invalid/2026112301/toolkit.run', 'https://packages.invalid/2026100101/ops.run']
    assert report['artifacts'][1]['release'] == '2026100101'
    assert all(Path(v['path']).read_bytes() == b'package' for v in report['artifacts'])


def test_torch_update_resolves_matching_npu_and_dependency_changes(env_cfg, tmp_path, monkeypatch):
    before, job = managed(env_cfg, tmp_path)
    inventory = dict(before['packages'])
    monkeypatch.setattr(env, 'packages', lambda c: dict(inventory))
    candidate = dict(before['artifacts']['torch_npu'], sha256='new', source={
        **before['artifacts']['torch_npu']['source'], 'version': '2.11.0', 'date': '20261123'})
    def artifact(c, name, job):
        assert name == 'torch_npu' and c['python_env'][name]['version'] == '2.11.0'
        return candidate
    monkeypatch.setattr(env, 'artifact', artifact)
    locked=job/'pylock.toml'
    locked.write_text("".join('[[packages]]\nname="' + k + '"\nversion="' + v + '"\n'
                              for k, v in dict(inventory, torch='2.11.0', **{'torch-npu': '2.11.0', 'sympy': 'new'}).items()))
    def resolve(c, artifacts, job, previous, changed):
        assert str(previous) == before['lock']['path'] and set(changed) == {'torch', 'torch-npu'}
        assert artifacts['afx'] == before['artifacts']['afx']
        return locked
    monkeypatch.setattr(env, 'resolve', resolve)
    monkeypatch.setattr(env, 'sync', lambda *a: inventory.update(torch='2.11.0', **{'torch-npu': '2.11.0', 'sympy': 'new'}))
    monkeypatch.setattr(env, 'verify', lambda *a: None)
    monkeypatch.setattr(common, 'capture', lambda *a, **kw: 'test')
    env.update(env_cfg, job, {'torch': '2.11.0', 'torch_npu': 'latest'})
    after=common.read(env.state_path(env_cfg))
    assert after['packages']['torch'] == '2.11.0'
    assert after['packages']['autofusex'] == before['packages']['autofusex']
    assert after['cann'] == before['cann']


def test_save_resolves_actual_versions_and_blocks_mixed_cann(env_cfg, tmp_path, monkeypatch):
    pins = env.config_updates({'afx': 'latest', 'torch_npu': 'latest'},
        {'torch': '2.11.0', 'autofusex': '0.3.1'},
        {'torch_npu': {'source': {'version': '2.11.0', 'date': '20261123', 'sha256': 'a'*64}}}, {})
    assert pins['python_env']['afx']['version'] == '0.3.1'
    assert pins['python_env']['torch_version'] == '2.11.0'
    assert pins['python_env']['torch_npu']['date'] == '20261123'
    before, job = managed(env_cfg, tmp_path)
    common.write(job/'request.json', {'save_config': {'path': '/local/config.yaml'}})
    monkeypatch.setattr(env, 'packages', lambda c: before['packages'])
    monkeypatch.setattr(cann, 'prepare_update', lambda *a: {
        'release': '2026112301', 'retained_components': [{'release': '2026111201'}]})
    monkeypatch.setattr(env, 'sync', lambda *a: pytest.fail('must not mutate Python'))
    monkeypatch.setattr(cann, 'install_release', lambda *a, **k: pytest.fail('must not mutate CANN'))
    with pytest.raises(ValueError, match='mixed CANN'):
        env.update(env_cfg, job, {'cann': 'latest'})
    assert common.read(env.state_path(env_cfg)) == before


@pytest.mark.parametrize('arguments,expected', [
    (['--afx'], {'afx': 'latest'}),
    (['--triton-ascend'], {'triton_ascend': 'latest'}),
    (['--triton-ascend', '3.2.0.dev20261201'], {'triton_ascend': '3.2.0.dev20261201'}),
    (['--torch-npu'], {'torch_npu': 'latest'}),
    (['--cann', '--ops'], {'cann': 'latest', 'ops': True}),
    (['--afx', '--torch-npu', '--cann'], {'afx': 'latest', 'torch_npu': 'latest', 'cann': 'latest'}),
    (['--afx', '0.4.1', '--torch-npu', '20261123', '--cann', '20261123'],
     {'afx': '0.4.1', 'torch_npu': '20261123', 'cann': '20261123'}),
    (['--torch', '2.10.0+cpu', '--torch-npu'], {'torch': '2.10.0+cpu', 'torch_npu': 'latest'}),
])
def test_cli_update_optional_values(env_cfg, monkeypatch, arguments, expected):
    import sys
    from afxx import jobs
    monkeypatch.setattr(cli.workflow_config, 'config', lambda path: env_cfg)
    monkeypatch.setattr(jobs, 'local_preflight', lambda *args: None)
    seen = []
    monkeypatch.setattr(jobs, 'submit', lambda c,r,k,d: seen.append(r) or {'job': 'test', 'dry_run': True})
    monkeypatch.setattr(sys, 'argv', ['afxx', 'env', 'update', '--dry-run', *arguments])
    cli.main()
    assert seen[0]['updates'] == expected


@pytest.mark.parametrize('arguments', [['--torch'], ['--torch', '--afx'], ['--torch', 'latest']])
def test_cli_update_torch_requires_exact_value(env_cfg, monkeypatch, capsys, arguments):
    import sys
    import json
    from afxx import jobs
    monkeypatch.setattr(cli.workflow_config, 'config', lambda path: env_cfg)
    monkeypatch.setattr(jobs, 'local_preflight', lambda *args: None)
    monkeypatch.setattr(jobs, 'submit', lambda *args: pytest.fail('must not submit'))
    monkeypatch.setattr(sys, 'argv', ['afxx', 'env', 'update', *arguments])
    assert cli.cli() == 2
    error = json.loads(capsys.readouterr().out)['error']
    assert error['code'] == 'INVALID_ARGUMENT'
    if arguments == ['--torch']:
        assert '必须带版本号' in error['message']


@pytest.mark.parametrize('action', ['init', 'update'])
def test_environment_ids_are_automatic(env_cfg, monkeypatch, action):
    import sys
    from afxx import jobs
    monkeypatch.setattr(cli.workflow_config, 'config', lambda path: env_cfg)
    monkeypatch.setattr(jobs, 'local_preflight', lambda *args: None)
    keys = []
    monkeypatch.setattr(jobs, 'submit', lambda c,r,k,d: keys.append(k) or {'job': k, 'dry_run': True})
    monkeypatch.setattr(sys, 'argv', ['afxx', 'env', action, '--dry-run'] + (['--afx'] if action == 'update' else []))
    cli.main()
    cli.main()
    assert keys[0] != keys[1]
    assert all(__import__('re').fullmatch(r'ENV-' + action.upper() + ('-AFX' if action == 'update' else '') + r'-[0-9]{8}T[0-9]{12}Z', key) for key in keys)


@pytest.mark.parametrize('action', ['init', 'update', 'check'])
def test_environment_rejects_user_id(monkeypatch, capsys, action):
    import sys, json
    monkeypatch.setattr(sys, 'argv', ['afxx', 'env', action, '--workflow-id', 'custom'])
    assert cli.cli() == 2
    assert json.loads(capsys.readouterr().out)['error']['code'] == 'INVALID_ARGUMENT'


@pytest.mark.parametrize('action', ['init', 'update', 'check'])
@pytest.mark.parametrize('extra', [{'workflow_id': 'custom'}, {'arguments': ['--workflow-id=custom']}])
def test_mcp_environment_rejects_user_id(monkeypatch, action, extra):
    from test_mcp_tools import call
    from afxx import mcp_server, mcp_operations
    monkeypatch.setattr(mcp_operations, 'submit', lambda *a: pytest.fail('must not submit'))
    result = call(mcp_server.create_server('/config'), 'afxx_run', {'command': 'env '+action, **extra})
    assert result.structuredContent['error']['code'] == 'INVALID_ARGUMENT'


@pytest.mark.parametrize('action', ['init', 'update'])
def test_mcp_environment_auto_id_not_forwarded(monkeypatch, action):
    from test_mcp_tools import call
    from afxx import mcp_server, mcp_operations
    seen = []
    monkeypatch.setattr(mcp_operations, 'submit', lambda command,args,path,key: seen.append((args,key)) or {'ok': True})
    call(mcp_server.create_server('/config'), 'afxx_run', {'command': 'env '+action, 'arguments': ['--afx'] if action == 'update' else []})
    assert seen[0][1] is None  # Allocated atomically by the operation store.
    assert '--workflow-id' not in seen[0][0]


@pytest.mark.parametrize('torch_version', ['2.10.0+cpu', '2.10.0'])
@pytest.mark.parametrize('selection', [{'torch_npu': '20261015'}, {'afx': 'latest'}])
def test_update_uses_installed_torch_index(env_cfg, tmp_path, torch_version, selection):
    import copy
    from afxx import config
    before, _ = managed(env_cfg, tmp_path)
    before['packages']['torch'] = torch_version
    before['stable_requirements'] = ['torch==' + torch_version, 'numpy']
    original = copy.deepcopy(env_cfg)
    result = env.update_config(env_cfg, before, selection)['python_env']
    assert result['torch_index_url'] == (config.package_source('torch_cpu_index') if torch_version.endswith('+cpu') else None)
    assert result['stable_requirements'] == before['stable_requirements']
    if 'torch_npu' in selection:
        assert result['torch_npu']['version'] == '2.10.0'
        assert result['torch_npu']['date'] == '20261015'
        assert result['afx'] == before['artifacts']['afx']['source']
    assert env_cfg == original


def write_inventory(path, inventory):
    import json
    path.write_text(''.join('[[packages]]\nname=' + json.dumps(name) + '\nversion=' + json.dumps(version) + '\n'
                            for name, version in inventory.items()))
    return path


@pytest.mark.parametrize('failure', [False, True])
def test_external_afx_upgrade_preserved_on_update_and_rollback(env_cfg, tmp_path, monkeypatch, failure):
    before, job = managed(env_cfg, tmp_path)
    inventory = dict(before['packages'], autofusex='0.7.0', extra='1.0')
    actual = dict(inventory)
    monkeypatch.setattr(env, 'packages', lambda c: dict(inventory))
    candidates = []
    def artifact(c, name, target):
        candidates.append((name, dict(c['python_env'][name])))
        version = '0.7.0' if name == 'afx' else 'new'
        return dict(before['artifacts'][name], sha256=version,
                    source=dict(c['python_env'][name]), metadata={'version': version})
    monkeypatch.setattr(env, 'artifact', artifact)
    baseline_lock = job / 'baseline.toml'
    new_lock = job / 'new.toml'
    resolutions = []
    def resolve(c, artifacts, target, previous=None, changed=()):
        resolutions.append(changed)
        if not changed:
            assert env.read_lock(previous)['autofusex']['version'] == '0.7.0'
            return write_inventory(baseline_lock, actual)
        assert str(previous) == str(baseline_lock)
        assert artifacts['afx']['metadata']['version'] == '0.7.0'
        return write_inventory(new_lock, dict(actual, **{'torch-npu': 'new'}))
    monkeypatch.setattr(env, 'resolve', resolve)
    def sync(c, lock, target, changed):
        inventory.clear()
        inventory.update({k: v['version'] for k, v in env.read_lock(lock).items()})
    monkeypatch.setattr(env, 'sync', sync)
    def verify(*args):
        if failure and inventory['torch-npu'] == 'new':
            raise ValueError('new package failed')
    monkeypatch.setattr(env, 'verify', verify)
    monkeypatch.setattr(common, 'capture', lambda *a, **kw: 'test')
    if failure:
        with pytest.raises(ValueError, match='new package failed'):
            env.update(env_cfg, job, {'torch_npu': 'latest'})
        assert inventory == actual
    else:
        env.update(env_cfg, job, {'torch_npu': 'latest'})
        assert inventory['torch-npu'] == 'new'
    assert inventory['autofusex'] == '0.7.0'
    assert inventory['extra'] == '1.0'
    assert candidates[0] == ('afx', {'version': '0.7.0'})
    report = common.read(job / 'result.json')
    assert report['environment_drift']['autofusex']['actual'] == '0.7.0'
    assert common.read(env.state_path(env_cfg))['packages']['autofusex'] == '0.7.0'


def test_unrecoverable_actual_baseline_never_installs(env_cfg, tmp_path, monkeypatch):
    before, job = managed(env_cfg, tmp_path)
    monkeypatch.setattr(env, 'packages', lambda c: dict(before['packages'], autofusex='0.7.0'))
    monkeypatch.setattr(env, 'artifact', lambda *a: (_ for _ in ()).throw(OSError('source unavailable')))
    monkeypatch.setattr(env, 'sync', lambda *a: pytest.fail('must not mutate'))
    with pytest.raises(common.WorkflowError) as caught:
        env.update(env_cfg, job, {'torch_npu': 'latest'})
    assert caught.value.code == 'UPDATE_BASELINE_UNAVAILABLE'
    assert common.read(env.state_path(env_cfg)) == before


def test_cann_only_ignores_python_drift_and_missing_caches(env_cfg, tmp_path, monkeypatch):
    env_cfg['cann'] = {}
    from pathlib import Path
    before, job = managed(env_cfg, tmp_path)
    Path(before['lock']['path']).unlink()
    Path(before['artifacts']['afx']['path']).unlink()
    monkeypatch.setattr(env, 'packages', lambda c: dict(before['packages'], autofusex='0.7.0'))
    monkeypatch.setattr(env, 'validate', lambda *a: pytest.fail('no full Python validation'))
    monkeypatch.setattr(env, 'artifact', lambda *a: pytest.fail('no wheels needed'))
    monkeypatch.setattr(env, 'verify', lambda *a: pytest.fail('no Python loading check'))
    monkeypatch.setattr(env, 'sync', lambda *a: pytest.fail('no Python mutation'))
    monkeypatch.setattr(cann, 'prepare_update', lambda *a: {'release': 'new'})
    monkeypatch.setattr(cann, 'install_release', lambda *a, **kw: None)
    monkeypatch.setattr(env, 'installed_cann', lambda *a: {'date': '20261127', 'release': 'new'})
    env.update(env_cfg, job, {'cann': 'latest'})
    state = common.read(env.state_path(env_cfg))
    assert state['cann']['release'] == 'new'
    assert state['packages'] == before['packages']  # Do not claim to have refreshed the Python snapshot.


def test_same_resolved_paths_and_new_connection_alias_allowed(env_cfg, tmp_path, monkeypatch):
    from pathlib import Path
    before, job = managed(env_cfg, tmp_path)
    alias = tmp_path / 'venv-alias'
    alias.symlink_to(env_cfg['runtime']['venv_dir'])
    env_cfg['runtime']['venv_dir'] = str(alias)
    env_cfg['connection']['environment'] = 'renamed-connection'
    monkeypatch.setattr(env, 'packages', lambda c: before['packages'])
    monkeypatch.setattr(cann, 'prepare_update', lambda *a: None)
    env.update(env_cfg, job, {'cann': 'latest'})
    env_cfg['runtime']['venv_dir'] = str(tmp_path / 'different')
    with pytest.raises(ValueError, match='paths differ'):
        env.update(env_cfg, job, {'cann': 'latest'})


def test_dependency_closure_protects_other_key_components(env_cfg, monkeypatch):
    import json
    # Exercise real traversal, not the fixture's transaction stub.
    graph = {'autofusex': ['common-dep', 'torch'], 'common-dep': ['leaf'], 'torch': ['torch-dep']}
    monkeypatch.setattr(common, 'capture', lambda *a, **kw: json.dumps(graph))
    artifacts = {'afx': {'metadata': {'name': 'autofusex', 'requires': ['new-dep>=2', 'torch-npu']}}}
    assert set(DEPENDENCY_CHANGES(env_cfg, ['autofusex'], artifacts)) == {'autofusex', 'common-dep', 'leaf', 'new-dep'}


@pytest.mark.parametrize('missing', ['lock', 'wheel'])
def test_missing_historical_material_is_rebuilt(env_cfg, tmp_path, monkeypatch, missing):
    from pathlib import Path
    before, job = managed(env_cfg, tmp_path)
    target = before['lock']['path'] if missing == 'lock' else before['artifacts']['afx']['path']
    Path(target).unlink()
    restored = []
    def artifact(c, name, target):
        restored.append(name)
        return dict(before['artifacts'][name], metadata={'version': 'old'})
    monkeypatch.setattr(env, 'artifact', artifact)
    lock = write_inventory(job / 'recovered.toml', before['packages'])
    monkeypatch.setattr(env, 'resolve', lambda *a, **kw: lock)
    baseline = env.update_baseline(env_cfg, before, dict(before['packages']), job)
    assert baseline['lock']['path'] == str(lock)
    assert baseline['packages'] == before['packages']
    assert bool(restored) == (missing == 'wheel')


def test_status_reports_drift_and_resolved_plan():
    from afxx.job_view import status_view
    report = {'environment_drift': {'autofusex': {'recorded': '0.6.1', 'actual': '0.7.0'}},
              'package_plan': {'torch-npu': {'before': 'old', 'after': 'new'}}}
    result = status_view({'task_type': 'update', 'state': 'running', 'result.json': report})
    assert result['update']['environment_drift'] == report['environment_drift']
    assert result['update']['package_plan'] == report['package_plan']


@pytest.mark.parametrize('extra', [[], ['--detach'], ['--dry-run'], ['--save-config']])
def test_bare_update_rejected_before_config_or_remote(monkeypatch, capsys, extra):
    import sys, json
    monkeypatch.setattr(sys,'argv',['afxx','env','update',*extra])
    monkeypatch.setattr(cli.workflow_config,'config',lambda *a:pytest.fail('must reject before config'))
    assert cli.cli() == 2
    error=json.loads(capsys.readouterr().out)['error']
    assert error['code']=='INVALID_ARGUMENT' and '请指定具体组件' in error['message']


def test_mcp_bare_update_rejected_without_operation(monkeypatch):
    from test_mcp_tools import call
    from afxx import mcp_server, mcp_operations
    monkeypatch.setattr(mcp_operations,'submit',lambda *a:pytest.fail('must not create operation'))
    result=call(mcp_server.create_server(),'afxx_run',{'command':'env update'})
    assert result.structuredContent['error']['code']=='INVALID_ARGUMENT'
    assert '请指定具体组件' in result.structuredContent['error']['message']


@pytest.mark.parametrize('updates,component', [
    ({'afx': 'latest'}, 'AFX'),
    ({'torch_npu': '20261127'}, 'TORCH-NPU'),
    ({'cann': 'latest', 'ops': True}, 'CANN-OPS'),
    ({'torch_npu': 'latest', 'torch': '2.10.0+cpu'}, 'TORCH-TORCH-NPU'),
    ({'afx': 'latest', 'triton_ascend': 'latest'}, 'AFX-TRITON-ASCEND'),
])
def test_update_id_contains_selected_components(env_cfg, monkeypatch, updates, component):
    from afxx import jobs
    import re
    monkeypatch.setattr(jobs, 'submit', lambda c, r, key, dry: key)
    request = {'command': 'update', 'updates': updates}
    key = jobs.submit_environment(env_cfg, request, True)
    assert re.fullmatch('ENV-UPDATE-' + component + '-[0-9]{8}T[0-9]{12}Z', key)
    reverse = dict(request, updates=dict(reversed(list(updates.items()))))
    assert jobs.submit_environment(env_cfg, reverse, True).startswith('ENV-UPDATE-' + component + '-')


def test_update_preserves_custom_torch_index(env_cfg, tmp_path):
    before, _ = managed(env_cfg, tmp_path)
    env_cfg['python_env']['torch_index_url'] = 'https://download.pytorch.org/whl/cpu'
    result = env.update_config(env_cfg, before, {'torch_npu': 'latest'})
    assert result['python_env']['torch_index_url'] == env_cfg['python_env']['torch_index_url']


@pytest.mark.parametrize('dry_run', [True, False])
@pytest.mark.parametrize('explicit_root', [True, False])
def test_update_uses_normalized_workspace_and_freezes_paths(cfg, tmp_path, monkeypatch, dry_run, explicit_root):
    from pathlib import Path
    from afxx import config, jobs
    raw = dict(cfg)
    if explicit_root:
        raw['afxx_root'] = str(tmp_path/'afxx-root')
    normalized = config.validate_config(config.normalize_config(raw))
    assert config.normalize_config(normalized) == normalized
    root = Path(raw['afxx_root']) if explicit_root else Path(normalized['remote']['state_dir']).parent
    probes = []
    monkeypatch.setattr(jobs, 'remote', lambda c, args: probes.append(args[-1]) or {'state':'not_found'})
    submit = jobs.submit
    monkeypatch.setattr(jobs, 'submit', lambda c, request, key, dry: submit(c, request, key, True))
    result = jobs.submit_environment(normalized, {'command':'update', 'updates':{'triton_ascend':'latest'}}, dry_run)
    relative = common.grouped_path({'command':'update'}, result['job_id'])
    assert result['remote'] == str(root/relative)
    assert probes == ([] if dry_run else [result['remote']])
    frozen = config.frozen_config(normalized, result['job_id'])
    assert common.remote_job(frozen, result['job_id']) == root/relative
    if not explicit_root:
        assert 'workspace' not in frozen['remote']


def test_legacy_workspace_can_be_tmp():
    from pathlib import Path
    assert common.remote_workspace({'remote':{'state_dir':'/tmp/state'}}) == Path('/tmp')


def test_tf_update_without_config_section_uses_defaults(env_cfg, tmp_path, monkeypatch):
    from afxx.environment import tf_env
    before, job = managed(env_cfg, tmp_path)
    assert 'tf_env' not in env_cfg
    monkeypatch.setattr(env, 'packages', lambda c: before['packages'])
    seen = []
    monkeypatch.setattr(tf_env, 'install', lambda c, job, **kw: seen.append((c, kw)))
    env.update(env_cfg, job, {'tf': True})
    assert 'tf_env' not in env_cfg
    assert seen and seen[0][1] == {'upgrade': True}
    settings = seen[0][0]['tf_env']
    root = Path(env_cfg['runtime']['venv_dir']).parent / 'envs/tf'
    assert settings['enabled'] is True
    assert settings['root'] == str(root)
    assert settings['plugin_dir'] == str(root / 'tfplugin')
    assert common.read(job / 'result.json')['components'] == ['tf']
