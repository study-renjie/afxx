#!/usr/bin/env python3
"""CLI entry point for AF development workflows."""

import argparse
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import uuid
from afxx.business_status import split_target
from afxx.afx import platform
from afxx.afx import replay as replay_adapter
from afxx import common as workflow_common
from afxx import config as workflow_config
from afxx import jobs as workflow_jobs
from afxx import credentials
from afxx import replay_runs, deploy_runs, run_groups, query_views, test_runs, testing
from afxx.job_view import status_view
from afxx.environment import runtime as workflow_runtime


class AgentParser(argparse.ArgumentParser):
    def error(self, message):
        if message == "argument --torch: expected one argument":
            message = "--torch 必须带版本号，例如 --torch 2.10.0+cpu；变更 torch 版本时还需同时指定 --torch-npu"
        raise workflow_common.WorkflowError("INVALID_ARGUMENT", message)


def response(command, data=None, error=None, *, context=None):
    from afxx.business_status import enrich
    if command and command.startswith(("client-fuzz-", "client-retest-")):
        command = command.replace("-", " ")
    if command in ("init", "update") and data and "job" in data:
        status = data.get("status") or {}
        summary = {
            key: data[key] for key in ("job", "job_id", "state", "auth", "config_save") if key in data
        }
        if data.get("dry_run"):
            summary.update(dry_run=True, local=data["local"])
        if data.get("reused"):
            summary["reused"] = True
        for key in ("phase", "artifact", "log", "error_code", "error"):
            if key in status:
                summary[key] = status[key]
        if command == "update":
            report = status.get("result.json", {})
            for key in ("installed", "components", "rollback"):
                if key in report:
                    summary[key] = report[key]
        data = summary
    if (
        command == "issue-claim"
        and error is None
        and isinstance(data, dict)
        and "issue_id" in data
    ):
        fields = (
            "issue_id",
            "status",
            "title",
            "backend",
            "case_count",
            "lease_expires_at",
            "request_key",
        )
        data = {key: data[key] for key in fields if key in data}
    if isinstance(data, dict):
        data = dict(data)
        if "job" in data:
            data["job_id"] = data.pop("job")
        if isinstance(data.get("status"), dict):
            status = status_view(data.pop("status"))
            data.update({key: value for key, value in status.items() if key not in data})
    if command in ("deploy", "test") and isinstance(data, dict):
        data.pop("job_id", None)
    if command in ("evidence-list", "evidence-fetch"):
        command = "replay evidence " + command.split("-", 1)[1]
    return enrich({
        "schema_version": 1,
        "ok": error is None,
        "command": command.replace("-", " ", 1) if command and command.startswith(("issue-", "verify-", "config-", "evidence-", "skills-", "mcp-", "client-", "case-", "platform-", "retest-", "replay-", "deploy-", "test-", "env-")) else command,
        "data": data,
        "error": None if error is None else {"code": error.code, "message": str(error)},
    }, context)


