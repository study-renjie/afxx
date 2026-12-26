#!/usr/bin/env python3
"""Local preflight, remote runtime provisioning and task transport."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from afxx import bundle as workflow_bundle
from afxx import common as workflow_common
from afxx import config as workflow_config
from afxx.worker import worker, phase_error
from afxx.environment import runtime as workflow_runtime
from afxx import source as workflow_source


def confirm_submission(record, saved, local, status):
    if status["state"] not in ("queued", "running", "success", "failed"):
        return None
    # Persist acknowledgement before deleting bytes. A crash/partial cleanup must
    # never allow a missing remote task to be relaunched from an incomplete payload.
    saved["remote_accepted"] = True
    workflow_common.write(record, saved)
    if (local / "source.json").is_file():
        return workflow_source.cleanup_snapshot(local, "remote_launch_confirmed")
    return None


def cleanup_after_status(c, job_id, status):
    local = workflow_common.local_job(c, job_id)
    receipt = local / "request.json"
    if not receipt.is_file():
        return None  # Older tasks are not swept or guessed at.
    submission = workflow_common.read(receipt).get("submission")
    if submission is None:
        return None
    key = submission["request_key"]
    workflow_common.require(
        re.fullmatch(r"[0-9a-f]{64}", key), "invalid local submission receipt"
    )
    record = Path(c["local"]["state_dir"]) / "requests" / (key + ".json")
    with workflow_common.lock(record.with_suffix(".lock")):
        saved = workflow_common.read(record)
        if saved["job"] != job_id or workflow_common.read(local / "config.yaml") != c:
            return None
        return confirm_submission(record, saved, local, status)


def local_preflight(command, dry_run=False, connection=None):
    """Check local executables and authentication before creating a task."""
    workflow_common.require(
        sys.version_info >= (3, 9), "本地需要 Python 3.9+；请使用 python3 启动。"
    )
    workflow_common.require(
        not (command == "status" and dry_run),
        "status 不支持 --dry-run；查询状态需要连接远端。",
    )
    checks = {}
    if command in ("deploy", "test"):
        checks["git"] = (["--version"], "请安装 Git 并加入 PATH。")
    if not dry_run:
        checks.update(
            {
                "node": (["--version"], "请安装 Node.js 20+ 并加入 PATH。"),
                "npussh": (
                    ["--version"],
                    "请执行 npm install -g npussh@0.2.6，并确认 npm 全局 bin 目录在 PATH 中。",
                ),
                "ssh": (["-V"], "请安装 OpenSSH client 并加入 PATH。"),
            }
        )
        if command != "status":
            checks.update(
                {
                    "npursync": (
                        ["--version"],
                        "npursync 由 npussh 包提供；请执行 npm install -g npussh@0.2.6，并检查 PATH。",
                    ),
                    "rsync": (["--version"], "请安装系统 rsync 并加入 PATH。"),
                }
            )
    missing = [
        name + "：" + hint
        for name, (_, hint) in checks.items()
        if not shutil.which(name)
    ]
    workflow_common.require_code(
        not missing, "DEPENDENCY_MISSING", "缺少本地依赖：" + "; ".join(missing)
    )
    for name, (args, hint) in checks.items():
        try:
            result = workflow_common.run(
                [name, *args],
                check=False,
                timeout=10,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise workflow_common.WorkflowError(
                "DEPENDENCY_UNUSABLE",
                "本地依赖无法运行或检查超时：" + name + "。" + hint,
            ) from error
        workflow_common.require_code(
            result.returncode == 0,
            "DEPENDENCY_UNUSABLE",
            "本地依赖无法运行：" + name + "。" + hint,
        )
        if name == "node":
            version = re.fullmatch(r"v(\d+)\.\d+\.\d+\s*", result.stdout)
            workflow_common.require_code(
                version and int(version.group(1)) >= 20,
                "DEPENDENCY_UNUSABLE",
                "npussh 需要 Node.js 20+；请升级 node 并检查 PATH。",
            )
    if dry_run:
        return
    check_login(connection)


AUTH_MARKERS = ("尚未登录", "重新登录", "invalid_grant", "http 401", "http 400",
                "oauth", "unauthorized", "登录已失效", "token失败", "token 失败")


def _auth_failure(text):
    detail = (text or "").lower()
    return any(marker in detail for marker in AUTH_MARKERS)


def _interactive():
    return sys.stdin.isatty() and sys.stderr.isatty()


def _npussh_login():
    print("检测到 npussh 未登录或登录已过期，正在执行 npussh login ...",
          file=sys.stderr, flush=True)
    result = workflow_common.run(["npussh", "login"], check=False)
    workflow_common.require_code(
        result.returncode == 0, "AUTH_REQUIRED",
        "npussh login 失败；请在本地终端手动执行 npussh login 后重试。")


def _npussh_list():
    try:
        result = workflow_common.run(
            ["npussh", "list"],
            check=False,
            timeout=30,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except subprocess.TimeoutExpired as error:
        raise workflow_common.WorkflowError(
            "AUTH_CHECK_TIMEOUT",
            "npussh 登录检查超时（30 秒）；请检查网络并运行 npussh list 排查。",
        ) from error
    except OSError as error:
        raise workflow_common.WorkflowError(
            "DEPENDENCY_UNUSABLE", "无法启动 npussh 登录检查；请检查安装和 PATH。"
        ) from error
    if result.returncode:
        # Never echo account listings, credentials, or service response bodies.
        if _auth_failure(result.stdout + result.stderr):
            raise workflow_common.WorkflowError(
                "AUTH_REQUIRED",
                "npussh 尚未登录或登录已失效；请执行 npussh login 后重试。",
            )
        raise workflow_common.WorkflowError(
            "AUTH_SERVICE_UNAVAILABLE",
            "npussh 登录/服务检查失败；请运行 npussh list 检查网络、服务或账号授权；"
            "若提示登录失效，执行 npussh login。",
        )
    return result


def check_login(connection):
    try:
        result = _npussh_list()
    except workflow_common.WorkflowError as error:
        if error.code != "AUTH_REQUIRED" or not _interactive():
            raise
        _npussh_login()
        result = _npussh_list()
    if connection is not None:
        resolve_environment(connection, result.stdout, result.stderr)


def _environment_rows(listing, errors, *, required):
    lines = listing.splitlines()
    header = "账号\t环境名称\t状态\t环境 ID\tDevStage ID"
    if not lines or lines[0] != header:
        workflow_common.require_code(not required, "NPUSSH_ACCOUNT_UNAVAILABLE",
            "无法读取账号环境，请安装 npussh@0.2.6 并用 npussh list 检查登录和环境。")
        return []
    rows = [line.split("\t") for line in lines[1:] if line.strip()]
    workflow_common.require_code("环境列表读取失败" not in errors and all(len(row) == 5 for row in rows),
        "NPUSSH_LIST_INCOMPLETE", "环境列表不完整，请运行 npussh list 检查各账号。")
    return rows


def list_environments():
    result = _npussh_list()
    return _environment_rows(result.stdout, result.stderr, required=True)


def resolve_environment(connection, listing, errors):
    """Pin the destination before freezing a job or sending anything over SSH."""
    account = connection.get("account")
    rows = _environment_rows(listing, errors, required=bool(account))
    if not account and len({row[0] for row in rows}) <= 1:
        return
    selector = connection["environment"]
    matches = [row for row in rows if (not account or row[0] == account)
               and selector in (row[1], row[3], row[4])]
    workflow_common.require_code(bool(matches), "NPUSSH_ENVIRONMENT_NOT_FOUND",
        "未找到匹配环境，请用 npussh list 核对 connection.account 和 connection.environment。")
    target = matches[0][3]
    workflow_common.require_code(len(matches) == 1 and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", target)
        and sum(target in (row[1], row[3], row[4]) for row in rows) == 1,
        "NPUSSH_ENVIRONMENT_AMBIGUOUS", "无法唯一确定目标，请指定 connection.account 和唯一的环境 ID。")
    # npussh 0.2.6 ignores user@ prefixes. Only the globally unique ID is routable.
    connection["environment"] = target
    connection.pop("account", None)


REMOTE_JOB = r"""import fcntl,json,os,subprocess,sys,uuid
from pathlib import Path
p=Path(sys.argv[1]); action=sys.argv[2]
def identity():
 return json.loads((p/'request.json').read_text()).get('execution_id',p.name) if (p/'request.json').exists() else p.name
