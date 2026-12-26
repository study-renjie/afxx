"""Agent response and retry contracts; no NPU or network needed."""

import afxx.cli
import afxx.cli as w
import shutil
from afxx import common as workflow_common
from afxx import execution as workflow_execution
from afxx import jobs as workflow_jobs
from afxx import source as workflow_source

import concurrent.futures
import json
from pathlib import Path
import subprocess
import sys
import time
import pytest


def request(command="check"):
    return {
        "command": command,
        "seeds": [],
        "batch": False,
        "deployment": None,
    }


def test_same_request_reuses_frozen_snapshot_and_conflicts(cfg):
    first = workflow_jobs.submit(cfg, request("deploy"), "stable-id", True)
    source = Path(first["local"]) / "snapshot/old.cpp"
    assert source.read_text() == "old"
    (Path(cfg["local"]["source_dir"]) / "old.cpp").write_text("new edit")
    second = workflow_jobs.submit(cfg, request("deploy"), "stable-id", True)
    assert second["job"] == first["job"] and second["reused"]
    assert source.read_text() == "old"
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.submit(cfg, request("check"), "stable-id", True)
    assert error.value.code == "REQUEST_CONFLICT"


def test_concurrent_local_submission_has_one_job(cfg):
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: workflow_jobs.submit(cfg, request(), "shared", True), range(2)
            )
        )
    assert results[0]["job"] == results[1]["job"]
    assert sorted(r["reused"] for r in results) == [False, True]


def test_lost_launch_reply_retries_without_upload_or_launch(cfg, monkeypatch):
    monkeypatch.setattr(workflow_jobs, "ensure_runtime", lambda *a: None)
    status = {"state": "not_found"}
    launches, uploads = [], []

    def query(c, job, action="status"):
        if action == "launch":
            launches.append(job)
            status.update(state="running", job=job)
            raise workflow_common.WorkflowError("REMOTE_UNAVAILABLE", "reply lost")
        return dict(status)

    monkeypatch.setattr(workflow_jobs, "query_job", query)
    monkeypatch.setattr(workflow_common, "run", lambda argv, **kw: uploads.append(argv))
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.submit(cfg, request(), "retry", False)
    assert error.value.data["job_id"] == "retry"
    result = workflow_jobs.submit(cfg, request(), "retry", False)
    assert result["state"] == "running"
    assert len(launches) == len(uploads) == 1
    assert result["job"] == error.value.data["job"]


def test_transfer_failure_retries_same_job(cfg, monkeypatch):
    monkeypatch.setattr(workflow_jobs, "ensure_runtime", lambda *a: None)
    uploads = []
    monkeypatch.setattr(
        workflow_jobs,
        "query_job",
        lambda c, job, action: {
            "state": "running" if action == "launch" else "not_found"
        },
    )

    def upload(argv, **kwargs):
        uploads.append(argv)
        if len(uploads) == 1:
            raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(workflow_common, "run", upload)
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.submit(cfg, request(), "transfer", False)
    assert error.value.code == "TRANSFER_FAILED"
    result = workflow_jobs.submit(cfg, request(), "transfer", False)
    assert result["job"] == error.value.data["job"]
    assert uploads[0] == uploads[1]


def test_interrupted_preparation_never_reuses_partial_snapshot(cfg, monkeypatch):
    monkeypatch.setattr(
        workflow_source,
        "snapshot",
        lambda *a: (_ for _ in ()).throw(OSError("interrupted")),
    )
    with pytest.raises(workflow_common.WorkflowError) as first:
        workflow_jobs.submit(cfg, request("deploy"), "partial", True)
    assert first.value.code == "PREPARATION_FAILED"
    with pytest.raises(workflow_common.WorkflowError) as retry:
        workflow_jobs.submit(cfg, request("deploy"), "partial", True)
    assert retry.value.code == "PREPARATION_INCOMPLETE"


