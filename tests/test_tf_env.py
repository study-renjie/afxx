import json
from pathlib import Path

from afxx import bundle, config
from afxx.environment import tf_env


def test_tf_init_template_enables_isolated_profile(tmp_path):
    output = tmp_path / "config.yaml"
    config.write_template(tmp_path, output, environment="test", afxx_root="/mnt/work", mlir=False)
    c = config.config(output)
    assert c["tf_env"]["enabled"] is True
    assert c["tf_env"]["root"] == "/mnt/work/envs/tf"
    assert c["tf_env"]["plugin_dir"] == "/mnt/work/envs/tf/tfplugin"
    assert c["tf_env"]["index_url"] == config.package_source("python_index")


def test_tf_installer_invokes_independent_profile(tmp_path, monkeypatch, cfg):
    root = tmp_path / "tf"
    cfg["tf_env"] = {
        "enabled": True,
        "root": str(root),
        "python": "/usr/bin/python3.7",
        "tensorflow_whl": "/packages/tensorflow-1.15.0.whl",
        "plugin_whl": "/packages/npu_bridge-1.15.0.whl",
        "plugin_dir": str(root / "tfplugin"),
        "index_url": "https://mirror.example/simple",
    }
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        root.mkdir(parents=True, exist_ok=True)
        (root / "env.json").write_text(json.dumps({
            "profile": "tf",
            "framework": "TF",
            "python": str(root / "venv" / "bin" / "python"),
            "tensorflow": "1.15",
        }))

    monkeypatch.setattr(tf_env.workflow_common, "run", fake_run)
    result = tf_env.install(cfg, tmp_path)
    assert result["state"] == "ready"
    command = calls[0]
    assert command[0] == "bash"
    assert command[1].endswith("afxx/resources/install_tf115_env.sh")
    for flag, value in (
        ("--root", str(root)),
        ("--python", "/usr/bin/python3.7"),
        ("--tensorflow-whl", "/packages/tensorflow-1.15.0.whl"),
        ("--plugin-whl", "/packages/npu_bridge-1.15.0.whl"),
        ("--tfplugin-install-path", str(root / "tfplugin")),
        ("--cann-root", str(Path(cfg["runtime"]["install_root"]).resolve())),
    ):
        assert command[command.index(flag) + 1] == value
    assert (tmp_path / "result.json").exists()


def test_tf_init_skips_absent_or_disabled_profile(tmp_path, cfg, monkeypatch):
    monkeypatch.setattr(tf_env.workflow_common, "run", lambda *a, **k: pytest_fail("must not run"))
    assert tf_env.install(cfg, tmp_path)["state"] == "skipped"
    cfg["tf_env"] = {"enabled": False, "root": str(tmp_path / "tf")}
    assert tf_env.install(cfg, tmp_path)["state"] == "skipped"


def test_tf_installer_is_in_frozen_runtime_bundle(cfg):
    receipt = bundle.prepare(cfg)
    directory = Path(cfg["local"]["state_dir"]) / "runtimes" / receipt["sha256"]
    manifest = json.loads((directory / "runtime.json").read_text())
    assert "afxx/resources/install_tf115_env.sh" in manifest["files"]
    assert (directory / "afxx/resources/install_tf115_env.sh").is_file()


def pytest_fail(message):
    raise AssertionError(message)


def test_tf_installer_includes_torch_for_testdev_shared_libs():
    script = Path("afxx/resources/install_tf115_env.sh").read_text()
    assert '"torch==1.11.0"' in script
    assert "import torch" in script
    assert '"torch": torch.__version__' in script


def test_tf_installer_has_network_resilience_defaults():
    script = Path("afxx/resources/install_tf115_env.sh").read_text()
    assert "repo.huaweicloud.com/repository/pypi/simple" in script
    assert '--timeout "${PIP_TIMEOUT:-60}"' in script
    assert '--retries "${PIP_RETRIES:-5}"' in script
    assert "unset PYTHONPATH PYTHONHOME" in script


def test_tf_update_selection_and_upgrade_flag(tmp_path, monkeypatch, cfg):
    from afxx.environment import python as env_python
    assert env_python.validate_selection({'tf': True}) == {'tf': True}
    root = tmp_path / 'tf'
    cfg['tf_env'] = {
        'enabled': True, 'root': str(root), 'python': '/usr/bin/python3.7',
        'tensorflow_whl': None, 'plugin_whl': '/packages/npu_bridge-1.15.0.whl',
        'plugin_dir': str(root / 'tfplugin'), 'index_url': None,
    }
    calls = []
    def fake_run(argv, **kwargs):
        calls.append(argv)
        root.mkdir(parents=True, exist_ok=True)
        (root / 'env.json').write_text(json.dumps({
            'profile': 'tf', 'framework': 'TF',
            'python': str(root / 'venv' / 'bin' / 'python'), 'tensorflow': '1.15',
        }))
    monkeypatch.setattr(tf_env.workflow_common, 'run', fake_run)
    tf_env.install(cfg, tmp_path, upgrade=True)
    assert '--upgrade' in calls[0]