def write(path,data):
 tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
 tmp.write_text(json.dumps(data)); tmp.replace(path)
def inspect():
 status=p/'status.json'; intent=p/'launch.json'
 if not status.exists() and not intent.exists():return {'state':'not_found','job':identity()}
 data=json.loads(status.read_text()) if status.exists() else {'state':'unknown','job':identity()}
 launch=json.loads(intent.read_text()) if intent.exists() else {}
 if data['state'] in ('queued','running','unknown'):
  pid=launch.get('pid') or data.get('pid')
  try:
   cmd=Path('/proc',str(pid),'cmdline').read_bytes()
   if not pid or str(p).encode() not in cmd:raise ValueError('worker missing')
  except (OSError,ValueError):
   data.update(state='unknown',error_code='LAUNCH_UNCERTAIN',error='inspect logs; do not resubmit with a new request ID')
 data.update(log=str(p/'job.log'))
 if (p/'request.json').exists():data['task_type']=json.loads((p/'request.json').read_text()).get('command')
 if (p/'source.json').exists():
  cleanup=json.loads((p/'source.json').read_text()).get('snapshot_cleanup')
  if cleanup is not None:data['snapshot_cleanup']=cleanup
 for name in ('result.json','environment.json','platform.json'):
  if (p/name).exists():data[name]=json.loads((p/name).read_text())
 return data