def parse_arguments():
    parser = AgentParser(
        prog="afxx", usage="%(prog)s [env_name] <命令> [参数]",
        description="AFXX · 环境管理、源码部署与 AFX 验证", allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('afxx')}", help="显示安装版本并退出")
    commands = parser.add_subparsers(dest="command", required=True, title="命令", metavar="", prog="afxx")
    groups = {}
    env_jobs = (
        "init",
        "update",
        "sync",
        "check",
    )
    jobs = (
        "deploy",
        "test",
        "replay",
    )
    issues = (
        "issue-list",
        "issue-cases",
        "issue-claim",
        "issue-preview",
        "verify-status",
        "verify-submit",
        "verify-wait",
        "issue-renew",
        "issue-release",
        "issue-detail",
        "issue-submit-summary",
    )
    clients = tuple("client-" + action for action in ("status", "start", "stop", "shutdown", "restart", "fuzz-start", "fuzz-stop", "fuzz-status", "retest-start", "retest-stop", "retest-status"))
    queries = ("platform-login", "platform-me", "platform-summary", "case-list", "case-spec", "case-history", "case-execution", "case-compare", "retest-list")
    descriptions = {
        "issue-list": "分页查询平台问题",
        "issue-cases": "分页查询问题关联用例",
        "platform-login": "隐藏输入或复用本地 token，校验并保存；可同步到 NPU",
        "platform-me": "查询当前 token 的用户身份",
        "platform-summary": "查询平台运行概况摘要，--full 展开完整响应",
        "issue-release": "释放已领取问题的租约",
        "case-list": "筛选并分页查询用例及最近执行",
        "case-spec": "查看用例保存的图元数据",
        "case-history": "分页查询执行历史及每条记录对应的环境摘要",
        "case-compare": "比较两次执行的环境、覆盖、ASCIR 构图及结果",
        "retest-list": "查询平台复测批次摘要，--full 展开完整响应",
        **{name: "管理远端唯一 AFX client：" + name.split("-", 1)[1] for name in clients},
        "init": "远端环境：初始化 Python 和 CANN 环境",
        "sync": "读取平台环境配置，更新当前环境并安装指定流水线包；--dry-run 预览版本和包身份",
        "update": "远端环境：更新指定组件；必须指定至少一个组件",
        "check": "远端环境：检查运行环境及 Python 依赖",
        "deploy": "远端工作流：同步本地源码，编包并安装 AF",
        "test": "同步源码并运行 Autofuse 仓库测试；不安装、不上传测试结果",
        "replay": "远端工作流：通过 afx replay 批量复跑 seed，按 workflow_id 归组",
        "env-status": "查询环境初始化或更新任务状态",
        "issue-claim": "问题验证：从 AFX 平台领取待修复问题",
        "issue-preview": "问题验证：查看复现用例和失败摘要",
        "verify-status": "问题验证：查询平台验证和回归结果",
        "verify-wait": "每 120 秒检查验证和回归，出现失败或结束后返回",
        "verify-submit": "问题验证：针对已部署的 AF 提交验证",
        "issue-renew": "问题验证：续期已领取问题的租约",
        "issue-detail": "问题查询：查看生命周期、租约和历史轮次",
        "issue-submit-summary": "问题归档：提交已检视的本地修复总结",
        "case-execution": "执行查询：查看执行详情、Shape 和日志",
        "evidence-list": "定位证据：分页列出远端复测产物与失败关联",
        "evidence-fetch": "定位证据：下载文件或目录到 /tmp 后本地分析",
        "doctor": "本地检查：检查配置、连接工具及登录状态",
    }
    for name in (*env_jobs, *jobs, *issues, *clients, *queries, "evidence-list", "evidence-fetch", "env-status", "doctor"):
        parent = commands
        leaf = name
        if name in env_jobs or name.startswith(("issue-", "verify-", "config-", "evidence-", "skills-", "mcp-", "client-", "case-", "platform-", "retest-", "env-")):
            if name.startswith("evidence-"):
                group = "replay-evidence"
            else:
                group = "env" if name in env_jobs else name.split("-", 1)[0]
            leaf = name if name in env_jobs else name.split("-", 1)[1]
            if group not in groups:
                summary = {
                    "platform": "查询平台身份与运行概况",
                    "case": "查询用例图、执行历史和执行详情",
                    "retest": "查询平台复测批次",
                    "client": "查询、启动、停止和重启远端 AFX client",
                    "env": "管理远端 Python、CANN 和依赖环境",
                    "issue": "领取、查看、释放问题及提交总结",
                    "verify": "提交、查询和等待平台验证及回归",
                    "replay-evidence": "读取远端 replay 定位证据",
                }[group]
                group_parent = groups["replay"] if group == "replay-evidence" else commands
                group_name = "evidence" if group == "replay-evidence" else group
                group_parser = group_parent.add_parser(
                    group_name, help=summary, description=summary,
                    usage=f"%(prog)s <操作> [参数]", allow_abbrev=False,
                )
                groups[group] = group_parser.add_subparsers(
                    dest="action", required=True, title="操作", metavar="", prog="afxx " + group.replace("-", " "),
                )
            parent = groups[group]
            if name.startswith(("client-fuzz-", "client-retest-")):
                workload, leaf = leaf.split("-", 1)
                subgroup = "client-" + workload
                if subgroup not in groups:
                    workload_parser = parent.add_parser(workload, help="独立控制 " + workload, allow_abbrev=False)
                    groups[subgroup] = workload_parser.add_subparsers(dest="workload_action", required=True)
                parent = groups[subgroup]
        cmd = parent.add_parser(leaf, help=descriptions[name], description=descriptions[name], allow_abbrev=False)
        cmd.set_defaults(command=name)
        if name == "deploy":
            cmd.add_argument("--ci-package", action="store_true", help="安装固定 PR 3175 的流水线包；下载前确认包更新时间")
            cmd.add_argument("--confirm-package", help="确认已展示的包身份；包变化时必须重新确认")
            cmd.add_argument("--force", action="store_true", help="强制同步源码并重新构建安装")
            cmd.add_argument("--clean", action="store_true", help="删除远端源码 build 目录并重新构建安装")
            cmd.add_argument("--source", help="本次部署的源码目录，默认 local.source_dir；不回写配置")
        cmd.add_argument(
            "--config",
            default=workflow_config.default_config_path(),
            help="配置文件（默认 ~/.config/afxx/config.yaml）",
        )
        if name in ("init", "update", "sync", *jobs) or name == "doctor":
            cmd.add_argument("--dry-run", action="store_true")
        if name in jobs:
            cmd.add_argument("--workflow-id")
        if name in ("issue-claim", "issue-submit-summary", "issue-release"):
            cmd.add_argument("--request-key", help="平台去重键；claim 默认随机生成，其他操作按上下文生成")
        if name in clients:
            cmd.add_argument("--full", action="store_true", help="包含历史会话和清理记录")
            cmd.add_argument("--timeout", type=float, default=300, help="等待生命周期完成的秒数，默认 300；超时不强杀")
        if name in ("init", "update", "deploy", "test"):
            cmd.add_argument("--detach", action="store_true", help="提交后立即返回，不跟随远端日志")
        if name == "deploy":
            cmd.add_argument("--ignore-client", action="store_true", help="跳过默认的 AFX client 停止和恢复；安装前仍检查库占用")
            history = cmd.add_subparsers(dest="deploy_action")
            for action in ("list", "status", "wait"):
                query = history.add_parser(action, allow_abbrev=False)
                query.set_defaults(command="deploy-" + action)
                query.add_argument("--config", default=argparse.SUPPRESS)
                query.add_argument("--workflow-id", required=True)
                if action in ("status", "wait"):
                    query.add_argument("--run", type=int)
                if action == "wait":
                    query.add_argument("--timeout", type=float, help="total wait seconds; default waits until completion")
                if action == "status":
                    query.add_argument("--full", action="store_true", help="包含完整部署报告和环境快照")
        if name == "test":
            cmd.add_argument("--source", help="本次测试源码目录，默认 local.source_dir")
            cmd.add_argument("--module", choices=testing.TEST_MODULES,
                             help="提交时必填；all 运行仓库的非 MLIR 全量测试")
            cmd.add_argument("--suite", choices=testing.TEST_SUITES, help="默认运行所选模块的全部套件")
            history = cmd.add_subparsers(dest="test_action")
            for action in ("list", "status", "wait"):
                query = history.add_parser(action, allow_abbrev=False)
                query.set_defaults(command="test-" + action)
                query.add_argument("--config", default=argparse.SUPPRESS)
                query.add_argument("--workflow-id", required=True)
                if action in ("status", "wait"):
                    query.add_argument("--run", type=int)
                if action == "status":
                    query.add_argument("--full", action="store_true")
                if action == "wait":
                    query.add_argument("--timeout", type=float, help="等待总秒数；省略则持续等待，超时不取消测试")
        if name == "check":
            cmd.add_argument("--full", action="store_true", help="展开环境与全部包版本；公共安装路径合并，来源用 --package 查询")
            cmd.add_argument("--package", help="查询单个 Python 包的安装位置、来源和归档哈希；支持名称大小写及 -/_ 别名")
        if name == "sync":
            cmd.add_argument("--confirm-package", help="确认预览过的平台配置和流水线包身份")
        if name in ("update", "sync"):
            cmd.add_argument("--stop-client", action="store_true", help="允许关闭占用环境的 AFX 客户端；更新后恢复 daemon")
        if name == "update":
            cmd.add_argument("--save-config", action="store_true", help="成功后将实际版本回写本次配置，保留其他字段及注释")
            cmd.add_argument("--torch", help="目标 torch 版本；变更版本时必须同时指定 --torch-npu")
            cmd.add_argument("--torch-npu", nargs="?", const="latest", help="Daily 日期 YYYYMMDD 或 latest；省略值默认 latest，匹配当前/目标 torch")
            cmd.add_argument("--triton-ascend", nargs="?", const="latest", help="Triton Ascend 版本或 latest；省略值默认 latest，使用 nightly 索引")
            cmd.add_argument("--afx", nargs="?", const="latest", help="AFX 版本或 latest；省略值默认 latest")
            cmd.add_argument("--cann", nargs="?", const="latest", help="Toolkit 发布日期 YYYYMMDD 或 latest；省略值默认 latest")
            cmd.add_argument("--ops", action="store_true", help="同时更新同批次 OPS，必须与 --cann 一起使用")
            cmd.add_argument("--tf", action="store_true", help="使用 tf_env 配置刷新独立 TensorFlow 1.15 环境")
            cmd.add_argument("--agent-cli", action="store_true", help="仅安装/更新 agent_cli 配置的 CANNBot 和 Codex，不更新框架")
        if name == "issue-preview":
            cmd.add_argument(
                "--full", action="store_true", help="show full preview details"
            )
        if name in issues and name != "issue-list":
            cmd.add_argument("--issue-id", required=name != "verify-submit",
                             help="AFX platform issue, e.g. F152")
        if name in ("verify-status", "verify-wait"):
            cmd.add_argument("--round-no", type=int, required=True, help="verification round returned by verify submit")
        if name == "verify-wait":
            cmd.add_argument("--timeout", type=float, help="总等待秒数，默认持续等待")
        if name in ("verify-status", "case-execution", "case-history", "issue-detail", "retest-list"):
            cmd.add_argument("--full", action="store_true", help="返回完整平台响应；可能包含大量任务、IR 和日志")
        if name == "verify-status":
            cmd.add_argument("--non-pass", action="store_true", help="仅返回验证及关联回归的非 pass 结果（含 skip/invalid）；不包含尚无结果的排队或运行任务，保留整轮统计")
            cmd.add_argument("--include-tasks", action="store_true", help="汇总验证及关联回归的全部任务；默认返回精简任务，追加 --full 展开完整字段")
        if name == "issue-submit-summary":
            cmd.add_argument("--summary-file", required=True, help="reviewed local YAML knowledge fields")
        if name in ("case-spec", "case-history"):
            cmd.add_argument("--case-key", required=True)
        if name == "case-list":
            for option in ("backend", "arch", "q"):
                cmd.add_argument("--" + option)
            cmd.add_argument("--status", choices=("pass", "fail", "function_fail", "accuracy_fail"))
            selector = cmd.add_mutually_exclusive_group()
            selector.add_argument("--case-key")
            selector.add_argument("--case-id", type=int)
        if name in ("case-history", "case-list"):
            cmd.add_argument("--after", type=int)
            cmd.add_argument("--limit", type=int, default=10 if name == "case-history" else 50)
        if name == "issue-list":
            for option in ("dimension", "backend", "status", "q", "after"):
                cmd.add_argument("--" + option)
            cmd.add_argument("--limit", type=int, default=50)
        if name == "issue-cases":
            cmd.add_argument("--role", choices=("affected", "regression"), default="affected")
            cmd.add_argument("--scope", choices=("all", "current", "history"), default="all",
                             help="用例范围：all 包含历史（默认），current 当前关联，history 历史关联；regression 仅支持 all")
            cmd.add_argument("--after", type=int)
        if name == "platform-login":
            cmd.add_argument("--sync", action="store_true", help="将已验证的 token 同步到配置的 NPU")
        if name == "platform-summary":
            cmd.add_argument("--full", action="store_true", help="包含运行快照、详细身份、历史升级和小时趋势")
            cmd.add_argument("--scope", choices=("mine", "all"), default="mine")
        if name == "case-compare":
            cmd.add_argument("--exec-uuids", nargs=2, required=True, metavar=("A", "B"))
            cmd.add_argument("--section", choices=("environment", "coverage", "fusion_graphs", "results"), help="展开指定类别的全部规范化差异；与 --full 互斥")
            cmd.add_argument("--full", action="store_true", help="展开规范化对比数据，不包含完整日志或源码")
        if name == "case-execution":
            cmd.add_argument("--section", choices=("logs", "ascir", "diagnostics"))
            cmd.add_argument("--offset", type=int, help="section character offset")
            cmd.add_argument("--limit", type=int, help="section characters per page, default 8192, max 65536")
            selector = cmd.add_mutually_exclusive_group(required=True)
            selector.add_argument("--exec-uuid", help="AFX execution UUID, not numeric exec_id")
            selector.add_argument("--exec-uuids", nargs="+", help="批量查询 1..20 个执行 UUID，最多 4 个并发")
        if name == "verify-submit":
            cmd.add_argument("--job-id", "--job", dest="job", help="旧执行记录入口；默认按 issue 验证当前安装包")
        if name in ("evidence-list", "evidence-fetch"):
            cmd.add_argument("--workflow-id", required=True)
            cmd.add_argument("--run", type=int, help="replay run; defaults to latest")
        if name == "evidence-list":
            cmd.add_argument("--path", help="展开指定远端证据目录的一层；默认列出证据根目录")
            cmd.add_argument("--offset", type=int, default=0, help="仅 --full 使用的文件分页游标")
            cmd.add_argument("--full", action="store_true", help="返回详细文件清单，包括排除原因和去重后的关联信息")
        if name == "evidence-fetch":
            cmd.add_argument("--path", required=True, help="absolute remote artifact file or directory")
            cmd.add_argument("--max-bytes", type=int, default=536870912, help="maximum selected bytes (default 512 MiB)")
            cmd.add_argument("--max-files", type=int, default=10000, help="maximum selected files")
        if name == "env-status":
            cmd.add_argument("--job-id", dest="job", required=True, help="已有远端任务 ID")
            cmd.add_argument("--wait", action="store_true", help="等待状态变化或终态")
            cmd.add_argument("--since", help="上次状态游标；需要 --wait")
            cmd.add_argument("--timeout", type=float, help="等待秒数，默认 30，最大 50")
        if name == "replay":
            cmd.add_argument("--backend", dest="backends", action="append", choices=replay_adapter.BACKENDS,
                             help="提交时至少指定一个复跑后端，可重复传不同后端")
            cmd.add_argument("--dump", action="store_true", help="本次复跑开启 AFX 逐任务 dump（默认关闭），产物通过 replay evidence list/fetch 读取")
            cmd.add_argument("--no-upload", action="store_true", help="仅在远端本地复跑，使用独立数据库且不上传结果")
            seeds = cmd.add_mutually_exclusive_group()
            seeds.add_argument("--seed")
            seeds.add_argument("--seeds-file")
            history = cmd.add_subparsers(dest="replay_action")
            groups["replay"] = history
            for action in ("list", "status"):
                query = history.add_parser(action, allow_abbrev=False)
                query.set_defaults(command="replay-" + action)
                query.add_argument("--config", default=argparse.SUPPRESS)
                query.add_argument("--workflow-id", required=True)
                if action == "status":
                    query.add_argument("--run", type=int)
                    query.add_argument("--full", action="store_true")
                    query.add_argument("--attempt", help="本轮 AFX attempt ID")
                    query.add_argument("--fields", help="逗号分隔的 attempt 字段，支持点路径")
    config_parser = commands.add_parser(
        "config", help="本地配置：生成和管理配置", description="本地配置：生成和管理配置",
        usage="%(prog)s <操作> [参数]", allow_abbrev=False,
    )
    config_commands = config_parser.add_subparsers(
        dest="action", required=True, title="操作", metavar="", prog="afxx config",
    )
    template = config_commands.add_parser("init", help="生成带注释的配置模板", allow_abbrev=False)
    template.set_defaults(command="config-init")
    template.add_argument("--source", help="local graph-autofusion repository")
    template.add_argument("--account", help="筛选 npussh 账号，或指定单个目标所属的账号")
    template.add_argument("--environment", help="指定单个环境名或 ID，跳过交互式 npussh list 多选")
    template.add_argument("--afxx-root", "--workflow-root", dest="afxx_root", help="远端工作目录")
    template.add_argument("--mlir", action=argparse.BooleanOptionalAction, default=None,
                          help="控制源码部署是否启用 MLIR，LLVM/LLD 路径可单独保存")
    template.add_argument("--llvm-build-dir", help="远端 LLVM/MLIR 根目录")
    template.add_argument("--lld-bin", help="远端 ld.lld 路径")
    template.add_argument("--non-interactive", action="store_true", help="仅用参数生成配置，不询问缺失项")
    template.add_argument("--output", default=workflow_config.default_config_path(),
                          help="输出路径（默认 ~/.config/afxx/config.yaml；不覆盖已有文件）")
    from afxx.skills import AGENTS
    skills_parser = commands.add_parser("skills", help="安装本地 agent skills", allow_abbrev=False)
    skills_commands = skills_parser.add_subparsers(dest="action", required=True)
    skill_install = skills_commands.add_parser("install", help="安装随 AFXX 发布的 skills", allow_abbrev=False)
    skill_install.set_defaults(command="skills-install")
    skill_install.add_argument("--agent", choices=AGENTS, default="codex",
                                   help="安装目标（默认 codex：~/.agents/skills/）")
    skill_upgrade = skills_commands.add_parser("upgrade", help="同步当前 AFXX 自带的 skills", allow_abbrev=False)
    skill_upgrade.set_defaults(command="skills-upgrade")
    skill_upgrade.add_argument("--backup", action="store_true", help="保留被替换的旧 Skill 备份（默认不保留）")
    skill_upgrade.add_argument("--agent", choices=AGENTS, default="codex",
                                   help="安装目标（默认 codex：~/.agents/skills/）")
    mcp_parser = commands.add_parser("mcp", help="启动 stdio MCP 服务", allow_abbrev=False)
    mcp_parser.add_argument("--config", help="默认配置文件覆盖路径")
    mcp_commands = mcp_parser.add_subparsers(dest="action")
    mcp_upgrade = mcp_commands.add_parser("upgrade", help="更新 Agent MCP 配置并提示重连", allow_abbrev=False)
    mcp_upgrade.set_defaults(command="mcp-upgrade")
    from afxx.agent_targets import MCP_AGENTS
    mcp_upgrade.add_argument("--agent", choices=MCP_AGENTS, required=True)
    mcp_upgrade.add_argument("--profile", help="DeepSeek Harness profile（默认 web）")
    mcp_upgrade.add_argument("--opencode-format", choices=["v1", "v2"], help="OpenCode 配置格式（默认自动识别）")
    commands.add_parser("help", help="显示全部命令及功能说明", allow_abbrev=False)
    parser.set_defaults(
        issue_id=None,
        job=None,
        workflow_id=None,
        request_key=None,
        dry_run=False,
        detach=False,
        seeds_file=None,
        deployment=None,
    )
    env_name, argv = split_target(sys.argv[1:])
    args = parser.parse_args(argv)
    args.env_name = env_name
    if args.command == "replay":
        workflow_common.require_code(args.seed or args.seeds_file, "INVALID_ARGUMENT", "replay requires --seed or --seeds-file")
        workflow_common.require_code(args.backends, "INVALID_ARGUMENT", "replay requires at least one --backend")
    if args.command == "test":
        workflow_common.require_code(args.module, "INVALID_ARGUMENT", "test requires --module")
    if args.command.startswith("deploy-"):
        workflow_common.require_code(not (args.dry_run or args.detach or args.ignore_client), "INVALID_ARGUMENT", "deploy 查询不接受执行参数")
    if args.command.startswith("test-"):
        workflow_common.require_code(not (args.source or args.module or args.suite or args.dry_run or args.detach),
                                     "INVALID_ARGUMENT", "test 查询不接受执行参数")
    if args.command.startswith("replay-"):
        workflow_common.require_code(not (args.dump or args.seed or args.seeds_file or args.dry_run or args.backends or args.no_upload),
                                     "INVALID_ARGUMENT", "replay 查询不接受执行参数")
    if args.command == "help":
        parser.print_help()
        parser.exit()
    return args


