#!/usr/bin/env python3
"""Install the isolated TensorFlow 1.15 profile during env init.

TF is a separate venv because its Python 3.7 + npu_bridge requirements conflict
with the managed Inductor/PyTorch environment. The packaged installer is shipped
in the immutable runtime bundle, so it also works for pip-installed afxx.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
from pathlib import Path

from afxx import common as workflow_common
from afxx import config as workflow_config


def update_settings(c):
    """Resolve tf_env for an explicit update --tf, even on older configs."""
    settings = c.get("tf_env")
    if settings:
        return dict(settings, enabled=True)
    root = Path(c["runtime"]["venv_dir"]).parent / "envs" / "tf"
    return {
        "enabled": True,
        "root": str(root),
        "python": None,
        "tensorflow_whl": None,
        "plugin_whl": None,
        "plugin_dir": str(root / "tfplugin"),
        "index_url": workflow_config.package_source("python_index"),
    }


def _find_plugin_wheel(settings):
    if settings.get("plugin_whl"):
        return settings["plugin_whl"]
    plugin_dir = Path(settings["plugin_dir"])
    if (plugin_dir / "npu_bridge").is_dir():
        return None
    arch = platform.machine()
    workspace = Path(settings["root"]).parent.parent
    if not workspace.is_dir():
        return None
    candidates = []
    skip = {"venv", ".git", "node_modules", "Ascend", "python", "hdf5", "__pycache__"}
    for directory, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [name for name in dirnames if name not in skip]
        for name in filenames:
            if name.startswith("npu_bridge-") and name.endswith("_" + arch + ".whl"):
                candidates.append(Path(directory) / name)
    return str(max(candidates, key=lambda path: path.stat().st_mtime)) if candidates else None


def _find_tensorflow_wheel(settings):
    if settings.get("tensorflow_whl") or platform.machine() != "aarch64":
        return settings.get("tensorflow_whl")
    workspace = Path(settings["root"]).parent.parent
    if not workspace.is_dir():
        return None
    candidates = []
    skip = {"venv", ".git", "node_modules", "Ascend", "python", "hdf5", "__pycache__"}
    for directory, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [name for name in dirnames if name not in skip]
        for name in filenames:
            if name.startswith("tensorflow-1.15") and name.endswith(".whl"):
                candidates.append(Path(directory) / name)
    return str(max(candidates, key=lambda path: path.stat().st_mtime)) if candidates else None


def install(c, job, *, upgrade=False):
    settings = c.get("tf_env")
    if not settings or not settings["enabled"]:
        return {"state": "skipped"}
    settings = dict(settings)
    plugin_whl = _find_plugin_wheel(settings)
    if plugin_whl:
        settings["plugin_whl"] = plugin_whl
    tensorflow_whl = _find_tensorflow_wheel(settings)
    if tensorflow_whl:
        settings["tensorflow_whl"] = tensorflow_whl
    script = Path(__file__).resolve().parents[1] / "resources" / "install_tf115_env.sh"
    workflow_common.require(script.is_file(), "TF installer is missing from afxx runtime")
    root = Path(settings["root"])
    argv = ["bash", str(script), "--root", str(root)]
    for key, flag in (
        ("python", "--python"),
        ("tensorflow_whl", "--tensorflow-whl"),
        ("plugin_whl", "--plugin-whl"),
        ("plugin_dir", "--tfplugin-install-path"),
        ("index_url", "--index-url"),
    ):
        value = settings.get(key)
        if value:
            argv.extend([flag, value])
    argv.extend(["--cann-root", str(Path(c["runtime"]["install_root"]).resolve())])
    if upgrade:
        argv.append("--upgrade")
    env = dict(os.environ)
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "PIP_TARGET", "PIP_PREFIX", "PIP_USER"):
        env.pop(key, None)
    conda_bin = Path("/opt/conda/bin")
    if not shutil.which("conda") and (conda_bin / "conda").is_file():
        env["PATH"] = str(conda_bin) + os.pathsep + env.get("PATH", "")
    workflow_common.phase(job, "tf_environment")
    workflow_common.run(argv, env=env)
    manifest = root / "env.json"
    workflow_common.require(manifest.is_file(), "TF 环境清单缺失：" + str(manifest))
    report = json.loads(manifest.read_text())
    workflow_common.require(
        report.get("profile") == "tf"
        and report.get("framework") == "TF"
        and report.get("python") == str(root / "venv" / "bin" / "python"),
        "TF 环境清单不完整或路径不匹配",
    )
    workflow_common.update_record(job / "result.json", tf_environment=dict(report, state="ready"))
    return dict(report, state="ready")