if action=='follow':
 import time
 offsets = {'job.log': 0, 'uv.log': 0}
 previous = None
 while True:
  data = inspect()
  stage = (data['state'], data.get('phase'))
  if stage != previous:
   print('[' + (sys.argv[3] if len(sys.argv)>3 else 'init') + '] ' + ' '.join(filter(None, stage)), flush=True)
   previous = stage
  for name, offset in offsets.items():
   path = p/name
   if path.is_file():
    with path.open('rb') as stream:
     stream.seek(offset)
     while True:
      chunk = stream.read(65536)
      if not chunk:break
      sys.stdout.buffer.write(chunk)
     offsets[name] = stream.tell()
    sys.stdout.buffer.flush()
  if stage[0] not in ('running','queued'):
   break
  time.sleep(1)
 sys.exit(0)
if action in ('status','view'):
 if not p.exists():print(json.dumps({'state':'not_found','job':identity()}));sys.exit(0)
else:p.mkdir(parents=True,exist_ok=True,mode=0o700)
with (p/'.submit.lock').open('a') as guard:
 fcntl.flock(guard,fcntl.LOCK_EX)
 if action in ('prepare','launch') and len(sys.argv)>3 and (p/'request.json').exists() and identity()!=sys.argv[3]:
  print(json.dumps({'state':'failed','error_code':'REMOTE_PATH_CONFLICT','error':'remote run belongs to another execution'}));sys.exit(0)
 data=inspect()
 if action=='launch' and data['state']=='not_found':
  write(p/'launch.json',{'state':'starting','job':identity()})
  write(p/'status.json',{'state':'queued','job':identity()})
  with (p/'job.log').open('ab') as log:
   runtime=json.loads((p/'request.json').read_text())['runtime']
   child=subprocess.Popen([sys.executable,'-I',str(Path(runtime['path'])/'afxx/worker.py'),str(p)],stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True,cwd=p)
  write(p/'launch.json',{'state':'started','pid':child.pid,'job':identity()})
  data=inspect()
 if action=='view':
  try:data=status_view(data,**json.loads(sys.argv[3]))
  except ValueError as error:data={'state':'failed','query_error':str(error)}
 print(json.dumps(data))