def test_remote_concurrent_launch_and_uncertain_intent(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "afxx").mkdir()
    # Match the uploaded regular package so an installed AFXX cannot shadow it.
    (job / "afxx/__init__.py").touch()
    (job / "afxx/worker.py").write_text(
        "from pathlib import Path\np=Path(__file__).parent.parent/'starts'\nwith p.open('a') as f:f.write('start\\n')\n"
    )

    workflow_common.write(job / "request.json", {"runtime": {"path": str(job)}})

    def launch():
        result = subprocess.run(
            [sys.executable, "-c", workflow_jobs.REMOTE_JOB, str(job), "launch"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: launch(), range(2)))
    for _ in range(100):
        if (job / "starts").exists():
            break
        time.sleep(0.02)
    assert (job / "starts").read_text() == "start\n"
    # A crash between writing the intent and recording the PID must not launch again.
    (job / "status.json").unlink()
    (job / "launch.json").write_text('{"state":"starting"}')
    assert launch()["state"] == "unknown"
    assert (job / "starts").read_text() == "start\n"


@pytest.mark.parametrize("use_default", [True, False])
def test_doctor_has_no_task_or_remote_side_effect(
    cfg, tmp_path, monkeypatch, capsys, use_default
):
    script = tmp_path / "tool" / "afxx/cli.py"
    monkeypatch.setattr(w, "__file__", str(script))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    p = (
        tmp_path / ".config/afxx/config.yaml"
        if use_default
        else tmp_path / "custom.yaml"
    )
    workflow_common.write(p, cfg)
    args = [] if use_default else ["--config", str(p)]
    monkeypatch.setattr(sys, "argv", ["afxx/cli.py", "doctor", *args])
    calls = []
    monkeypatch.setattr(workflow_jobs, "local_preflight", lambda *a: calls.append(a))
    monkeypatch.setattr(
        workflow_jobs,
        "query_job",
        lambda *a: pytest.fail("doctor must not connect to NPU"),
    )
    assert afxx.cli.cli() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["data"]["login"] == "passed"
    assert calls == [("deploy", False, cfg["connection"])]
    assert not Path(cfg["local"]["state_dir"]).exists()


@pytest.mark.parametrize(
    "args,code",
    [
        ([], "INVALID_ARGUMENT"),
        (["doctor", "--config", "/missing/config.yaml"], "CONFIG_INVALID"),
        (
            ["check", "--config", "/missing/config.yaml", "--workflow-id", "bad id"],
            "INVALID_ARGUMENT",
        ),
    ],
)
def test_cli_errors_are_single_json_response(args, code):
    result = subprocess.run(
        [sys.executable, "-m", "afxx.cli", *args], capture_output=True, text=True
    )
    assert result.returncode == 2
    envelope = json.loads(result.stdout)
    assert not envelope["ok"] and envelope["error"]["code"] == code


def test_auth_error_code_and_no_raw_service_output(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/" + name)

    def run(argv, **kw):
        if argv == ["npussh", "list"]:
            return subprocess.CompletedProcess(argv, 1, "", "尚未登录 secret-account")
        return subprocess.CompletedProcess(argv, 0, "v20.1.0", "")

    monkeypatch.setattr(workflow_common, "run", run)
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.local_preflight("check")
    assert error.value.code == "AUTH_REQUIRED"
    assert "secret-account" not in str(error.value)


def test_worker_phase_error_code(cfg, tmp_path, monkeypatch):
    job = tmp_path / "job"
    job.mkdir()
    workflow_common.write(job / "config.yaml", cfg)
    workflow_common.write(job / "request.json", request("deploy"))

    def fail(c, directory):
        workflow_common.phase(directory, "build")
        raise ValueError("build failed")

    monkeypatch.setattr(workflow_execution, "deploy", fail)
    assert workflow_jobs.worker(job) == 1
    assert workflow_common.read(job / "status.json")["error_code"] == "BUILD_FAILED"


def test_status_failure_is_successful_query(cfg, tmp_path, monkeypatch, capsys):
    workflow_common.write(workflow_common.local_job(cfg, "ENV-INIT-test") / "config.yaml", cfg)
    p = tmp_path / "config.yaml"
    workflow_common.write(p, cfg)
    monkeypatch.setattr(
        sys, "argv", ["afxx/cli.py", "env", "status", "--config", str(p), "--job-id", "ENV-INIT-test"]
    )
    monkeypatch.setattr(workflow_jobs, "local_preflight", lambda *a: None)
    monkeypatch.setattr(
        workflow_jobs,
        "query_status",
        lambda *a, **kw: {"state": "failed", "error_code": "ENV_INIT_FAILED"},
    )
    assert afxx.cli.cli() == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] and envelope["data"]["state"] == "failed"
    assert envelope["data"]["error_code"] == "ENV_INIT_FAILED"


