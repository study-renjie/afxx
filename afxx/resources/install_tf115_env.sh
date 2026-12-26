#!/usr/bin/env bash
# Install an isolated TensorFlow 1.15 + TF Adapter (npu_bridge) environment
# for an afxx TF profile. This copy is bundled into afxx's remote runtime.
#
# Reference:
#   https://www.hiascend.com/document/detail/zh/TensorFlowCommunity/latest/migration/tfmigr1/docs/zh/tfadapter_1/installation/tensorflow-1-15_install.md
#   https://www.hiascend.com/document/detail/zh/TensorFlowCommunity/latest/migration/tfmigr1/docs/zh/tfadapter_1/installation/tfadapter_install.md
#
# Usage:
#   scripts/install_tf115_env.sh --root <afxx_root>/envs/tf \
#       --python /path/to/python3.7 \
#       --plugin-whl /path/to/npu_bridge-1.15.0-py3-none-manylinux2014_x86_64.whl
#
# Local CPU-only smoke test (no NPU / TF Adapter):
#   scripts/install_tf115_env.sh --root /tmp/afxx-tf115 --skip-plugin
#
# The script only installs into --root; it does not modify system Python or
# an existing Inductor venv. It never needs root privileges.

set -euo pipefail

usage() {
  cat <<'EOF'
Install TensorFlow 1.15 + TF Adapter (npu_bridge) into an isolated afxx profile.

Options:
  --root DIR                  Target profile directory. Default:
                              ${AFXX_ROOT:-$HOME/afxx-workspace}/envs/tf
  --python PATH               Python 3.7.5~3.7.13 interpreter. If omitted,
                              tries python3.7, then creates a conda prefix
                              <root>/python with python=3.7.11 (if conda exists).
  --tensorflow-whl PATH       Prebuilt tensorflow-1.15.0-*.whl. Required for
                              aarch64; optional for x86_64.
  --plugin-whl PATH           npu_bridge-1.15.0-py3-none-manylinux2014_<arch>.whl
                              (from https://gitcode.com/cann/tensorflow/tags,
                              tag matching the CANN version).
  --tfplugin-install-path DIR TF Adapter install dir. Default: <root>/tfplugin
  --index-url URL             Optional pip index (e.g. a mirror).
  --cann-root DIR             Optional CANN install root to record/check.
  --skip-plugin               Skip TF Adapter installation (CPU-only local test).
  --force                     Recreate <root>/venv and <root>/tfplugin.
  --upgrade                   Reinstall TensorFlow and the TF Adapter wheel in place.
  --dry-run                   Print actions without executing them.
  -h, --help                  Show this help.

Environment:
  AFXX_ROOT                   Used only to derive the default --root.
  PIP_INDEX_URL               Used when --index-url is not passed.
EOF
}

log() { printf '[tf115] %s\n' "$*" >&2; }
die() { printf '[tf115] ERROR: %s\n' "$*" >&2; exit 1; }
run() {
  if [[ "$DRY_RUN" == "1" ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

ROOT="${AFXX_ROOT:-$HOME/afxx-workspace}/envs/tf"
PYTHON_BIN=""
TF_WHL=""
PLUGIN_WHL=""
TFPLUGIN_DIR=""
INDEX_URL="${PIP_INDEX_URL:-https://repo.huaweicloud.com/repository/pypi/simple}"
CANN_ROOT=""
DRY_RUN=0
SKIP_PLUGIN=0
FORCE=0
UPGRADE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --root) ROOT="${2:?--root requires a value}"; shift 2 ;;
    --python) PYTHON_BIN="${2:?--python requires a value}"; shift 2 ;;
    --tensorflow-whl) TF_WHL="${2:?--tensorflow-whl requires a value}"; shift 2 ;;
    --plugin-whl) PLUGIN_WHL="${2:?--plugin-whl requires a value}"; shift 2 ;;
    --tfplugin-install-path) TFPLUGIN_DIR="${2:?--tfplugin-install-path requires a value}"; shift 2 ;;
    --index-url) INDEX_URL="${2:?--index-url requires a value}"; shift 2 ;;
    --cann-root) CANN_ROOT="${2:?--cann-root requires a value}"; shift 2 ;;
    --skip-plugin) SKIP_PLUGIN=1; shift ;;
    --force) FORCE=1; shift ;;
    --upgrade) UPGRADE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1 (use --help)" ;;
  esac