"""


def remote(c, argv, *, stdin=None, timeout=60):
    last_error = None
    for attempt in range(3):
        try:
            if hasattr(stdin, "seek"):
                stdin.seek(0)
            result = workflow_common.run(
                [
                    "npussh",
                    c["connection"]["environment"],
                    shlex.join([str(a) for a in argv]),
                ],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                stdin=stdin, timeout=timeout,
            )
            if result.returncode:
                detail = (result.stdout or "") + (result.stderr or "")
                if _auth_failure(detail):
                    if attempt == 0 and _interactive():
                        _npussh_login()
                        continue
                    raise workflow_common.WorkflowError(
                        "AUTH_REQUIRED", "npussh 未登录或登录已过期；请执行 npussh login 后重试。")
                raise subprocess.CalledProcessError(
                    result.returncode, result.args, result.stdout, result.stderr)
            data = json.loads(result.stdout)
            workflow_common.require(
                isinstance(data, dict)
                and data.get("state")
                in {"not_found", "queued", "running", "success", "failed", "unknown"},
                "invalid remote response",
            )
            return data
        except workflow_common.WorkflowError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            last_error = error
            if attempt < 2:
                time.sleep(1)
                continue
    raise workflow_common.WorkflowError(
        "REMOTE_UNAVAILABLE",
        "远端响应无法确认；使用相同 job_id 重试或查询原 job。",
    ) from last_error


def query_job(c, job_id, action="status"):
    if (workflow_common.local_job(c, job_id) / "config.yaml").exists():
        c = workflow_config.frozen_config(c, job_id)
    return remote(
        c,
        [
            "python3",
            "-c",
            REMOTE_JOB,
            str(workflow_common.remote_job(c, job_id)),
            action,
            job_id,
        ],
    )


def ensure_runtime(c, local):
    """Upload immutable execution code once, before publishing a task that references it."""
    from afxx import runtime_store
    runtime = workflow_common.read(local / "request.json")["runtime"]
    identity = runtime["sha256"]
    root = str(workflow_common.remote_workspace(c) / "runtimes")
    workflow_common.require(runtime["path"] == str(Path(root) / identity), "runtime path mismatch")
    script = Path(runtime_store.__file__).read_text() + "\nimport sys\nprint(json.dumps(control(*sys.argv[1:])))\n"
    def control(action, stage=None):
        return remote(c, ["python3", "-c", script, root, action, identity, *([stage] if stage else [])])
    if control("check")["state"] == "success":
        return
    cache = Path(c["local"]["state_dir"]) / "runtimes" / identity
    runtime_store.verify(cache, identity)
    stage = ".upload-" + uuid.uuid4().hex
    control("prepare", stage)
    workflow_common.run(
        ["npursync", "-a", "--checksum", "--exclude=__pycache__/", str(cache) + "/",
         c["connection"]["environment"] + ":" + str(Path(root) / stage) + "/"],
        stdout=sys.stderr, stderr=sys.stderr, timeout=600,
    )
    control("publish", stage)


def upload_task(c, request, local, remote_job):
    """Prepare source reuse and upload task metadata before any source delta."""
    ensure_runtime(c, local)
    has_source = request["command"] in ("deploy", "test") and not request.get("ci_package")
    if has_source:
        workflow_common.require_code(
            (local / "snapshot").is_dir(),
            "SNAPSHOT_UNAVAILABLE",
            "本地冻结快照已不存在；不能使用此 job-id 重新上传。",
        )
        workflow_source.verify(
            local / "snapshot", workflow_common.read(local / "source.json")
        )
    source_reused = (has_source and not request.get("force") and prepare_source_reuse(c, local, Path(remote_job)))
    if has_source:
        workflow_common.update_record(local / "source.json", reuse_workspace=source_reused)
    try:
        workflow_common.run(
            [
                "npursync",
                "-a",
                "--checksum",
                *(["--exclude=/snapshot/"] if has_source else []),
                str(local) + "/",
                c["connection"]["environment"] + ":" + remote_job + "/",
            ],
            stdout=sys.stderr,
            stderr=sys.stderr,
            timeout=600,
        )
        if has_source and not source_reused:
            # Stage the receiver code/config first, then populate this run's
            # isolated snapshot from a locked remote basis plus delta bytes.
            receiver = shlex.join([
                "python3", str(Path(workflow_common.read(local / "request.json")["runtime"]["path"]) / "afxx/source.py"), remote_job,
            ])
            workflow_common.run(
                ["npursync", "-a", "--checksum", "--delete",
                 "--rsync-path=" + receiver,
                 str(local / "snapshot") + "/",
                 c["connection"]["environment"] + ":" + remote_job + "/snapshot/"],
                stdout=sys.stderr, stderr=sys.stderr, timeout=600,
            )
    except (OSError, subprocess.SubprocessError) as error:
        raise workflow_common.WorkflowError(
            "TRANSFER_FAILED", "任务上传失败；使用相同 job-id 重试。"
        ) from error


def submit(c, request, job_id, dry_run):
    workflow_common.validate_job_id(job_id)
    state = Path(c["local"]["state_dir"])
    identity = workflow_common.digest(job_id)
    record = state / "requests" / (identity + ".json")
    fingerprint = workflow_common.digest(
        {"config": c, "request": request, "dry_run": dry_run}
    )
    with workflow_common.lock(record.with_suffix(".lock")):
        reused = record.exists()
        if reused:
            saved = workflow_common.read(record)
            workflow_common.require_code(
                saved["fingerprint"] == fingerprint,
                "REQUEST_CONFLICT",
                "job-id 已绑定其他配置或参数；新任务请使用新的 job-id。",
            )
            workflow_common.require_code(
                saved["prepared"],
                "PREPARATION_INCOMPLETE",
                "首次冻结任务被中断；检查本地目录后使用新的 job-id，不复用不完整快照。",
            )
        else:
            relative = workflow_common.grouped_path(request, job_id)
            target = state / relative
            workflow_common.require_code(not target.exists() and not target.is_symlink(),
                                         "REQUEST_CONFLICT", "job directory already exists without a matching request record")
            saved = {
                "job": job_id,
                "fingerprint": fingerprint,
                "remote_relative": relative,
                "remote_base": "workspace" if relative.startswith("ENV-UPDATE/") else "state_dir",
                "local_relative": relative,
                "prepared": False,
            }
            workflow_common.write(record, saved)
        job_id = saved["job"]
        local = workflow_common.local_job(c, job_id)
        data = {
            "job_id": job_id,
            "job": job_id,
            "local": str(local),
            "remote": str(workflow_common.remote_job(c, job_id)),
            "dry_run": dry_run,
            "reused": reused,
        }
        try:
            if not reused:
                local.mkdir(parents=True, mode=0o700)
                workflow_common.write(local / "config.yaml", c)
                workflow_common.write(
                    local / "request.json",
                    dict(request, execution_id=job_id, submission={"request_key": identity},
                         runtime=workflow_bundle.prepare(c)),
                )
                if request["command"] in ("deploy", "test") and not request.get("ci_package"):
                    workflow_source.freeze(c, local)
                saved["prepared"] = True
                workflow_common.write(record, saved)
            if dry_run:
                return dict(data, state="prepared")
            status = query_job(c, job_id, "prepare")
            workflow_common.require_code(status.get("error_code") != "REMOTE_PATH_CONFLICT",
                                         "REMOTE_PATH_CONFLICT", "远端轮次目录已属于其他执行；请核对本地分组记录。")
            if status["state"] == "not_found":
                workflow_common.require_code(
                    not saved.get("remote_accepted"),
                    "REMOTE_TASK_LOST",
                    "已确认启动的远端任务记录丢失；禁止重新启动，请检查远端目录。",
                )
                upload_task(c, request, local, data["remote"])
                status = query_job(c, job_id, "launch")
                workflow_common.require_code(status.get("error_code") != "REMOTE_PATH_CONFLICT",
                                             "REMOTE_PATH_CONFLICT", "远端轮次目录已属于其他执行。")
            cleanup = confirm_submission(record, saved, local, status)
            return dict(
                data,
                state=status["state"],
                status=status,
                local_snapshot_cleanup=cleanup,
            )
        except workflow_common.WorkflowError as error:
            error.data = data
            raise
        except Exception as error:
            raise workflow_common.WorkflowError(
                "PREPARATION_FAILED", str(error), data
            ) from error


def query_evidence(c, job_id, action, *, path=None, offset=0, full=False, max_bytes=536870912, max_files=10000):
    if (workflow_common.local_job(c, job_id) / "config.yaml").exists():
        c = workflow_config.frozen_config(c, job_id)
    import inspect
    from afxx.afx import replay
    workflow_common.require_code(action in ("list", "fetch"), "INVALID_ARGUMENT", "unsupported evidence action")
    workflow_common.require_code(offset >= 0 and max_bytes > 0 and max_files > 0,
                                 "INVALID_ARGUMENT", "offset >= 0; limits must be positive")
    workflow_common.require_code(action != "list" or full or offset == 0,
                                 "INVALID_ARGUMENT", "offset requires --full; directory browsing is not paginated")
    workflow_common.require_code(path is None or (Path(path).is_absolute() and '..' not in Path(path).parts),
                                 "INVALID_ARGUMENT", "path must be absolute without parent traversal")
    code = "import json,os,re,sys\nfrom pathlib import Path\n"
    for function in (replay.diagnostic_manifests, replay.shared_dump_roots, replay.collect_evidence, replay.directory_evidence, replay.failure_index, replay.associate_evidence, replay.fetch_manifest):
        code += inspect.getsource(function) + "\n"
    from afxx import evidence_files
    code += inspect.getsource(evidence_files) + "\n"
    code += """
