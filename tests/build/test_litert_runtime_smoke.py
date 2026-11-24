"""Smoke tests for registry imports, managed restarts, and real LiteRT generation."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tests.support import load_addon_module

executor = load_addon_module("worker.executors.litert", namespace="litert_runtime_smoke")


@pytest.fixture
def runtime_python():
	path = executor.default_python_exe()
	if not path.is_file():
		if os.getenv("NVDA_AI_REQUIRE_LITERT_TESTS") == "1":
			pytest.fail("Build and install the pinned LiteRT runtime before this test")
		pytest.skip("Pinned LiteRT runtime is not installed")
	return path


def test_real_runtime_imports_local_file_without_deleting_source(tmp_path, runtime_python):
	source = tmp_path / "model.litertlm"
	source.write_bytes(b"registry-import-fixture")
	worker = executor.LiteRTWorkerExecutor()
	result = worker.import_model(source, "local-test", python_exe=runtime_python, litert_dir=tmp_path / "registry")
	assert result["success"]
	assert Path(result["imported_path"]).read_bytes() == source.read_bytes()
	assert source.exists()


def test_real_huggingface_cli_imports_only_requested_artifact(tmp_path, runtime_python):
	source = tmp_path / "model.litertlm"
	source.write_bytes(b"registry-import-fixture")
	# Replace only the remote download boundary, using the real 0.18 CLI and registry.
	code = '''
import importlib, sys
from unittest.mock import patch
from click.testing import CliRunner
module = importlib.import_module("litert_lm_cli.commands.import")
with patch.object(module.huggingface_download, "download_from_huggingface", return_value=sys.argv[1]) as download:
    result = CliRunner().invoke(module.import_model, ["--from-huggingface-repo", "owner/model", "--huggingface-token", "smoke-test-token", "variants/model.litertlm", "hf-test"])
    assert result.exit_code == 0, result.output
    download.assert_called_once_with(repo_id="owner/model", filename="variants/model.litertlm", token="smoke-test-token")
'''
	env = dict(os.environ, LITERT_LM_DIR=str(tmp_path / "registry"))
	result = subprocess.run([str(runtime_python), "-B", "-c", code, str(source)], env=env, capture_output=True, text=True, timeout=30)
	assert result.returncode == 0, result.stderr
	assert (tmp_path / "registry/models/hf-test/model.litertlm").read_bytes() == source.read_bytes()


def test_packaged_worker_restarts_real_litert_server_for_context_change(tmp_path, runtime_python, monkeypatch):
	import socket
	import uuid
	import urllib.request
	from tests.support import ADDON_ROOT
	supervisors = load_addon_module("plugin.worker_supervisor", namespace="litert_runtime_smoke")
	private_python = ADDON_ROOT / "worker_host/python.exe"
	if not private_python.is_file():
		if os.getenv("NVDA_AI_REQUIRE_PACKAGED_TESTS") == "1":
			pytest.fail("Build the private worker first")
		pytest.skip("Private worker is not built")
	with socket.socket() as reservation:
		reservation.bind(("127.0.0.1", 0))
		port = reservation.getsockname()[1]
	key = uuid.uuid4().hex
	monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
	owner = supervisors.WorkerSupervisor(worker_script_path=ADDON_ROOT / "worker/__main__.py",
		cmd_pipe_name=rf"\\.\pipe\real_litert_cmd_{key}", evt_pipe_name=rf"\\.\pipe\real_litert_evt_{key}",
		auto_restart=False)
	owner.worker_python_path = private_python
	try:
		assert owner.start(), owner.stderr_buffer.get_text()
		client = owner.get_worker_client()
		if model_path := os.getenv("NVDA_AI_LITERT_TEST_MODEL"):
			inspected = client.send_command({
				"type": "litert_inspect_model", "python_exe": str(runtime_python), "model_path": model_path,
			}, timeout=20)
			assert inspected.get("success"), inspected
			assert inspected["metadata"]["max_context_tokens"] == 2048
			assert inspected["metadata"]["dynamic_context"] is False
		command = {"type": "litert_ensure_ready", "python_exe": str(runtime_python),
			"litert_dir": str(tmp_path / "registry"), "host": "127.0.0.1", "port": port,
			"version": executor.DEFAULT_LITERT_VERSION, "timeout_seconds": 15,
			"config": {"default": {"max_num_tokens": 4096}}}
		ready = client.send_command(command, timeout=20)
		assert ready.get("success") and ready.get("status", {}).get("is_ready"), ready
		first_pid = ready["status"]["pid"]
		assert first_pid
		unchanged = client.send_command(command, timeout=20)
		assert unchanged.get("success") and unchanged["status"]["pid"] == first_pid, unchanged

		command["config"] = {"default": {"max_num_tokens": 8192}}
		reloaded = client.send_command(command, timeout=20)
		assert reloaded.get("success") and reloaded["status"]["is_ready"], reloaded
		assert reloaded["status"]["pid"] and reloaded["status"]["pid"] != first_pid
		assert json.loads((tmp_path / "registry/config.json").read_text(encoding="utf-8")) == command["config"]
		with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=3) as response:
			assert response.status == 200
		stopped = client.send_command({"type": "litert_stop", "timeout_seconds": 3}, timeout=5)
		assert stopped.get("success") and not stopped.get("status", {}).get("is_running"), stopped
	finally:
		owner.stop()


@pytest.mark.parametrize("stream", [False, True])
def test_real_litert_generation_honors_output_limit(tmp_path, runtime_python, monkeypatch, stream):
	import socket

	from tests.support import ADDON_ROOT

	model_path = os.getenv("NVDA_AI_LITERT_TEST_MODEL")
	native_path = Path(os.getenv("NVDA_AI_LLM_CLIENT_PATH") or ADDON_ROOT / "lib" / "llm_client.pyd")
	if not model_path or not native_path.is_file():
		pytest.skip("Set NVDA_AI_LITERT_TEST_MODEL to a local CPU-capable model and build llm_client")
	model_path = Path(model_path).resolve(strict=True)
	registry = tmp_path / "registry"
	registered_file = registry / "models" / "generation-test" / "model.litertlm"
	registered_file.parent.mkdir(parents=True)
	# Model artifacts can be several GB. Keep the test registry isolated without copying the model.
	try:
		os.link(model_path, registered_file)
	except OSError:
		shutil.copyfile(model_path, registered_file)

	with socket.socket() as reservation:
		reservation.bind(("127.0.0.1", 0))
		port = reservation.getsockname()[1]
	worker = executor.LiteRTWorkerExecutor(port=port)
	try:
		metadata = worker.inspect_model(str(registered_file), python_exe=str(runtime_python))
		assert metadata["max_context_tokens"] == 2048 and not metadata["dynamic_context"]
		runtime = load_addon_module("providers.runtime.server", namespace="litert_runtime_smoke")
		supervisor = runtime.LiteRTServerSupervisor(
			config_provider=lambda: {"default": {"backend": "cpu", "cache": "no", "max_num_tokens": 32768}},
		)
		monkeypatch.setattr(supervisor, "_litert_dir", lambda: registry)
		monkeypatch.setattr(supervisor, "_server_python", lambda: runtime_python)

		class InspectClient:
			is_connected = True

			def send_command(self, frame, **kwargs):
				return {"success": True, "metadata": worker.inspect_model(frame["model_path"], python_exe=str(runtime_python))}

		supervisor._worker_client = InspectClient()
		assert supervisor.inspect_model_context("generation-test") == 2048
		effective = supervisor._server_config_snapshot()
		assert effective["models"]["generation-test"]["max_num_tokens"] == 2048
		status = worker.ensure_ready(
			config=effective,
			python_exe=runtime_python, litert_dir=registry, timeout_seconds=15,
		)
		assert status["is_ready"], status
		code = """
