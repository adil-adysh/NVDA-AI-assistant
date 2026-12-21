# -*- coding: utf-8 -*-
# Pylint cannot infer attributes assigned to types.ModuleType() fakes used
# to stub NVDA-internal modules (E1101 ``__name__`` false positives).
# Test files deliberately duplicate the self-contained synthetic-package
# bootstrap so each suite can run standalone (R0801).
# pylint: disable=no-member,duplicate-code
"""Tests for LiteRTModelManager.delete_model coordination logic."""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import pytest

from tests.support import ADDON_ROOT, load_module as _load_file, register_package as _register_package


ROOT_DIR = ADDON_ROOT
MODULE_DIR = ROOT_DIR / "providers"
PACKAGE_NAME = "litert_manager_testpkg"


# ── Package registration ──────────────────────────────────────────
_register_package(PACKAGE_NAME, ROOT_DIR)
_register_package(f"{PACKAGE_NAME}.config", ROOT_DIR / "config")
_register_package(f"{PACKAGE_NAME}.providers", ROOT_DIR / "providers")
_register_package(f"{PACKAGE_NAME}.providers.adapters", [])
_register_package(f"{PACKAGE_NAME}.providers.runtime", [])
_register_package(f"{PACKAGE_NAME}.core", ROOT_DIR / "core")
_register_package(f"{PACKAGE_NAME}.ui", [])
_register_package(f"{PACKAGE_NAME}.ui_host", [])
_register_package(f"{PACKAGE_NAME}.service", [])
_register_package(f"{PACKAGE_NAME}.service.chat", [])
_register_package(f"{PACKAGE_NAME}.context", [])

# ── Stub config submodules ───────────────────────────────────────
class _FakeYamlStore:
	def get(self, key, default=None):
		return default
	def set(self, key, value):
		pass
	def set_many(self, values):
		pass

yaml_store_module = types.ModuleType(f"{PACKAGE_NAME}.config.yaml_store")
yaml_store_module.YamlConfigStore = _FakeYamlStore
sys.modules[yaml_store_module.__name__] = yaml_store_module

state_module = types.ModuleType(f"{PACKAGE_NAME}.config.state")
state_module.ProviderState = type("ProviderState", (), {})
state_module.get_provider_state = mock.MagicMock()
state_module._notify_provider_state_changed = mock.MagicMock()
state_module._notify_litert_server_config_changed = mock.MagicMock()
state_module._notify_llama_server_config_changed = mock.MagicMock()
sys.modules[state_module.__name__] = state_module

# ── Stub core modules that interfaces.py transitively imports ────
canonical_module = types.ModuleType(f"{PACKAGE_NAME}.core.canonical")
canonical_module.Message = type("Message", (), {})
canonical_module.Tool = type("Tool", (), {})
sys.modules[canonical_module.__name__] = canonical_module

messages_module = types.ModuleType(f"{PACKAGE_NAME}.core.messages")
messages_module.ChatMessage = type("ChatMessage", (), {})
messages_module.LLMResponse = type("LLMResponse", (), {})
messages_module.SummaryResponse = type("SummaryResponse", (), {})
sys.modules[messages_module.__name__] = messages_module

# ── Load real modules we depend on ────────────────────────────────
# Stub runtime modules that litert_manager.py imports but we don't test directly
model_download_stub = types.ModuleType(
	f"{PACKAGE_NAME}.providers.runtime.model_download"
)
model_download_stub.ModelDownloadService = (
	mock.MagicMock(name="ModelDownloadServiceStub")
)
model_download_stub.ModelDownloadError = type(
	"ModelDownloadError", (RuntimeError,), {}
)
sys.modules[model_download_stub.__name__] = model_download_stub

# Use a local LLMProviderError for the server stub; the real one is
# extracted from litert_manager_module after loading.
_StubLiteRTServerError = type("_StubLiteRTServerError", (RuntimeError,), {})

server_stub = types.ModuleType(
	f"{PACKAGE_NAME}.providers.runtime.server"
)
server_stub.LiteRTServerError = _StubLiteRTServerError
server_stub.get_litert_supervisor = mock.MagicMock()
sys.modules[server_stub.__name__] = server_stub

# Load config modules first (they have NVDA dependencies we've stubbed)
config_module = _load_file(
	f"{PACKAGE_NAME}.providers.config",
	ROOT_DIR / "providers" / "config.py",
)
settings_module = _load_file(
	f"{PACKAGE_NAME}.config.settings",
	ROOT_DIR / "config" / "settings.py",
)