job = Path(sys.argv[1])
options = json.loads(sys.argv[2])
try:
 if options['action'] == 'fetch':
  value = fetch_manifest(job, options['path'], options['max_bytes'], options['max_files'])
 else:
  report = json.loads((job/'result.json').read_text())
  if not options['full']:
   value = directory_evidence(job, Path(report['results_dir']), report.get('dump_enabled', report.get('resources',{}).get('dump', False)), options['path'])
  else:
   value = collect_evidence(job, Path(report['results_dir']), report.get('dump_enabled', report.get('resources',{}).get('dump', False)), options['offset'], excerpts=False, page_size=32, selected_path=options['path'])
   associate_evidence(value, report.get('attempts', []))
 print(json.dumps({'state':'success','evidence':value}))
except (OSError, ValueError, KeyError) as error:
 print(json.dumps({'state':'failed','error_code':'EVIDENCE_UNAVAILABLE','error':str(error)}))
"""
    value = remote(c, ["python3", "-c", code, str(workflow_common.remote_job(c, job_id)),
                       json.dumps(dict(action=action, path=path, offset=offset, full=full, max_bytes=max_bytes, max_files=max_files))])
    workflow_common.require_code(value['state'] == 'success', value.get('error_code', 'EVIDENCE_UNAVAILABLE'), value.get('error', 'evidence unavailable'))
    return value['evidence']


def query_status(c, job_id, *, full=False, attempt_id=None, fields=None):
    if (workflow_common.local_job(c, job_id) / "config.yaml").exists():
        c = workflow_config.frozen_config(c, job_id)
    import inspect
    from afxx.job_view import status_view
    from afxx.afx.replay import failure_index
    code = inspect.getsource(failure_index) + "\n" + inspect.getsource(status_view) + "\n" + REMOTE_JOB
    data = remote(c, ["python3", "-c", code, str(workflow_common.remote_job(c, job_id)),
                      "view", json.dumps(dict(full=full, attempt_id=attempt_id, fields=fields))])
    workflow_common.require_code("query_error" not in data, "ATTEMPT_FIELD_NOT_FOUND" if data.get("query_error", "").startswith("attempt field") else "ATTEMPT_NOT_FOUND",
                                 data.get("query_error", "attempt not found"))
    return data


def status_cursor(data):
    return workflow_common.digest({key: value for key, value in data.items()
                                   if key not in {"cursor", "snapshot_cleanup", "local_snapshot_cleanup"}})


def wait_status(c, job_id, *, since=None, timeout=30, download=True):
    """Bounded long poll: one changed/terminal result, or a tiny timeout receipt."""
    import time
    workflow_common.require_code(0 < timeout <= 50, "INVALID_ARGUMENT", "wait timeout must be in (0, 50] seconds")
    workflow_common.require_code(since is None or re.fullmatch(r"[0-9a-f]{64}", since),
                                 "INVALID_ARGUMENT", "invalid status cursor")
    deadline = time.monotonic() + timeout
    baseline = since
    while True:
        data = query_status(c, job_id)
        workflow_common.require_code(data["state"] != "not_found", "JOB_NOT_FOUND", "未找到任务：" + job_id)
        cursor = status_cursor(data)
        if data["state"] in {"success", "failed", "unknown"}:
            from afxx import credentials
            data = credentials.complete_init(c, job_id, data)
            data = complete_config_save(c, job_id, data)
            result = localize_replay(c, job_id, data) if download else data
            if "evidence_path" in result:
                return result
            return dict(result, cursor=cursor, event="terminal" if data["state"] != "unknown" else "attention")
        if baseline is not None and cursor != baseline:
            return dict(data, cursor=cursor, event="changed")
        baseline = cursor
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"job_id": job_id, "event": "timeout", "cursor": cursor}
        time.sleep(min(2, remaining))


def localize_replay(c, job_id, data):
    if data.get("state") not in {"success", "failed"} or not ("replay" in data or data.get("task_type") == "replay"):
        return data
    if (workflow_common.local_job(c, job_id) / "config.yaml").exists():
        c = workflow_config.frozen_config(c, job_id)
    from afxx import evidence_bundle
    directory = evidence_bundle.download(c, job_id, remote)
    return evidence_bundle.terminal_result(directory, dict(data, job_id=job_id))

def client_control(c, action, timeout=300):
    """Ship the adapter only; no remote AFXX installation or workflow job required."""
    local_preflight("status", False, c["connection"])
    modules = ("__init__.py", "common.py", "config.py", "environment/__init__.py",
               "environment/runtime.py", "environment/cann.py", "afx/__init__.py", "afx/replay.py", "afx/launcher.py",
               "afx/managed_client.py")
    bootstrap = """import base64,json,sys,tempfile,zipfile,io,contextlib