def main():
    os.umask(0o077)
    if len(sys.argv) == 5 and sys.argv[1] == "_python_check":
        return workflow_runtime.check_main(sys.argv[2:])
    args = parse_arguments()
    if args.command == "update":
        from afxx.environment.python import validate_selection
        updates = validate_selection({key: getattr(args, key) for key in
                                       ("torch", "torch_npu", "afx", "triton_ascend", "cann", "ops", "tf", "agent_cli")})
    if args.command in ("skills-install", "skills-upgrade"):
        from afxx.skills import install
        return install(upgrade=args.command == "skills-upgrade", agent=args.agent,
                       backup=getattr(args, "backup", False))
    if args.command == "mcp-upgrade":
        from afxx.integration import upgrade_mcp
        return upgrade_mcp(agent=args.agent, profile=args.profile, opencode_format=args.opencode_format)
    if args.command == "config-init":
        result = workflow_config.write_template(args.source, args.output,
            environment=args.environment, account=args.account, afxx_root=args.afxx_root, mlir=args.mlir,
            llvm_build_dir=args.llvm_build_dir, lld_bin=args.lld_bin,
            interactive=sys.stdin.isatty() and not args.non_interactive)
        if sys.stdin.isatty() and not args.non_interactive:
            if workflow_config._prompt("是否提供平台 token？(y/n)", "y", workflow_config._yes_no):
                try:
                    result["auth"] = credentials.login(workflow_config.config(result["config"]), sync_remote=True)
                except workflow_common.WorkflowError as error:
                    retry = "afxx platform login --sync --config " + shlex.quote(result["config"])
                    raise workflow_common.WorkflowError(error.code,
                        str(error) + "；配置文件已保存，无需再次 config init；请运行 " + retry + " 重试登录及同步。",
                        dict(result, auth={"state": "failed", "retry_command": retry})) from None
        return result
    if args.issue_id is not None:
        platform.validate_issue_id(args.issue_id)
    if args.command == "env-status":
        workflow_common.require_code(bool(args.job and args.job.startswith(("ENV-INIT-", "ENV-UPDATE-"))),
                                     "INVALID_ARGUMENT", "env status requires an ENV-INIT/ENV-UPDATE job ID; use deploy/test/replay status for workflow runs")
    if args.job is not None:
        workflow_common.validate_job_id(args.job)
    workflow_common.require_code(
        args.workflow_id is None
        or re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", args.workflow_id),
        "INVALID_ARGUMENT",
        "workflow-id 必须为 1–128 位字母、数字、下划线、点或连字符。",
    )
    try:
        scope = "full"
        if (args.command.startswith(("case-", "platform-")) or args.command == "retest-list"
                or args.command.startswith(("issue-", "verify-")) and args.command != "verify-submit"):
            scope = "platform"
        elif args.command.startswith(("deploy-", "test-", "replay-", "evidence-")) or args.command == "env-status":
            scope = "history"
        if args.command == "platform-login" and args.sync:
            scope = "full"
        if args.env_name is not None:
            source = args.source if args.command in ("deploy", "test") else None
            c = workflow_config.config(args.config, scope, source, env_name=args.env_name)
        elif args.command in ("deploy", "test") and args.source is not None:
            c = workflow_config.config(args.config, "full", args.source)
        else:
            c = workflow_config.config(args.config) if scope == "full" else workflow_config.config(args.config, scope)
    except workflow_common.WorkflowError:
        raise
    except FileNotFoundError as error:
        raise workflow_common.WorkflowError(
            "CONFIG_INVALID", f"配置文件不存在：{args.config}；请在终端运行 afxx config init 交互式创建配置，完成后重试；或用 --config <配置文件路径> 指定已有配置。"
        ) from error
    except (ValueError, OSError, TypeError) as error:
        raise workflow_common.WorkflowError("CONFIG_INVALID", str(error)) from error
    if args.command in ("init", "update", "sync"):
        workflow_common.require_code(
            "python_env" in c,
            "CONFIG_INVALID",
            "init/update requires python_env configuration",
        )
    if args.command == "sync":
        from afxx.environment.platform_sync import synchronize
        return synchronize(c, args, _submit_and_follow)
    if args.command == "check":
        try:
            report = workflow_jobs.environment_check(c)
        except workflow_common.WorkflowError as error:
            raise workflow_common.WorkflowError(error.code, str(error),
                query_views.environment_check(error.data, full=args.full, package=args.package)) from error
        return query_views.environment_check(report, full=args.full, package=args.package)
    if args.command.startswith("test-"):
        workflow_jobs.local_preflight("status")
        if args.command == "test-wait":
            return test_runs.wait(c, args.workflow_id, args.run, timeout=args.timeout)
        return test_runs.list_runs(c, args.workflow_id) if args.command == "test-list" else test_runs.status(c, args.workflow_id, args.run, full=args.full)
    if args.command.startswith("deploy-"):
        workflow_jobs.local_preflight("status")
        if args.command == "deploy-wait":
            from afxx.deploy_wait import wait_for_deploy
            return wait_for_deploy(c, args.workflow_id, args.run, timeout=args.timeout)
        return deploy_runs.list_runs(c, args.workflow_id) if args.command == "deploy-list" else deploy_runs.status(c, args.workflow_id, args.run, full=args.full)
    if args.command.startswith("replay-"):
        workflow_jobs.local_preflight("status")
        if args.command == "replay-list":
            return replay_runs.list_runs(c, args.workflow_id)
        return replay_runs.status(c, args.workflow_id, args.run, full=args.full,
                                  attempt_id=args.attempt, fields=args.fields.split(",") if args.fields is not None else None)
    if args.command.startswith("client-"):
        workflow_common.require_code(math.isfinite(args.timeout) and 0 < args.timeout <= 3600,
                                     "INVALID_ARGUMENT", "client timeout must be in (0, 3600]")
        return query_views.client(workflow_jobs.client_control(c, args.command.split("-", 1)[1], args.timeout), full=args.full)
    if args.command == "platform-login":
        return credentials.login(c, sync_remote=args.sync)
    if args.command == "platform-me":
        return platform.platform_me(c)
    if args.command == "platform-summary":
        return query_views.platform_summary(platform.platform_summary(c, scope=args.scope), full=args.full)
    if args.command == "case-list":
        return platform.case_list(c, **{key: getattr(args, key) for key in ("backend", "status", "arch", "case_key", "case_id", "q", "after", "limit")})
    if args.command == "case-spec":
        return platform.case_spec(c, args.case_key)
    if args.command == "case-history":
        return query_views.case_history(platform.case_history(c, args.case_key, after=args.after, limit=args.limit), full=args.full)
    if args.command == "retest-list":
        return query_views.retest_list(platform.retest_list(c), full=args.full)
    if args.command == "case-compare":
        from afxx.case_compare import query
        return query(c, args.exec_uuids, full=args.full, section=args.section)
    if args.command == "case-execution":
        if args.exec_uuids is not None:
            from afxx.execution_batch import query
            return query(c, args.exec_uuids, full=args.full, section=args.section, offset=args.offset, limit=args.limit)
        query_views.validate_execution_query(args.full, args.section, args.offset, args.limit)
        return query_views.execution(platform.execution_detail(c, args.exec_uuid), full=args.full,
                                    section=args.section, offset=args.offset, limit=args.limit)
    if args.command.startswith(("issue-", "verify-")):
        workflow_config.platform_settings(c, remote=args.command == "verify-submit")
        if args.command == "issue-list":
            return platform.issue_list(c, **{key: getattr(args, key) for key in ("dimension", "backend", "status", "q", "after", "limit")})
        if args.command == "issue-cases":
            return platform.issue_cases(c, args.issue_id, role=args.role, after=args.after, scope=args.scope)
        if args.command == "issue-claim":
            workflow_common.require_code(args.request_key is None or re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", args.request_key),
                                         "INVALID_ARGUMENT", "invalid request-key")
            request_key = args.request_key or uuid.uuid4().hex
            if args.request_key is None:
                print(f"issue claim --request-key {request_key}", file=sys.stderr, flush=True)
            return platform.claim(c, request_key, issue_id=args.issue_id)
        if args.command == "verify-wait":
            from afxx.verify_wait import wait_for_verify
            return wait_for_verify(c, args.issue_id, args.round_no, timeout=args.timeout)
        if args.command == "issue-release":
            return platform.release(c, args.issue_id, args.request_key)
        if args.command == "issue-submit-summary":
            return platform.summarize(c, args.issue_id, args.summary_file, args.request_key)
        if args.command == "issue-detail":
            return query_views.issue_detail(platform.issue_detail(c, args.issue_id), full=args.full)
        if args.command == "issue-renew":
            return platform.renew(c, platform.claimed(c, args.issue_id))
        if args.command == "issue-preview":
            return platform.preview(c, args.issue_id, full=args.full)
        if args.command == "verify-status":
            return query_views.issue_status(platform.poll(c, args.issue_id, args.round_no, include_tasks=True), full=args.full, non_pass=args.non_pass)
        workflow_jobs.local_preflight("status", False, c["connection"])
        if not args.job:
            workflow_common.require_code(bool(args.issue_id), "INVALID_ARGUMENT", "verify requires --issue-id")
            lease = platform.claimed(c, args.issue_id)
            return workflow_jobs.verify_current(c, {key: lease[key] for key in ("id", "lease_id")})
        directory = str(workflow_common.remote_job(c, args.job))
        lease = platform.claimed(c, args.issue_id) if args.issue_id else None
        context = {key: lease[key] for key in ("id", "lease_id")} if lease else None
        code = "import sys,json; sys.path.insert(0,sys.argv[1]); from afxx.afx import platform as p; print(json.dumps(p.retry_remote(sys.argv[1],json.loads(sys.argv[2]))))"
        result = workflow_jobs.remote(
            c, [workflow_runtime.python(c), "-c", code, directory, json.dumps(context)]
        )
        workflow_common.require_code(
            result["state"] == "success",
            result.get("error_code", "PLATFORM_VERIFY_FAILED"),
            result.get("error", "verify failed"),
        )
        return result["verification"]
    workflow_jobs.local_preflight(
        "deploy" if args.command == "doctor" else "status" if args.command.startswith("evidence-") else "package" if args.command == "deploy" and args.ci_package else "status" if args.command == "env-status" else args.command,
        args.dry_run and not (args.command == "deploy" and args.ci_package), c.get("connection")
    )
    if args.command == "doctor":
        return {
            "config": "valid",
            "dependencies": "passed",
            "login": "skipped" if args.dry_run else "passed",
            "dry_run": args.dry_run,
            "effective": {
                key: c[key] for key in ("local", "remote", "runtime", "build", "replay")
            },
        }
    if args.command in ("evidence-list", "evidence-fetch"):
        options = dict(offset=args.offset, path=args.path, full=args.full) if args.command == "evidence-list" else dict(
            path=args.path, max_bytes=args.max_bytes, max_files=args.max_files)
        value = replay_runs.evidence(c, args.workflow_id, args.run, args.command.split("-", 1)[1], **options)
        return query_views.evidence_list(value, full=args.full) if args.command == "evidence-list" else value
    if args.command == "env-status":
        workflow_common.require_code(args.wait or (args.since is None and args.timeout is None),
                                     "INVALID_ARGUMENT", "--since/--timeout require --wait")
        c = workflow_config.frozen_config(c, args.job)
        if args.wait:
            return workflow_jobs.wait_status(c, args.job, since=args.since,
                                             timeout=args.timeout if args.timeout is not None else 30)
        data = workflow_jobs.query_status(c, args.job)
        data["cursor"] = workflow_jobs.status_cursor(data)
        workflow_common.require_code(
            data["state"] != "not_found", "JOB_NOT_FOUND", "未找到任务：" + args.job
        )
        try:
            cleanup = workflow_jobs.cleanup_after_status(c, args.job, data)
        except (OSError, ValueError, KeyError) as error:
            cleanup = {"state": "failed", "error": str(error)}
        if cleanup is not None:
            data["local_snapshot_cleanup"] = cleanup
        data = credentials.complete_init(c, args.job, data)
        return workflow_jobs.complete_config_save(c, args.job, data)
    values = []
    if args.command == "replay":
        values = replay_adapter.requested_seeds(args.seed, args.seeds_file)
    request = {
        "command": args.command,
        "seeds": values,
        "batch": bool(args.seeds_file),
        "deployment": args.deployment,
    }
    if args.command == "replay":
        request.pop("deployment")
        request["dump"] = args.dump
        if args.no_upload:
            request["no_upload"] = True
        request["backends"] = args.backends
        from afxx.run_groups import auto_workflow_id
        return replay_runs.submit(c, request, args.workflow_id or auto_workflow_id(c, "replay"), args.dry_run)
    if args.command == "test":
        suite = args.suite or "all"
        testing.suite_flags(c, args.module, suite)
        request.update(module=args.module, suite=suite)
    if args.command == "deploy":
        workflow_common.require_code(not args.confirm_package or args.ci_package,
                                     "INVALID_ARGUMENT", "--confirm-package requires --ci-package")
        if args.ci_package:
            workflow_common.require_code(not (args.source or args.force or args.clean),
                                         "INVALID_ARGUMENT", "--ci-package cannot combine with --source/--force/--clean")
            from afxx.ci_package import confirm
            artifact = confirm(c, args.confirm_package, dry_run=args.dry_run)
            if args.dry_run:
                return {"state": "confirmation_required", "ci_package": artifact, "dry_run": True}
            request["ci_package"] = artifact
        request["ignore_client"] = args.ignore_client
        if args.force:
            request["force"] = True
        if args.clean:
            request["clean"] = True
    if args.command == "update":
        request["updates"] = updates
        if not args.dry_run:
            from afxx.environment.update_client import confirm
            report = workflow_jobs.environment_update_check(c, updates)
            request["client_shutdown"] = confirm(report, args.stop_client)
        if args.save_config:
            from afxx.config_save import prepare
            request["save_config"] = prepare(args.config, request["updates"], env_name=args.env_name)
    return _submit_and_follow(args, c, request)