@pytest.mark.parametrize("output", ["noise", "[]", '{"state":"unexpected"}'])
def test_remote_protocol_failure_is_typed(cfg, monkeypatch, output):
    monkeypatch.setattr(
        workflow_common,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, output, ""),
    )
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.query_job(cfg, "a" * 32)
    assert error.value.code == "REMOTE_UNAVAILABLE"


@pytest.mark.parametrize(
    "remote_state", ["queued", "running", "success", "failed", "unknown"]
)
def test_local_snapshot_cleanup_requires_confirmed_launch(
    cfg, monkeypatch, remote_state
):
    monkeypatch.setattr(workflow_jobs, "query_job", lambda *a: {"state": remote_state})
    result = workflow_jobs.submit(cfg, request("deploy"), "cleanup", False)
    local = Path(result["local"])
    assert (local / "snapshot").exists() == (remote_state == "unknown")
    assert (local / "source.json").is_file()
    assert (local / "config.yaml").is_file()
    assert (local / "request.json").is_file()
    if remote_state != "unknown":
        assert result["local_snapshot_cleanup"]["state"] == "complete"
        saved = workflow_common.read(
            Path(cfg["local"]["state_dir"])
            / "requests"
            / (workflow_common.digest("cleanup") + ".json")
        )
        assert saved["remote_accepted"]
    retry = workflow_jobs.submit(cfg, request("deploy"), "cleanup", False)
    assert retry["job"] == result["job"] and retry["reused"]


def test_cleaned_submission_cannot_restart_missing_remote_job(cfg, monkeypatch):
    monkeypatch.setattr(workflow_jobs, "query_job", lambda *a: {"state": "success"})
    result = workflow_jobs.submit(cfg, request("deploy"), "retired", False)
    assert not (Path(result["local"]) / "snapshot").exists()
    monkeypatch.setattr(workflow_jobs, "query_job", lambda *a: {"state": "not_found"})
    monkeypatch.setattr(
        workflow_common, "run", lambda *a, **kw: pytest.fail("must not upload/relaunch")
    )
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.submit(cfg, request("deploy"), "retired", False)
    assert error.value.code == "REMOTE_TASK_LOST"


def test_status_cleans_snapshot_after_lost_launch_reply(cfg, monkeypatch):
    monkeypatch.setattr(workflow_jobs, "ensure_runtime", lambda *a: None)
    monkeypatch.setattr(workflow_jobs, "prepare_source_reuse", lambda *a: False)
    status = {"state": "not_found"}

    def query(c, job, action="status"):
        if action == "launch":
            status["state"] = "running"
            raise workflow_common.WorkflowError("REMOTE_UNAVAILABLE", "reply lost")
        return dict(status)

    original = workflow_common.run
    monkeypatch.setattr(workflow_jobs, "query_job", query)
    # Real Git capture is needed to freeze source; only mock upload.
    monkeypatch.setattr(
        workflow_common,
        "run",
        lambda argv, **kw: None if argv[0] == "npursync" else original(argv, **kw),
    )
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.submit(cfg, request("deploy"), "lost-reply", False)
    local = Path(error.value.data["local"])
    assert (local / "snapshot").exists()
    report = workflow_jobs.cleanup_after_status(cfg, local.name, status)
    assert report["state"] == "complete" and not (local / "snapshot").exists()


def test_upload_failure_retains_snapshot(cfg, monkeypatch):
    monkeypatch.setattr(workflow_jobs, "ensure_runtime", lambda *a: None)
    monkeypatch.setattr(workflow_jobs, "prepare_source_reuse", lambda *a: False)
    monkeypatch.setattr(workflow_jobs, "query_job", lambda *a: {"state": "not_found"})
    original = workflow_common.run

    def fail_upload(argv, **kw):
        if argv[0] == "npursync":
            raise subprocess.CalledProcessError(1, argv)
        return original(argv, **kw)

    monkeypatch.setattr(workflow_common, "run", fail_upload)
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.submit(cfg, request("deploy"), "upload-fail", False)
    assert error.value.code == "TRANSFER_FAILED"
    assert (Path(error.value.data["local"]) / "snapshot").is_dir()