with tempfile.TemporaryDirectory(prefix='afxx-client-control-') as directory:
    zipfile.ZipFile(io.BytesIO(base64.b64decode(sys.argv[1]))).extractall(directory)
    sys.path.insert(0,directory)
    from afxx.afx.launcher import control
    from afxx.common import WorkflowError
    try:
        with contextlib.redirect_stdout(sys.stderr):
            data=control(json.loads(sys.argv[2]),sys.argv[3],float(sys.argv[4]))
        result={'data':data}
    except WorkflowError as error:
        result={'error':{'code':error.code,'message':str(error)}}
    print(json.dumps(result))
"""
    return adapter_call(c, modules, bootstrap, [json.dumps(c), action, str(timeout)], timeout + 120,
                        "client response unavailable; query client status before retrying")


def adapter_call(c, modules, bootstrap, arguments, timeout, unavailable):
    """Run a temporary remote adapter and return its structured result."""
    import base64
    import io
    import zipfile
    import tempfile
    root = Path(__file__).resolve().parent
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in modules:
            archive.writestr("afxx/" + name, (root / name).read_bytes())
    # Code and request data can exceed exec/SSH argument limits. Stream them
    # over stdin; reconstruct adapter argv inside Python, never in a shell.
    loader = "import json,sys; p=json.load(sys.stdin); sys.argv=['-c',*p['arguments']]; exec(p['code'])"
    argv = [workflow_runtime.python(c), "-c", loader]
    last_error = None
    for attempt in range(3):
        try:
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as payload:
                json.dump({"code": bootstrap, "arguments": [base64.b64encode(buffer.getvalue()).decode(), *arguments]}, payload)
                payload.seek(0)
                result = json.loads(workflow_common.capture(
                    ["npussh", c["connection"]["environment"], shlex.join(argv)],
                    stdin=payload, timeout=timeout, stderr=subprocess.PIPE))
            break
        except subprocess.CalledProcessError as error:
            detail = (error.stdout or "") + (error.stderr or "")
            if _auth_failure(detail):
                if attempt == 0 and _interactive():
                    _npussh_login()
                    continue
                raise workflow_common.WorkflowError(
                    "AUTH_REQUIRED", "npussh 未登录或登录已过期；请执行 npussh login 后重试。") from error
            last_error = error
            if attempt < 2:
                time.sleep(1)
                continue
            raise workflow_common.WorkflowError("REMOTE_UNAVAILABLE", unavailable) from error
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            last_error = error
            if attempt < 2:
                time.sleep(1)
                continue
            raise workflow_common.WorkflowError("REMOTE_UNAVAILABLE", unavailable) from error
    if result.get("error"):
        raise workflow_common.WorkflowError(result["error"]["code"], result["error"]["message"], result.get("data"))
    return result["data"]



def prepare_source_reuse(c, local, remote_job):
    request = workflow_common.read(local / "request.json")
    script = """import json,sys,contextlib
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from afxx.source import prepare_reuse
from afxx.common import WorkflowError
payload=json.load(sys.stdin)
try:
    with contextlib.redirect_stdout(sys.stderr):
        reused=prepare_reuse(payload['config'],Path(payload['job']),payload['source'],payload['request'])
    result={'state':'success','reused':reused}