def test_worker_surfaces_environment_error_message(cfg, tmp_path, monkeypatch):
    import subprocess
    from afxx import common, jobs
    from afxx.environment import bootstrap
    job = tmp_path / 'job'
    common.write(job / 'config.yaml', cfg)
    common.write(job / 'request.json', {'command': 'update', 'updates': {'tf': True}})
    monkeypatch.setattr(jobs.workflow_config, 'validate_config', lambda c: c)
    monkeypatch.setattr(bootstrap, 'prepare', lambda *args: '/python')
    def fail(*args, **kwargs):
        common.write(job / 'result.json', {
            'state': 'failed', 'error': 'tf_env 未启用：请配置 tf_env',
            'error_code': 'TF_ENV_DISABLED',
        })
        raise subprocess.CalledProcessError(2, 'installer')
    monkeypatch.setattr(common, 'run', fail)
    assert jobs.worker(job) == 1
    status = common.read(job / 'status.json')
    assert status['error_code'] == 'TF_ENV_DISABLED'
    assert 'tf_env 未启用' in status['error']


def test_tf_update_settings_default_without_config_section(cfg):
    assert 'tf_env' not in cfg
    settings = tf_env.update_settings(cfg)
    root = Path(cfg['runtime']['venv_dir']).parent / 'envs/tf'
    assert settings == {
        'enabled': True,
        'root': str(root),
        'python': None,
        'tensorflow_whl': None,
        'plugin_whl': None,
        'plugin_dir': str(root / 'tfplugin'),
        'index_url': config.package_source('python_index'),
    }
    cfg['tf_env'] = {
        'enabled': False, 'root': '/mnt/work/envs/tf', 'python': None,
        'tensorflow_whl': None, 'plugin_whl': None,
        'plugin_dir': '/mnt/work/envs/tf/tfplugin', 'index_url': None,
    }
    assert tf_env.update_settings(cfg)['enabled'] is True
    assert tf_env.update_settings(cfg)['root'] == '/mnt/work/envs/tf'


def test_tf_installer_discovers_workspace_plugin_wheel(tmp_path, monkeypatch, cfg):
    import platform
    workspace = tmp_path / 'work'
    root = workspace / 'envs/tf'
    cfg['tf_env'] = {
        'enabled': True, 'root': str(root), 'python': '/usr/bin/python3.7',
        'tensorflow_whl': None, 'plugin_whl': None,
        'plugin_dir': str(root / 'tfplugin'), 'index_url': None,
    }
    wheel = workspace / ('npu_bridge-1.15.0-py3-none-manylinux2014_' + platform.machine() + '.whl')
    wheel.parent.mkdir(parents=True)
    wheel.write_bytes(b'wheel')
    calls = []
    def fake_run(argv, **kwargs):
        calls.append(argv)
        root.mkdir(parents=True, exist_ok=True)
        (root / 'env.json').write_text(json.dumps({
            'profile': 'tf', 'framework': 'TF',
            'python': str(root / 'venv' / 'bin' / 'python'), 'tensorflow': '1.15',
        }))
    monkeypatch.setattr(tf_env.workflow_common, 'run', fake_run)
    tf_env.install(cfg, tmp_path)
    command = calls[0]
    assert command[command.index('--plugin-whl') + 1] == str(wheel)


def test_tf_installer_fresh_venv_with_upgrade_installs_dependencies():
    script = Path('afxx/resources/install_tf115_env.sh').read_text()
    assert 'FRESH_VENV=0' in script
    assert 'REINSTALL=0' in script
    assert 'if [[ "$REINSTALL" == "1" ]]; then' in script
    assert '--force-reinstall --no-deps "tensorflow-cpu==1.15"' in script
    assert 'run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "tensorflow-cpu==1.15" "protobuf<3.21"' in script


def test_tf_installer_bootstraps_python37_when_missing():
    script = Path('afxx/resources/install_tf115_env.sh').read_text()
    assert 'Miniconda3-py37_4.12.0-Linux-${ARCH}.sh' in script
    assert 'mirrors.tuna.tsinghua.edu.cn/anaconda/miniconda' in script
    assert 'repo.anaconda.com/miniconda' in script
    assert 'bash "$installer" -b -p "$ROOT/python"' in script


def test_tf_installer_accepts_conda_python_37_13():
    script = Path('afxx/resources/install_tf115_env.sh').read_text()
    assert '5 <= v.micro <= 13' in script


def test_tf_installer_removes_stale_venv_symlink():
    script = Path('afxx/resources/install_tf115_env.sh').read_text()
    assert 'if [[ -L "$VENV" && ! -x "$VENV/bin/python" ]]' in script
    assert 'rm -f "$VENV"' in script
