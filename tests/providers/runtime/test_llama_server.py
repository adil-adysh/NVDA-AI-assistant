from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import Mock, patch

from tests.support import ADDON_ROOT, load_module, register_package

ROOT = ADDON_ROOT
PACKAGE = "llama_server_testpkg"


def _load_module():
	for name, path in (
		(PACKAGE, ROOT),
		(f"{PACKAGE}.providers", ROOT / "providers"),
		(f"{PACKAGE}.providers.runtime", ROOT / "providers" / "runtime"),
	):
		register_package(name, path)
	interfaces = types.ModuleType(f"{PACKAGE}.providers.interfaces")
	interfaces.LLMProviderError = RuntimeError
	sys.modules[interfaces.__name__] = interfaces
	name = f"{PACKAGE}.providers.runtime.llama_server"
	return load_module(name, ROOT / "providers" / "runtime" / "llama_server.py")


MODULE = _load_module()


class LlamaServerTests(unittest.TestCase):
	def test_refresh_failure_retains_models_with_error_metadata(self) -> None:
		supervisor = MODULE.LlamaServerSupervisor(native_supervisor=Mock())
		supervisor._models_cache = ({"id": "old"},)
		with patch.object(MODULE.urllib.request, "urlopen", side_effect=OSError("offline")):
			self.assertEqual(supervisor.list_models(refresh=True), ({"id": "old"},))
			self.assertEqual(supervisor._models_cache, ({"id": "old"},))
			self.assertIn("offline", supervisor.models_error)
	def test_native_failure_preserves_preset_diagnostic(self) -> None:
		native = Mock()
		native.ensure_ready.side_effect = RuntimeError("llama server process exited unexpectedly with code 1: option 'mlock' not recognized")
		supervisor = MODULE.LlamaServerSupervisor(native_supervisor=native)
		with self.assertRaisesRegex(MODULE.LlamaServerError, "mlock"):
			supervisor.ensure_ready("hf://org/model")
	def test_builds_hugging_face_variant_command_without_shell(self) -> None:
		self.assertEqual(
			MODULE.build_llama_server_args(
				"hf://unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL",
				alias="qwen",
				threads=8,
				context=8192,
			),
			[
				"--host", "127.0.0.1", "--port", "8080",
				"-hf", "unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL",
				"--alias", "qwen", "-t", "8", "-c", "8192",
			],
		)

	def test_start_uses_argument_list_and_can_stop_process(self) -> None:
		mock_native = Mock()
		mock_status = Mock(is_ready=True, is_running=True)
		mock_native.ensure_ready.return_value = mock_status
		supervisor = MODULE.LlamaServerSupervisor(native_supervisor=mock_native)
		progress = []
		for _ in range(2):
			supervisor.start("C:/models/model.gguf", model_id="model", on_progress=progress.append)
		self.assertEqual(progress, [])
		self.assertTrue(mock_native.ensure_ready.called)
		args = mock_native.ensure_ready.call_args.args[1]
		self.assertEqual(args[-4:], ["-m", "C:/models/model.gguf", "--alias", "model"])
		self.assertIn("--host", args)
		supervisor.stop()
		mock_native.stop.assert_called_once()

	def test_restart_forwards_readiness_progress_on_worker_path(self) -> None:
		client = Mock()
		client.send_command.return_value = {"success": True, "status": {"state": "ready_owned", "is_ready": True}}
		supervisor = MODULE.LlamaServerSupervisor(worker_client=client)
		messages = []
		on_progress = messages.append
		supervisor.restart("C:/models/model.gguf", model_id="model", on_progress=on_progress)
		cmd = client.send_command.call_args.args[0]
		self.assertTrue(cmd["report_readiness_progress"])
		self.assertIs(client.send_command.call_args.kwargs["on_progress"], on_progress)
		self.assertEqual(messages, ["Restarting llama-server for model..."])

	def test_wait_until_ready_reports_delayed_progress(self) -> None:
		supervisor = MODULE.LlamaServerSupervisor()
		status = Mock(is_running=True, is_adopted=False)
		monotonic_values = iter([0.0, 10.5, 10.5, 10.5])
		healthy_values = iter([False, True])
		messages = []
		with (
			patch.object(supervisor, "status", return_value=status),
			patch.object(supervisor, "is_healthy", side_effect=lambda: next(healthy_values)),
			patch.object(MODULE.time, "monotonic", side_effect=lambda: next(monotonic_values)),
			patch.object(MODULE.time, "sleep"),
		):
			self.assertTrue(supervisor.wait_until_ready(timeout=20.0, on_progress=messages.append))
		self.assertEqual(messages, ["Still preparing local AI. Please wait."])


if __name__ == "__main__":
	unittest.main()