done

[[ -n "$ROOT" && "$ROOT" != "/" ]] || die "invalid --root: $ROOT"
# Keep the isolated TF profile independent of the caller's CANN/Python env.
unset PYTHONPATH PYTHONHOME PIP_TARGET PIP_PREFIX PIP_USER
TFPLUGIN_DIR="${TFPLUGIN_DIR:-$ROOT/tfplugin}"
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|aarch64) ;;
  *) die "unsupported architecture: $ARCH (expected x86_64 or aarch64)" ;;
esac

if [[ -n "$CANN_ROOT" ]]; then
  [[ -d "$CANN_ROOT" ]] || die "CANN root does not exist: $CANN_ROOT"
fi
if [[ -n "${ASCEND_HOME_PATH:-}" && -z "$CANN_ROOT" ]]; then
  CANN_ROOT="$ASCEND_HOME_PATH"
fi

mkdir -p "$ROOT"

# --- Python 3.7.5~3.7.13 -----------------------------------------------------
if [[ -z "$PYTHON_BIN" ]]; then
  if command -v python3.7 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3.7)"
  elif command -v conda >/dev/null 2>&1; then
    PYTHON_BIN="$ROOT/python/bin/python"
    if [[ ! -x "$PYTHON_BIN" ]]; then
      log "python3.7 not found; creating conda prefix $ROOT/python (python=3.7.11)"
      run conda create -y -p "$ROOT/python" python=3.7.11 pip
    fi
  else
    MINICONDA_PY="$ROOT/python/bin/python"
    if [[ -x "$MINICONDA_PY" ]]; then
      log "using existing Python 3.7 at $MINICONDA_PY"
    else
      log "python3.7/conda not found; installing Miniconda Python 3.7 (3.7.13) into $ROOT/python"
      installer="$ROOT/.miniconda3-py37.sh"
      primary="${TF_PYTHON_INSTALLER_URL:-https://mirrors.tuna.tsinghua.edu.cn/anaconda/miniconda/Miniconda3-py37_4.12.0-Linux-${ARCH}.sh}"
      fallback="https://repo.anaconda.com/miniconda/Miniconda3-py37_4.12.0-Linux-${ARCH}.sh"
      if ! run curl --fail --location --show-error --proto '=https' --proto-redir '=https' \
          --connect-timeout 30 --max-time 900 --retry 2 --output "$installer" "$primary"; then
        log "primary Miniconda mirror failed; retrying official source"
        run curl --fail --location --show-error --proto '=https' --proto-redir '=https' \
          --connect-timeout 30 --max-time 900 --retry 2 --output "$installer" "$fallback"
      fi
      run bash "$installer" -b -p "$ROOT/python"
      rm -f "$installer"
    fi
    PYTHON_BIN="$MINICONDA_PY"
    export PATH="$ROOT/python/bin:$PATH"
  fi
fi
if [[ "$DRY_RUN" == "1" && ! -x "$PYTHON_BIN" ]]; then
  log "[dry-run] would create/use Python 3.7 interpreter: $PYTHON_BIN"
else
  [[ -x "$PYTHON_BIN" ]] || die "Python interpreter is not executable: $PYTHON_BIN"
  log "checking Python version: $PYTHON_BIN"
  "$PYTHON_BIN" - <<'PY'
import sys
v = sys.version_info
print(f"[tf115] Python {sys.version.split()[0]}")
assert (v.major, v.minor) == (3, 7) and 5 <= v.micro <= 13, "TensorFlow 1.15 requires Python 3.7.5~3.7.13"
PY
fi