@pytest.fixture(autouse=True)
def _stable_language():
	settings_module.register_language_resolver(lambda: "en")
	yield
	settings_module.register_language_resolver(None)
litert_models_module = _load_file(
	f"{PACKAGE_NAME}.providers.litert_models",
	ROOT_DIR / "providers" / "litert_models.py",
)
model_manager_module = _load_file(
	f"{PACKAGE_NAME}.providers.model_manager",
	ROOT_DIR / "providers" / "model_manager.py",
)
# Overwrite the stubs with real module after loading
sys.modules[server_stub.__name__] = server_stub
sys.modules[model_download_stub.__name__] = model_download_stub
litert_manager_module = _load_file(
	f"{PACKAGE_NAME}.providers.litert_manager",
	ROOT_DIR / "providers" / "litert_manager.py",
)

# Extract symbols under test
LiteRTModelManager = litert_manager_module.LiteRTModelManager
ModelDownloadService = mock.MagicMock(name="ModelDownloadService")
# LiteRTServerError from the real module (for isinstance checks in tests)
LiteRTServerError = litert_manager_module.LiteRTServerError
LLMProviderError = litert_manager_module.LLMProviderError


class DeleteModelCoordinationTests(unittest.TestCase):
	"""Tests for LiteRTModelManager.delete_model."""

	def setUp(self) -> None:
		# Patch the module-level supervisor singleton getter
		self._supervisor_patcher = mock.patch.object(
			litert_manager_module,
			"get_litert_supervisor",
		)
		self.mock_get_supervisor = self._supervisor_patcher.start()

		# Mock supervisor
		self.mock_supervisor = mock.MagicMock()
		self.mock_get_supervisor.return_value = self.mock_supervisor
		self.mock_supervisor.list_server_models.return_value = [
			"litert-community/gemma-4-E2B-it-litert-lm"
		]

		# Use a real temp dir for fake cache/catalog paths so
		# Path.touch() and Path.mkdir() work on Windows.
		self._temp_dir = tempfile.TemporaryDirectory()
		self._temp_path = Path(self._temp_dir.name)
		self._cache_dir = self._temp_path / "cache"
		self._catalog_dir = self._temp_path / "catalog"
		self._cache_dir.mkdir()
		self._catalog_dir.mkdir()

		# Mock download service
		self.mock_download_svc = mock.MagicMock()
		self.mock_download_svc.cache_dir = self._cache_dir

		# Create manager under test
		self.manager = LiteRTModelManager(
			download_service=self.mock_download_svc,
		)

	def tearDown(self) -> None:
		self._supervisor_patcher.stop()
		self._temp_dir.cleanup()

	def _make_cache_file(self, filename: str) -> Path:
		"""Create a real cache file in the temp dir and wire model_path."""
		path = self._cache_dir / filename
		self.mock_download_svc.model_path.return_value = path
		return path

	def _make_catalog_dir(self, canonical_id: str) -> Path:
		"""Create a real catalog dir and wire catalog_model_dir."""
		dir_name = canonical_id.replace("/", "--")
		path = self._catalog_dir / "models" / dir_name
		path.mkdir(parents=True, exist_ok=True)
		self.mock_supervisor.catalog_model_dir.return_value = path
		return path

	def _set_no_catalog(self) -> None:
		"""Wire catalog_model_dir to return a non-existent path."""
		self.mock_supervisor.list_server_models.return_value = []
		self.mock_supervisor.catalog_model_dir.return_value = (
			self._catalog_dir / "models" / "nonexistent"
		)

	def test_qwen35_primary_and_backend_variants_have_unambiguous_rows(self) -> None:
		model = next(
			model for model in litert_models_module.ALL_MODELS
			if model.friendly_name == "qwen3-5-vl-0-8b"
		)
		self.mock_supervisor.list_server_models.return_value = []
		self.mock_download_svc.is_downloaded.side_effect = lambda name: name == model.filename
		with mock.patch.object(litert_manager_module, "recommended_models", return_value=(model,)):
			rows = self.manager.list_managed_models()

		ids = {row.id for row in rows}
		self.assertIn(model.friendly_name, ids)
		self.assertIn("qwen3-5-vl-0-8b-cpu-text-v0190", ids)
		self.assertIn("qwen3-5-vl-0-8b-gpu-text-v0190", ids)
		self.assertEqual(len(ids), len(rows))
		gpu_row = next(row for row in rows if row.id == "qwen3-5-vl-0-8b-gpu-text-v0190")
		self.assertIn("GPU text build", gpu_row.display_name)
		self.assertIn("Preferred compute backend: GPU", gpu_row.description)

	def test_catalog_repo_registration_updates_primary_row_without_duplicate(self) -> None:
		model = next(
			item for item in litert_models_module.ALL_MODELS
			if item.friendly_name == "qwen3-5-vl-0-8b"
		)
		self.mock_supervisor.list_server_models.return_value = [model.model_id]
		self.mock_download_svc.is_downloaded.return_value = False
		with mock.patch.object(litert_manager_module, "recommended_models", return_value=(model,)):
			rows = self.manager.list_managed_models()
			available_ids = self.manager.get_available_model_ids()

		primary_rows = [row for row in rows if row.id == model.friendly_name]
		self.assertEqual(len(primary_rows), 1)
		self.assertEqual(primary_rows[0].state, model_manager_module.ModelState.DOWNLOADED)
		self.assertIn(model.friendly_name, available_ids)

	def test_backend_override_is_assigned_to_displayed_gemma12_cpu_variant(self) -> None:
		backends = litert_models_module.catalog_backend_overrides()
		self.assertEqual(backends["gemma-4-12b-cpu"], "cpu")

	def test_repo_registered_primary_is_available_when_file_is_also_a_variant(self) -> None:
		model = next(
			item for item in litert_models_module.ALL_MODELS
			if item.friendly_name == "gemma-4-12b"
		)
		self.mock_supervisor.list_server_models.return_value = [model.model_id]
		self.mock_download_svc.is_downloaded.return_value = False
		with mock.patch.object(litert_manager_module, "recommended_models", return_value=(model,)):
			available_ids = self.manager.get_available_model_ids()

		self.assertIn(model.friendly_name, available_ids)

	def test_activating_backend_specific_variant_keeps_global_backend(self) -> None:
		self._set_no_catalog()
		self.mock_supervisor.list_server_models.return_value = []
		with (
			mock.patch.object(settings_module, "set_litert_backend") as set_backend,
			mock.patch.object(litert_manager_module, "set_litert_model_name"),
		):
			self.manager.set_active_model("qwen3-5-vl-0-8b-gpu-text-v0190")

		set_backend.assert_not_called()
		self.mock_supervisor.import_model.assert_called_once()

	def test_catalog_description_reports_backend_and_hardware_target(self) -> None:
		model = next(
			item for item in litert_models_module.ALL_MODELS
			if item.friendly_name == "gemma-4-e2b"
		)
		variant = next(item for item in model.variants if item.variant_id == "intel-ptl")
		with mock.patch.object(litert_manager_module, "_", side_effect=lambda text: text):
			description = self.manager._catalog_description(model, variant)
		self.assertIn("Preferred compute backend: NPU", description)
		self.assertIn("Supported compute backends: NPU", description)
		self.assertIn("Hardware target: Intel Panther Lake", description)

	def test_download_uses_unique_cache_name_for_shared_huggingface_filename(self) -> None:
		self.manager._download_model("internvl3-5-2b", lambda *_args: None)

		self.mock_download_svc.download.assert_called_once()
		kwargs = self.mock_download_svc.download.call_args.kwargs
		self.assertEqual(kwargs["model_name"], "InternVL3_5-2B-model.litertlm")
		self.assertTrue(kwargs["url"].endswith("/resolve/main/model.litertlm"))

	# ── Normal deletion (both catalog + cache exist) ─────────────

	def test_delete_both_catalog_and_cache(self) -> None:
		cache_path = self._make_cache_file("gemma-4-E2B-it.litertlm")
		cache_path.touch()
		self._make_catalog_dir("litert-community/gemma-4-E2B-it-litert-lm")

		self.manager.delete_model("litert-community/gemma-4-E2B-it-litert-lm")

		# Catalog unregister must be called BEFORE cache deletion
		self.mock_supervisor.delete_model.assert_called_once_with(
			"litert-community/gemma-4-E2B-it-litert-lm"
		)
		self.assertFalse(cache_path.exists(), "Cache file should be deleted")

	def test_delete_rejects_an_artifact_filename_as_a_model_id(self) -> None:
		cache_path = self._make_cache_file("gemma-4-E2B-it-gpu.litertlm")
		cache_path.touch()
		self._make_catalog_dir("gemma-4-e2b")

		with self.assertRaises(LLMProviderError):
			self.manager.delete_model("gemma-4-E2B-it-gpu.litertlm")

		self.mock_supervisor.delete_model.assert_not_called()
		self.assertTrue(cache_path.exists())

	# ── Catalog deletion failure must preserve cache ─────────────

	def test_catalog_failure_still_cleans_cache(self) -> None:
		"""A stale server registration must not prevent local cache cleanup."""
		cache_path = self._make_cache_file("gemma-4-E2B-it.litertlm")
		cache_path.touch()
		self._make_catalog_dir("litert-community/gemma-4-E2B-it-litert-lm")
		self.mock_supervisor.delete_model.side_effect = LiteRTServerError(
			"Failed to delete model from catalog"
		)

		self.manager.delete_model("litert-community/gemma-4-E2B-it-litert-lm")
		self.assertFalse(cache_path.exists())

	# ── Cache-only model (no catalog entry) ──────────────────────

	def test_delete_cache_only_model(self) -> None:
		"""When the catalog dir does NOT exist, only cache deletion happens."""
		cache_path = self._make_cache_file("gemma-4-E2B-it.litertlm")
		cache_path.touch()
		self._set_no_catalog()

		self.manager.delete_model("litert-community/gemma-4-E2B-it-litert-lm")

		# CLI delete must NOT be called (nothing to unregister)
		self.mock_supervisor.delete_model.assert_not_called()
		# Cache must be deleted
		self.assertFalse(cache_path.exists())

	# ── Catalog-only model (no cache) ────────────────────────────

	def test_delete_catalog_only_model(self) -> None:
		"""When cache does not exist but catalog does, unregister succeeds."""
		self._make_cache_file("gemma-4-E2B-it.litertlm")
		# cache_path NOT touched → simulates "not in cache"
		self._make_catalog_dir("litert-community/gemma-4-E2B-it-litert-lm")

		# Should not raise
		self.manager.delete_model("litert-community/gemma-4-E2B-it-litert-lm")

		self.mock_supervisor.delete_model.assert_called_once_with(
			"litert-community/gemma-4-E2B-it-litert-lm"
		)

	# ── Neither exists (already deleted) ─────────────────────────

	def test_delete_neither_exists(self) -> None:
		"""Deleting an already-absent model should be a no-op."""
		self._make_cache_file("gemma-4-E2B-it.litertlm")
		# cache_path NOT touched
		self._set_no_catalog()

		# Should not raise
		self.manager.delete_model("litert-community/gemma-4-E2B-it-litert-lm")

		self.mock_supervisor.delete_model.assert_not_called()

	# ── Unknown model ID ─────────────────────────────────────────

	def test_delete_unknown_model_id(self) -> None:
		"""Unknown IDs are rejected instead of deleting an arbitrary path."""
		cache_path = self._make_cache_file("unknown-model.litertlm")
		cache_path.touch()

		# Unknown model → catalog_model_dir returns a possibly-nonexistent path
		self.mock_supervisor.catalog_model_dir.return_value = None
		self.mock_supervisor.list_server_models.return_value = []

		with self.assertRaises(LLMProviderError):
			self.manager.delete_model("unknown-model")

		self.mock_supervisor.delete_model.assert_not_called()
		self.mock_download_svc.model_path.assert_not_called()

	# ── supervisor.catalog_model_dir returns None ─────────────────

	def test_delete_none_catalog_dir(self) -> None:
		"""When catalog_model_dir returns None, skip CLI delete."""
		cache_path = self._make_cache_file("gemma-4-E2B-it.litertlm")
		cache_path.touch()

		self.mock_supervisor.catalog_model_dir.return_value = None
		self.mock_supervisor.list_server_models.return_value = []

		self.manager.delete_model(
			"litert-community/gemma-4-E2B-it-litert-lm"
		)

		self.mock_supervisor.delete_model.assert_not_called()


class TestLiteRTModelManagerSupervisorInjection(unittest.TestCase):
	"""Verify dependency injection of supervisor and worker_client."""

	def test_injected_supervisor_bypasses_getter(self) -> None:
		mock_sup = mock.MagicMock()
		with mock.patch.object(litert_manager_module, "get_litert_supervisor") as mock_getter:
			mgr = LiteRTModelManager(supervisor=mock_sup)
			sup = mgr._get_supervisor()
			self.assertIs(sup, mock_sup)
			mock_getter.assert_not_called()

	def test_injected_worker_client_passed_to_getter(self) -> None:
		mock_client = mock.MagicMock()
		with mock.patch.object(litert_manager_module, "get_litert_supervisor") as mock_getter:
			mgr = LiteRTModelManager(worker_client=mock_client)
			sup = mgr._get_supervisor()
			mock_getter.assert_called_once_with(worker_client=mock_client)
			self.assertIs(sup, mock_getter.return_value)


if __name__ == "__main__":
	unittest.main()

