# TensorFlow 1.15 独立环境

`config.example.yaml` 默认 `tf_env.enabled: true`，`afxx env init` 在主环境安装完成后继续调用随 afxx 打包的 TF 安装器，在 `<afxx_root>/envs/tf` 创建独立环境。需配置 `tf_env.plugin_whl` 指向与 CANN 版本匹配的 `npu_bridge` wheel；aarch64 还需 `tf_env.tensorflow_whl`。`tf_env.enabled: false` 可关闭。已有配置未包含 `tf_env` 时 init 保持原行为；显式执行 `afxx env update --tf` 无需先改配置，会使用默认路径并自动启用 tf_env（同时自动查找 `<afxx_root>` 下的 `npu_bridge-*-<arch>.whl`；aarch64 还会查找 `tensorflow-1.15*.whl`）。`tf_env.index_url` 默认使用与主环境一致的华为云 PyPI 镜像，可通过 `PIP_INDEX_URL` 或 `--index-url` 临时覆盖；pip 默认超时 60s、重试 5 次，可用 `PIP_TIMEOUT`、`PIP_RETRIES` 调整。

更新已有 TF 环境使用 `afxx env update --tf`（可与其他组件一起执行），会按 `tf_env` 配置重新安装 TensorFlow wheel 和 `npu_bridge` 插件，并刷新 `<root>/env.json`；需要保留旧环境时可先手动备份 `<root>`。

TensorFlow 1.15 需要 Python 3.7.5~3.7.11，且依赖 `tensorflow-cpu==1.15` 和匹配 CANN 版本的 TF Adapter（`npu_bridge`），与当前 Inductor 环境的 Python 3.11 + torch/torch_npu 不兼容。使用 `scripts/install_tf115_env.sh` 在独立的 `tf` profile 目录中安装，不修改现有 Inductor 环境。

## 安装

### x86_64 NPU 机器

1. 准备 Python 3.7.5~3.7.11；未提供 `--python` 时脚本会优先使用 `python3.7`，其次用已有 conda 创建 `<root>/python`（`python=3.7.11`）；两者都没有时自动下载 Miniconda3-py37 4.12.0（清华源优先、官方源兜底）安装到 `<root>/python`。
2. 从 [gitcode tensorflow tags](https://gitcode.com/cann/tensorflow/tags) 选择与 CANN 版本匹配的 tag（命名规则 `tfa_${tag版本}_${TF Adapter软件版本}`），获取 `npu_bridge-1.15.0-py3-none-manylinux2014_x86_64.whl`。
3. 执行：

```bash
scripts/install_tf115_env.sh \
  --root <afxx_root>/envs/tf \
  --python /path/to/python3.7 \
  --plugin-whl /path/to/npu_bridge-1.15.0-py3-none-manylinux2014_x86_64.whl
```

### aarch64 NPU 机器

按昇腾文档先编译安装 HDF5 1.10.5（设置 `CPATH`、`LD_LIBRARY_PATH`），使用官网要求的 `linux_gcc7.3.0` 编译 TensorFlow 1.15（注意 nsync 补丁及 ABI=0），然后通过 `--tensorflow-whl` 传入编译好的 wheel：

```bash
scripts/install_tf115_env.sh \
  --root <afxx_root>/envs/tf \
  --python /path/to/python3.7 \
  --tensorflow-whl /path/to/tensorflow-1.15.0-*.whl \
  --plugin-whl /path/to/npu_bridge-1.15.0-py3-none-manylinux2014_aarch64.whl
```

### 本地 CPU 冒烟测试（无 NPU）

```bash
scripts/install_tf115_env.sh --root /tmp/afxx-tf115 --skip-plugin
# 只查看执行步骤：
scripts/install_tf115_env.sh --root /tmp/afxx-tf115 --skip-plugin --dry-run
```

## 产物

- `<root>/venv/`：独立 Python 3.7 虚拟环境（`tensorflow-cpu==1.15`、`torch==1.11.0`、`protobuf<3.21` 等；torch 用于 test-dev 共享库导入，避免 TF 用例报缺 torch）
- `<root>/tfplugin/`：TF Adapter（`npu_bridge`）安装目录
- `<root>/env.sh`：导出 `AFXX_TF_PROFILE=tf`、`AFXX_TF_PYTHON`、`TFPLUGIN_INSTALL_PATH`、`PYTHONPATH`
- `<root>/env.json`：profile、Python、TensorFlow/torch 版本、插件路径、架构、CANN 路径等清单

## 参考文档

- [安装开源框架 TensorFlow 1.15](https://www.hiascend.com/document/detail/zh/TensorFlowCommunity/latest/migration/tfmigr1/docs/zh/tfadapter_1/installation/tensorflow-1-15_install.md)
- [安装框架插件包 TF Adapter](https://www.hiascend.com/document/detail/zh/TensorFlowCommunity/latest/migration/tfmigr1/docs/zh/tfadapter_1/installation/tfadapter_install.md)