# --- venv --------------------------------------------------------------------
VENV="$ROOT/venv"
if [[ "$FORCE" == "1" && "$DRY_RUN" != "1" ]]; then
  rm -rf "$VENV" "$TFPLUGIN_DIR"
fi
if [[ -L "$VENV" && ! -x "$VENV/bin/python" ]]; then
  log "removing stale venv symlink: $VENV"
  if [[ "$DRY_RUN" != "1" ]]; then
    rm -f "$VENV"
  fi
fi
FRESH_VENV=0
if [[ ! -x "$VENV/bin/python" ]]; then
  log "creating venv: $VENV"
  run "$PYTHON_BIN" -m venv "$VENV"
  FRESH_VENV=1
fi
REINSTALL=0
if [[ "$UPGRADE" == "1" && "$FRESH_VENV" == "0" ]]; then
  REINSTALL=1
fi
VENV_PY="$VENV/bin/python"
PIP_ARGS=(--disable-pip-version-check --timeout "${PIP_TIMEOUT:-60}" --retries "${PIP_RETRIES:-5}")
[[ -n "$INDEX_URL" ]] && PIP_ARGS+=(-i "$INDEX_URL")

run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" --upgrade "pip<24" "setuptools<60" wheel

# --- TensorFlow 1.15 ---------------------------------------------------------
if [[ "$ARCH" == "aarch64" ]]; then
  [[ -n "$TF_WHL" ]] || die "aarch64 requires --tensorflow-whl (compile TensorFlow 1.15 per the Ascend doc; HDF5 1.10.5 + h5py==2.8.0 are also required)."
  [[ -f "$TF_WHL" ]] || die "TensorFlow wheel not found: $TF_WHL"
  log "installing aarch64 TensorFlow prerequisites"
  # h5py==2.8.0 on aarch64 may build from source and needs HDF5 headers.
  # Use the same conda that provides Python to install an isolated HDF5 prefix.
  HDF5_PREFIX="$ROOT/hdf5"
  if [[ ! -f "$HDF5_PREFIX/include/hdf5.h" ]]; then
    log "installing HDF5 1.10.5 headers/libraries into $HDF5_PREFIX"
    if [[ -d "$HDF5_PREFIX/conda-meta" ]]; then
      run conda install -y -p "$HDF5_PREFIX" -c conda-forge hdf5=1.10.5
    else
      run conda create -y -p "$HDF5_PREFIX" -c conda-forge hdf5=1.10.5
    fi
  fi
  export HDF5_DIR="$HDF5_PREFIX"
  export CPATH="$HDF5_PREFIX/include${CPATH:+:$CPATH}"
  export LD_LIBRARY_PATH="$HDF5_PREFIX/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "Cython<3" wheel numpy
  run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "h5py==2.8.0"
  if [[ "$REINSTALL" == "1" ]]; then
    run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" --force-reinstall --no-deps "$TF_WHL"
    run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "$TF_WHL" "protobuf<3.21"
  else
    run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "$TF_WHL" "protobuf<3.21"
  fi
else
  if [[ -n "$TF_WHL" ]]; then
    [[ -f "$TF_WHL" ]] || die "TensorFlow wheel not found: $TF_WHL"
    if [[ "$REINSTALL" == "1" ]]; then
      run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" --force-reinstall --no-deps "$TF_WHL"
      run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "$TF_WHL" "protobuf<3.21"
    else
      run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "$TF_WHL" "protobuf<3.21"
    fi
  else
    if [[ "$REINSTALL" == "1" ]]; then
      log "upgrading tensorflow-cpu==1.15"
      run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" --force-reinstall --no-deps "tensorflow-cpu==1.15"
      run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "tensorflow-cpu==1.15" "protobuf<3.21"
    else
      log "installing tensorflow-cpu==1.15"
      run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "tensorflow-cpu==1.15" "protobuf<3.21"
    fi
  fi
fi

# TF test-dev cases import libs.autofuse_gen.opinfo, whose shared op definitions
# import torch; install the CPU torch package required by those shared libraries.
run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" "torch==1.11.0"

