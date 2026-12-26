"""Exercise client adapter dependencies without access to the source checkout."""
import base64
import io
import json
import subprocess
import sys
import zipfile

from afxx import jobs


def test_client_bundle_can_prepare_clean_environment(tmp_path, monkeypatch):
    root = tmp_path / "Ascend" / "cann"
    root.mkdir(parents=True)
    (root / "set_env.sh").write_text("export ADAPTER_CANN_READY=yes\n")
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "activate").write_text("export ADAPTER_VENV_READY=yes\n")
    (venv / "bin" / "python").symlink_to(sys.executable)
    config = {"connection": {"environment": "test"},
              "runtime": {"install_root": str(root.parent), "venv_dir": str(venv)},
              "build": {"enable_mlir": False}, "cann": {}}
    monkeypatch.setattr(jobs, "local_preflight", lambda *a: None)
    probe = """
import json, sys
sys.path.insert(0, sys.argv[1])
from afxx.environment.runtime import environment
env = environment(json.loads(sys.argv[2]), clean=True)
assert env['ADAPTER_CANN_READY'] == 'yes'
assert env['ADAPTER_VENV_READY'] == 'yes'
print(json.dumps({'data': {'environment_ready': True}}))
"""

    def remote_capture(argv, *, stdin, timeout, **kwargs):
        assert argv[:2] == ["npussh", "test"]
        payload = json.load(stdin)
        bundle = tmp_path / "adapter"
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(payload["arguments"][0]))) as archive:
            archive.extractall(bundle)
        return subprocess.check_output(
            [sys.executable, "-I", "-c", probe, str(bundle), payload["arguments"][1]],
            cwd=tmp_path, text=True,
        )

    monkeypatch.setattr(jobs.workflow_common, "capture", remote_capture)
    assert jobs.client_control(config, "start") == {"environment_ready": True}