def _submit_and_follow(args, c, request):
    if args.command in ("init", "update"):
        data = workflow_jobs.submit_environment(c, request, args.dry_run)
    elif args.command == "test":
        data = run_groups.submit(c, request, args.workflow_id or run_groups.auto_workflow_id(c, "test"), args.dry_run, kind="test")
    elif args.command == "deploy":
        from afxx.run_groups import auto_workflow_id
        data = deploy_runs.submit(c, request, args.workflow_id or auto_workflow_id(c, "deploy"), args.dry_run)
    else:
        data = workflow_jobs.submit(c, request, uuid.uuid4().hex, args.dry_run)
    if (
        args.command
        in ("init", "update", "deploy", "test")
        and not args.dry_run
        and not getattr(args, "detach", False)
    ):
        label = f"{args.command} {data['workflow_id']} run {data['run']}" if args.command in ("deploy", "test") else f"{args.command} job {data['job']}"
        print(
            f"{label} (Ctrl+C stops viewing)",
            file=sys.stderr,
            flush=True,
        )
        command = [
            "python3",
            "-c",
            workflow_jobs.REMOTE_JOB,
            data["remote"],
            "follow",
            args.command,
        ]
        logs = [str(Path(data["remote"]) / "job.log")]
        if args.command in ("init", "update"):
            logs.append(str(Path(data["remote"]) / "uv.log"))
        follow_command = shlex.join([
            "npussh", c["connection"]["environment"],
            shlex.join(["tail", "-n", "100", "-F", "--", *logs]),
        ])
        try:
            workflow_common.run(
                ["npussh", c["connection"]["environment"], shlex.join(command)],
                stdout=sys.stderr,
                stderr=sys.stderr,
            )
            status = workflow_jobs.query_job(c, data["job"])
        except KeyboardInterrupt:
            data["follow_command"] = follow_command
            raise workflow_common.WorkflowError(
                "FOLLOW_INTERRUPTED", "已停止查看，远端任务未取消。继续跟随日志：\n" + follow_command + "\n此命令不会自动退出，按 Ctrl+C 停止查看。", data
            ) from None
        except (
            OSError,
            subprocess.SubprocessError,
            workflow_common.WorkflowError,
        ) as error:
            data["follow_command"] = follow_command
            query_hint = args.command + " status" if args.command in ("deploy", "test") else "env status"
            raise workflow_common.WorkflowError(
                "REMOTE_UNAVAILABLE", "日志连接中断，请用 " + query_hint + " 查询任务。继续跟随日志：\n" + follow_command + "\n此命令不会自动退出，按 Ctrl+C 停止查看。", data
            ) from error
        data.update(state=status["state"], status=status)
        if status["state"] != "success":
            raise workflow_common.WorkflowError(
                status.get("error_code", "WORKER_FAILED"),
                status.get("error", args.command + " 未确认成功"),
                data,
            )
    if args.command == "init" and data.get("state") == "success" and not args.dry_run:
        data = credentials.complete_init(c, data["job"], dict(data, task_type="init"))
    if args.command == "update" and not args.dry_run:
        data = workflow_jobs.complete_config_save(c, data["job"], data)
    return data