# test-dev libs use these packages for logs, CSV/XLSX and result analysis.
run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" openpyxl pandas decorator psutil scipy sympy attrs

# --- verify TensorFlow -------------------------------------------------------
if [[ "$DRY_RUN" == "1" ]]; then
  log "[dry-run] verify: import tensorflow as tf; print(tf.__version__); print(tf.reduce_sum(tf.random.normal([1000, 1000])))"
else
  log "verifying TensorFlow"
  "$VENV_PY" - <<'PY'
import tensorflow as tf
import torch
print(f"[tf115] TensorFlow {tf.__version__}")
print(f"[tf115] torch {torch.__version__}")
result = tf.reduce_sum(tf.random.normal([1000, 1000]))
print(f"[tf115] smoke result: {result}")
PY
fi

# --- TF Adapter (npu_bridge) -------------------------------------------------
PLUGIN_STATUS="skipped"
if [[ "$SKIP_PLUGIN" == "1" ]]; then
  log "WARNING: --skip-plugin set; TF Adapter is NOT installed (CPU-only test mode)."
elif [[ -n "$PLUGIN_WHL" ]]; then
  [[ -f "$PLUGIN_WHL" ]] || die "TF Adapter wheel not found: $PLUGIN_WHL"
  case "$(basename "$PLUGIN_WHL")" in
    npu_bridge-*.whl) ;;
    *) die "expected npu_bridge-*.whl, got: $(basename "$PLUGIN_WHL")" ;;
  esac
  run mkdir -p "$TFPLUGIN_DIR"
  log "installing TF Adapter into $TFPLUGIN_DIR"
  run "$VENV_PY" -m pip install "${PIP_ARGS[@]}" --force-reinstall -t "$TFPLUGIN_DIR" "$PLUGIN_WHL"
  PLUGIN_STATUS="installed"
else
  if [[ -d "$TFPLUGIN_DIR/npu_bridge" ]]; then
    PLUGIN_STATUS="existing"
    log "TF Adapter already present in $TFPLUGIN_DIR; reusing."
  else
    die "TF Adapter wheel is required for NPU use: pass --plugin-whl npu_bridge-1.15.0-py3-none-manylinux2014_${ARCH}.whl (from https://gitcode.com/cann/tensorflow/tags, tag matching your CANN version), or use --skip-plugin for a CPU-only test."
  fi
fi

# --- environment file + manifest --------------------------------------------
ENV_SH="$ROOT/env.sh"
MANIFEST="$ROOT/env.json"
if [[ "$DRY_RUN" != "1" ]]; then
  cat >"$ENV_SH" <<EOF
# Generated by scripts/install_tf115_env.sh
export AFXX_TF_PROFILE=tf
export AFXX_TF_PYTHON="$VENV_PY"
export TFPLUGIN_INSTALL_PATH="$TFPLUGIN_DIR"
export PYTHONPATH="$TFPLUGIN_DIR\${PYTHONPATH:+:\$PYTHONPATH}"
EOF
  "$VENV_PY" - "$ROOT" "$VENV_PY" "$TFPLUGIN_DIR" "$PLUGIN_WHL" "$ARCH" "$CANN_ROOT" "$PLUGIN_STATUS" <<'PY'
import json, sys, tensorflow as tf, torch
root, python, plugin_dir, plugin_whl, arch, cann_root, plugin_status = sys.argv[1:]
data = {
    "profile": "tf",
    "framework": "TF",
    "python": python,
    "tensorflow": tf.__version__,
    "torch": torch.__version__,
    "tf_plugin_dir": plugin_dir,
    "tf_plugin_wheel": plugin_whl or None,
    "tf_plugin_status": plugin_status,
    "arch": arch,
    "cann_root": cann_root or None,
}
with open(root + "/env.json", "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
print("[tf115] wrote " + root + "/env.json")
PY
else
  log "[dry-run] would write $ENV_SH and $MANIFEST"
fi

log "done: root=$ROOT python=$VENV_PY tensorflow=1.15 torch=1.11 plugin=$PLUGIN_STATUS"
log "load env with: source $ENV_SH"