import importlib, importlib.util, sys
from tests.support import load_addon_module
library, port, stream = sys.argv[1:]
spec = importlib.util.spec_from_file_location("llm_client", library)
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)
sys.modules["llm_client"] = native
adapter = load_addon_module("providers.adapters.openai_compat", namespace="litert_generation_smoke")
config = importlib.import_module("litert_generation_smoke.providers.config")
pins = importlib.import_module("litert_generation_smoke.config.model_config")
provider = adapter.OpenAICompatProvider(config.OpenAICompatConfig(
    provider="litert-lm", base_url=f"http://localhost:{port}/v1", model_name="generation-test",
    timeout_seconds=90, enable_progress=False, num_ctx=1024, max_retries=0, retry_backoff_seconds=0,
    generate_temperature=0.0, generate_top_k=0, generate_top_p=1.0, generate_max_tokens=1,
))
def summarize():
    return provider.summarize(
        "Write the numbers one to twenty in words, separated by spaces.",
        stream_handler=(lambda *args: None) if stream == "True" else None,
    ).text
short = summarize()
pins.set_model_sampling("litert-lm", "generation-test", pins.ModelSamplingConfig(max_tokens=12))
long = summarize()
assert short.strip() and len(long) > len(short), (short, long)
budget = importlib.import_module("litert_generation_smoke.context.budget")
try:
    provider.summarize(
        " a" * 3000,
        stream_handler=(lambda *args: None) if stream == "True" else None,
    )
except budget.ContextOverflowError as error:
    assert error.model == "generation-test" and error.input_tokens > error.limit == 2048, vars(error)
else:
    raise AssertionError("Expected the fixed-context engine to reject the synthetic input")
"""
		monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
		result = subprocess.run(
			[sys.executable, "-B", "-c", code, str(native_path), str(port), str(stream)],
			capture_output=True, text=True, timeout=180,
		)
		assert result.returncode == 0, result.stdout + result.stderr
	finally:
		worker.stop()



def test_metadata_cache_invalidates_when_artifact_changes(tmp_path, monkeypatch):
	artifact = tmp_path / "model.litertlm"
	artifact.write_bytes(b"first")
	worker = executor.LiteRTWorkerExecutor()
	calls = []

	def inspect(*args, **kwargs):
		calls.append(args)
		data = {"schema_version": 1, "max_context_tokens": len(calls) * 1024, "dynamic_context": False}
		return subprocess.CompletedProcess(args[0], 0, json.dumps(data), "")

	monkeypatch.setattr(executor.subprocess, "run", inspect)
	assert worker.inspect_model(str(artifact))["max_context_tokens"] == 1024
	assert worker.inspect_model(str(artifact))["max_context_tokens"] == 1024
	artifact.write_bytes(b"replacement")
	assert worker.inspect_model(str(artifact))["max_context_tokens"] == 2048
	assert len(calls) == 2


def test_inspection_does_not_publish_if_file_changes_during_probe(tmp_path, monkeypatch):
	artifact = tmp_path / "model.litertlm"
	artifact.write_bytes(b"first")
	worker = executor.LiteRTWorkerExecutor()

	def inspect(*args, **kwargs):
		artifact.write_bytes(b"replacement")
		data = {"schema_version": 1, "max_context_tokens": 2048, "dynamic_context": False}
		return subprocess.CompletedProcess(args[0], 0, json.dumps(data), "")

	monkeypatch.setattr(executor.subprocess, "run", inspect)
	with pytest.raises(RuntimeError, match="changed during inspection"):
		worker.inspect_model(str(artifact))
	assert not worker._artifact_metadata