def cli():
    if len(sys.argv) > 1 and sys.argv[1] == "mcp" and sys.argv[2:3] != ["upgrade"]:
        try:
            from afxx.mcp_server import main as mcp_main
        except ModuleNotFoundError as error:
            if error.name != "mcp":
                raise
            print("MCP 依赖未安装，请在当前 Python 环境执行：python -m pip install 'afxx[mcp]'", file=sys.stderr)
            return 2

        mcp_main(sys.argv[2:])
        return 0
    _, tokens = split_target(sys.argv[1:])
    argv = [sys.argv[0], *tokens]
    command = argv[1] if len(argv) > 1 else None
    if command in ("issue", "verify", "config", "skills", "mcp", "client", "case", "platform", "retest", "replay", "deploy", "test") and len(argv) > 2 and not argv[2].startswith("-"):
        command += "-" + argv[2]
    if command == "replay-evidence" and len(argv) > 3 and not argv[3].startswith("-"):
        command = "evidence-" + argv[3]
    if command == "env" and argv[2:3] == ["status"]:
        command = "env-status"
    if command in ("client-fuzz", "client-retest") and len(argv) > 3 and not argv[3].startswith("-"):
        command += "-" + argv[3]
    if command == "_python_check":
        return main()
    from afxx.business_status import context_from_arguments
    context = context_from_arguments(sys.argv[1:])
    indent = 2 if sys.stdout.isatty() else None
    try:
        data = main()
        if command == "evidence-list" and sys.stdout.isatty() and isinstance(data.get("directories"), list):
            print(query_views.evidence_tree(data), flush=True)
            return 0
        print(
            json.dumps(response(command, data, context=context), ensure_ascii=False, indent=indent),
            flush=True,
        )
        return 0
    except workflow_common.WorkflowError as error:
        if command == "env" and error.code not in {"INVALID_ARGUMENT", "CONFIG_INVALID"}:
            error = workflow_common.WorkflowError(error.code, str(error) +
                "；如需调整环境，请手动编辑本次 --config 指定的配置（默认 ~/.config/afxx/config.yaml）："
                "Python/uv 路径、下载源、CANN/驱动库等高级字段见 docs/CONFIGURATION.md 的“环境异常时手动配置”。",
                error.data)
        print(
            json.dumps(response(command, error.data, error, context=context), ensure_ascii=False, indent=indent),
            flush=True,
        )
    except ValueError as error:
        print(
            json.dumps(
                response(
                    command,
                    error=workflow_common.WorkflowError("INVALID_ARGUMENT", str(error)),
                    context=context,
                ),
                ensure_ascii=False,
                indent=indent,
            ),
            flush=True,
        )
    except Exception as error:
        print(
            json.dumps(
                response(
                    command,
                    error=workflow_common.WorkflowError("INTERNAL_ERROR", str(error)),
                    context=context,
                ),
                ensure_ascii=False,
                indent=indent,
            ),
            flush=True,
        )
    return 2


if __name__ == "__main__":
    sys.exit(cli())