except WorkflowError as error:
    result={'state':'failed','error_code':error.code,'error':str(error),'error_details':error.data}
print(json.dumps(result))
"""
    # Large source inventories must not travel in SSH/exec arguments.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as payload:
        json.dump({"config": c, "job": str(remote_job),
                   "source": workflow_common.read(local / "source.json"), "request": request}, payload)
        payload.seek(0)
        result = remote(c, ["python3", "-I", "-c", script, request["runtime"]["path"]],
                        stdin=payload, timeout=600)
    if result["state"] == "failed":
        raise workflow_common.WorkflowError(result["error_code"], result["error"], result.get("error_details"))
    return result["reused"]


def environment_check(c):
    local_preflight("status", False, c["connection"])
    modules = ("__init__.py", "common.py", "environment/__init__.py",
               "environment/runtime.py", "environment/snapshot.py", "environment/agent_cli.py")
    bootstrap = """import base64,json,sys,tempfile,zipfile,io,contextlib
with tempfile.TemporaryDirectory(prefix='afxx-env-check-') as directory:
    zipfile.ZipFile(io.BytesIO(base64.b64decode(sys.argv[1]))).extractall(directory)
    sys.path.insert(0,directory)
    from afxx.environment.snapshot import inspect_environment
    from afxx.common import WorkflowError
    try:
        with contextlib.redirect_stdout(sys.stderr):
            data=inspect_environment(json.loads(sys.argv[2]))
        result={'data':data}
    except WorkflowError as error:
        result={'error':{'code':error.code,'message':str(error)},'data':error.data}
    print(json.dumps(result))