def test_local_cleanup_error_keeps_acknowledgement_and_task_success(cfg, monkeypatch):
    monkeypatch.setattr(workflow_jobs, "query_job", lambda *a: {"state": "success"})
    record = (
        Path(cfg["local"]["state_dir"])
        / "requests"
        / (workflow_common.digest("cleanup-error") + ".json")
    )

    def fail(path):
        assert workflow_common.read(record)["remote_accepted"]
        raise PermissionError("busy")

    from afxx import bundle
    bundle.prepare(cfg)
    monkeypatch.setattr(shutil, "rmtree", fail)
    result = workflow_jobs.submit(cfg, request("deploy"), "cleanup-error", False)
    assert result["state"] == "success"
    assert result["local_snapshot_cleanup"]["state"] == "failed"
    assert (Path(result["local"]) / "snapshot").exists()


def test_status_exposes_cleanup_without_source_inventory(tmp_path):
    workflow_common.write(
        tmp_path / "status.json", {"state": "success", "job": tmp_path.name}
    )
    cleanup = {"state": "complete", "reason": "source_sync_verified"}
    workflow_common.write(
        tmp_path / "source.json",
        {"files": {"large-inventory": {}}, "snapshot_cleanup": cleanup},
    )
    result = subprocess.run(
        [sys.executable, "-c", workflow_jobs.REMOTE_JOB, str(tmp_path), "status"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(result.stdout)
    assert data["snapshot_cleanup"] == cleanup
    assert "files" not in data and "source.json" not in data


@pytest.mark.parametrize("mode", ["init", "update"])
def test_env_command_transfers_frozen_config_and_runs_installer(cfg, monkeypatch, mode):
    from afxx.environment import bootstrap
    monkeypatch.setattr(bootstrap, "prepare", lambda c, job: "/fixture/python3.11")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    cfg["python_env"] = {"base_python": "/fixture/python3.11"}
    job = Path(workflow_jobs.submit(cfg, request(mode), "env-request", True)["local"])
    runtime_id = workflow_common.read(job / "request.json")["runtime"]["sha256"]
    runtime = Path(cfg["local"]["state_dir"]) / "runtimes" / runtime_id
    assert (runtime / "afxx/environment/python.py").is_file()
    assert (runtime / "afxx/environment/cann.py").is_file()
    assert not (job / "afxx").exists()
    assert not (job / "snapshot").exists()

    def run(argv, **kwargs):
        assert kwargs["cwd"] == job
        assert argv == workflow_common.runtime_command(
            "/fixture/python3.11", "afxx.environment.python", f"_{mode}_job", str(job))
        assert workflow_common.read(job / "config.yaml") == cfg
        workflow_common.write(job / "result.json", {"state": "success"})

    monkeypatch.setattr(workflow_common, "run", run)
    assert workflow_jobs.worker(job) == 0
    assert workflow_common.read(job / "status.json")["artifact"] == str(
        job / "result.json"
    )


def test_init_status_identifies_failed_python_bootstrap(cfg, monkeypatch):
    from afxx.environment import bootstrap
    cfg["python_env"] = {"base_python": "/missing/python"}
    job = Path(workflow_jobs.submit(cfg, request("init"), "missing-tool", True)["local"])
    def fail(*args):
        raise workflow_common.WorkflowError("PYTHON_BOOTSTRAP_FAILED", "sqlite>=3.35: actual 3.31")
    monkeypatch.setattr(bootstrap, "prepare", fail)
    assert workflow_jobs.worker(job) == 1
    status = workflow_common.read(job / "status.json")
    assert status["state"] == "failed" and status["phase"] == "python_bootstrap"
    assert status["error_code"] == "PYTHON_BOOTSTRAP_FAILED"
    assert "sqlite>=3.35" in status["error"]


def test_follow_streams_late_uv_log_and_stops_at_terminal_state(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    # A separate observer runs the same remote payload used by npussh.
    (job / "job.log").write_text("started toolkit\n")
    workflow_common.write(job / "status.json", {"state": "queued"})
    workflow_common.write(job / "launch.json", {"state": "starting"})
    # Keep the worker PID and job directory visible to the Linux /proc check.
    # Use a terminal status for the first synchronous read on non-Linux hosts.
    if not Path("/proc/self/cmdline").exists():
        workflow_common.write(
            job / "status.json", {"state": "failed", "phase": "cann_install"}
        )
        output = subprocess.check_output(
            [sys.executable, "-c", workflow_jobs.REMOTE_JOB, str(job), "follow"],
            text=True,
        )
        assert "failed cann_install" in output and "started toolkit" in output
        return
    with subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(10)", str(job)]
    ) as worker:
        try:
            workflow_common.write(job / "launch.json", {"pid": worker.pid})
            with subprocess.Popen(
                [sys.executable, "-c", workflow_jobs.REMOTE_JOB, str(job), "follow"],
                stdout=subprocess.PIPE,
                text=True,
            ) as observer:
                assert observer.stdout.readline().strip() == "[init] queued"
                (job / "uv.log").write_text("started uv\n")
                workflow_common.write(job / "status.json", {"state": "success"})
                output = observer.communicate(timeout=5)[0]
                assert (
                    output.count("started toolkit") == output.count("started uv") == 1
                )
                assert "[init] success" in output
        finally:
            worker.terminate()


def test_init_response_leaves_detailed_dependency_report_for_status():
    status = {
        "state": "success",
        "artifact": "/job/result.json",
        "log": "/job/job.log",
        "environment.json": {"dependencies": {"checks": [{"stdout": "detailed probe output"}]}},
    }
    data = {"job": "job", "job_id": "job", "state": "success", "status": status}
    assert afxx.cli.response("init", data)["data"] == {
        "job_id": "job",
        "state": "success",
        "artifact": "/job/result.json",
        "log": "/job/job.log",
    }
    assert afxx.cli.response("status", status)["data"] == status


@pytest.mark.parametrize(
    "args",
    [
        ["issue", "claim", "--workflow-id", "claim", "--seed", "123"],
        ["deploy", "--no-upload"],
        [
            "verify", "status",
            "--issue-id",
            "F152",
            "--round-no",
            "1",
            "--timeout",
            "3600",
        ],
        ["replay", "--job-id", "a" * 32, "--deployment", "/elsewhere", "--seed", "123"],
        ["replay", "--job-id", "../unsafe", "--seed", "123"],
        ["check", "--workflow-id", ""],
    ],
)
def test_invalid_arguments_stop_before_config_or_io(args, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["workflow", *args])
    monkeypatch.setattr(
        w.workflow_config, "config", lambda *a: pytest.fail("unexpected config read")
    )
    assert w.cli() == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INVALID_ARGUMENT"


def test_replay_groups_without_deploy(cfg, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["workflow", "replay", "--workflow-id", "repair", "--seed", "123",
                                      "--backend", "af-legacy", "--backend", "cpu"])
    monkeypatch.setattr(w.workflow_config, "config", lambda *args: cfg)
    monkeypatch.setattr(workflow_jobs, "local_preflight", lambda *a: None)
    requests = []
    def submit(c, request, *args):
        requests.append(request)
        return {"state": "queued"}
    monkeypatch.setattr(workflow_jobs, "submit", submit)
    assert w.main()["run"] == 1
    assert w.main()["run"] == 2
    assert all("deployment" not in request for request in requests)
    assert requests[0]["seeds"] == ["123"]
    assert requests[0]["backends"] == ["af-legacy", "cpu"]


def test_replay_cli_requires_backend_before_reading_config(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["afxx", "replay", "--seed", "123", "--dry-run"])
    monkeypatch.setattr(w.workflow_config, "config", lambda *a: pytest.fail("unexpected config read"))
    with pytest.raises(workflow_common.WorkflowError, match="at least one --backend"):
        w.main()


def test_claim_response_preserves_issue_id_and_empty_result():
    data = {"issue_id": "F152", "lease_id": "lease"}
    assert w.response("issue-claim", data)["data"]["issue_id"] == data["issue_id"]
    assert w.response("issue-claim", None)["data"] is None


def test_numbered_claim_displays_summary_and_keeps_full_receipt():
    summary = dict(
        issue_id="F152",
        status="claimed",
        title="compile error",
        backend="af-mlir",
        case_count=21,
        lease_expires_at=1800000000000,
        request_key="claim-F152",
    )
    receipt = dict(
        summary,
        id="F152",
        lease_id="lease",
        events=[{"kind": "claimed"}],
        repro={"cases": [{"case_key": "seed"}]},
        related_knowledge=[],
    )
    assert w.response("issue-claim", receipt)["data"] == summary
    assert receipt["repro"]["cases"] == [{"case_key": "seed"}]


@pytest.mark.parametrize('command', ['deploy','replay','check','init','update'])
def test_submission_returns_job_id(cfg, command):
    identity='F152-'+command+'-001'
    result=workflow_jobs.submit(cfg,request(command),identity,True)
    assert result['job']==result['job_id']==identity
    assert Path(result['local']).name==Path(result['remote']).name==identity
    assert workflow_jobs.submit(cfg,request(command),identity,True)['job']==identity


@pytest.mark.parametrize('identity', ['.', '..', 'requests', '../escape', '/absolute', 'bad name', 'a'*129])
def test_job_id_is_safe_directory_component(cfg, identity):
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.submit(cfg,request(),identity,True)
    assert error.value.code=='INVALID_ARGUMENT'


def test_job_directory_collision_preserves_existing_files(cfg):
    path=Path(cfg['local']['state_dir'])/'existing'
    path.mkdir(parents=True)
    (path/'keep').write_text('untouched')
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.submit(cfg,request(),'existing',True)
    assert error.value.code=='REQUEST_CONFLICT'
    assert (path/'keep').read_text()=='untouched'


def test_old_request_preserves_original_job(cfg):
    result=workflow_jobs.submit(cfg,request(),'old-request',True)
    record=Path(cfg['local']['state_dir'])/'requests'/(workflow_common.digest('old-request')+'.json')
    saved=workflow_common.read(record)
    legacy='a'*32
    Path(result['local']).rename(Path(result['local']).with_name(legacy))
    saved['job']=legacy
    workflow_common.write(record,saved)
    result=workflow_jobs.submit(cfg,request(),'old-request',True)
    assert result['job']==legacy and result['reused']


def test_version_without_configuration():
    import subprocess
    import sys
    from importlib.metadata import version
    result = subprocess.run(
        [sys.executable, '-m', 'afxx.cli', '--version'],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == f"afxx {version('afxx')}"
    assert result.stderr == ''


@pytest.mark.parametrize('message', [
    '错误：CANNLab API 请求失败：HTTP 401',
    '错误：刷新 OAuth token失败：HTTP 400',
])
def test_npussh_oauth_failures_surface_auth_required(monkeypatch, message):
    monkeypatch.setattr(shutil, 'which', lambda name: '/bin/' + name)
    def run(argv, **kw):
        if argv == ['npussh', 'list']:
            return subprocess.CompletedProcess(argv, 1, '', message)
        return subprocess.CompletedProcess(argv, 0, 'v20.1.0', '')
    monkeypatch.setattr(workflow_common, 'run', run)
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.local_preflight('check')
    assert error.value.code == 'AUTH_REQUIRED'


def test_npussh_auth_failure_auto_logs_in_when_interactive(monkeypatch):
    monkeypatch.setattr(shutil, 'which', lambda name: '/bin/' + name)
    monkeypatch.setattr(workflow_jobs, '_interactive', lambda: True)
    calls = []
    def run(argv, **kw):
        calls.append(argv)
        if argv == ['npussh', 'list']:
            if ['npussh', 'login'] not in calls:
                return subprocess.CompletedProcess(argv, 1, '', '错误：CANNLab API 请求失败：HTTP 401')
            return subprocess.CompletedProcess(argv, 0, '', '')
        if argv == ['npussh', 'login']:
            return subprocess.CompletedProcess(argv, 0, '登录成功', '')
        return subprocess.CompletedProcess(argv, 0, 'v20.1.0', '')
    monkeypatch.setattr(workflow_common, 'run', run)
    workflow_jobs.local_preflight('check')
    assert calls.count(['npussh', 'login']) == 1
    assert calls.count(['npussh', 'list']) == 2


def test_remote_auth_failure_is_typed(monkeypatch):
    def run(*args, **kw):
        return subprocess.CompletedProcess(args[0], 1, '', '错误：CANNLab API 请求失败：HTTP 401')
    monkeypatch.setattr(workflow_common, 'run', run)
    with pytest.raises(workflow_common.WorkflowError) as error:
        workflow_jobs.remote({'connection': {'environment': 'test'}}, ['echo', 'x'])
    assert error.value.code == 'AUTH_REQUIRED'