"""
    return adapter_call(c, modules, bootstrap, [json.dumps(c)], 2100,
                        "environment check connection interrupted; run env check again")


def environment_update_check(c, selection):
    """Read-only occupancy check before asking permission to stop a client."""
    from afxx.bundle import FILES
    modules = tuple(name.removeprefix('afxx/') for name in FILES)
    bootstrap = """import base64,json,sys,tempfile,zipfile,io,contextlib
with tempfile.TemporaryDirectory(prefix='afxx-update-check-') as directory:
    zipfile.ZipFile(io.BytesIO(base64.b64decode(sys.argv[1]))).extractall(directory)
    sys.path.insert(0,directory)
    from afxx.environment.update_client import inspect
    from afxx.common import WorkflowError
    try:
        with contextlib.redirect_stdout(sys.stderr):
            data=inspect(json.loads(sys.argv[2]),json.loads(sys.argv[3]))
        result={'data':data}
    except WorkflowError as error:
        result={'error':{'code':error.code,'message':str(error)},'data':error.data}
    print(json.dumps(result))
"""
    return adapter_call(c, modules, bootstrap, [json.dumps(c), json.dumps(selection)], 60,
                        "环境占用检查连接中断；尚未关闭客户端或提交更新")


def submit_environment(c, request, dry_run):
    """Allocate short IDs under a local lock; never reuse existing task records."""
    prefix = 'ENV-' + request['command'].upper() + '-'
    if request['command'] == 'update':
        from afxx.environment.python import validate_selection
        updates = validate_selection(request.get('updates', {}))
        components = [name.replace('_', '-').upper() for name in
                      ('torch', 'torch_npu', 'afx', 'triton_ascend', 'cann', 'ops', 'tf', 'agent_cli') if name in updates]
        prefix += '-'.join(components) + '-'
    state = Path(c['local']['state_dir'])
    with workflow_common.lock(state / 'environment-id.lock'):
        while True:
            key = prefix + workflow_common.timestamp_id()
            relative = workflow_common.grouped_path(request, key)
            if (state / 'requests' / (workflow_common.digest(key) + '.json')).exists() or (state / relative).exists() or (state / key).exists():
                continue
            if not dry_run:
                code = "import json,sys; from pathlib import Path; print(json.dumps({'state':'success' if Path(sys.argv[1]).exists() else 'not_found'}))"
                base = workflow_common.remote_workspace(c) if request['command'] == 'update' else c['remote']['state_dir']
                existing = remote(c, ['python3', '-c', code, str(Path(base) / relative)])
                if existing['state'] != 'not_found':
                    continue
            return submit(c, request, key, dry_run)


def complete_config_save(c, job_id, data):
    if data.get("state") != "success" or "local" not in c:
        return data
    request_path = workflow_common.local_job(c, job_id) / "request.json"
    if not request_path.is_file():
        return data
    request = workflow_common.read(request_path)
    if request.get("command") != "update" or not request.get("save_config"):
        return data
    from afxx.config_save import complete
    report = (data.get("status") or data).get("result.json")
    if report is None and not request.get("config_save_result"):
        report = query_job(c, job_id).get("result.json", {})
    return complete(c, job_id, data, report or {})


def verify_current(c, lease):
    from afxx.afx import platform
    from afxx.verify_transport import installed_package
    client_control(c, "start")
    with installed_package(c) as package:
        return platform.submit_current_local(c, lease, package)
