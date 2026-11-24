# -*- coding: utf-8 -*-
# Pylint cannot infer attributes assigned to types.ModuleType() fakes used
# to stub NVDA-internal modules (E1101 ``__name__`` false positives).
# Test files deliberately duplicate the self-contained synthetic-package
# bootstrap so each suite can run standalone (R0801).
# pylint: disable=no-member,duplicate-code
from __future__ import annotations

import importlib
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest

from tests.support import ADDON_ROOT, load_module as _load_module, register_package as _register_package


ROOT_DIR = ADDON_ROOT
PACKAGE_NAME = "model_config_testpkg"


_register_package(PACKAGE_NAME, ROOT_DIR)
_register_package(f"{PACKAGE_NAME}.config", ROOT_DIR / "config")

model_config_module = _load_module(
	f"{PACKAGE_NAME}.config.model_config",
	ROOT_DIR / "config" / "model_config.py",
)

ModelSamplingConfig = model_config_module.ModelSamplingConfig
MODEL_CONFIG_FIELDS = model_config_module.MODEL_CONFIG_FIELDS
SAMPLING_FIELD_IDS = model_config_module.SAMPLING_FIELD_IDS


def _with_temp_store(test_case: unittest.TestCase) -> None:
	"""Point the store at a temp file so tests never touch real APPDATA."""
	tmp_dir = tempfile.mkdtemp()
	test_case.addCleanup(shutil.rmtree, tmp_dir, ignore_errors=True)
	model_config_module._store_path = lambda: Path(tmp_dir) / "model_configs.json"  # pylint: disable=protected-access


class ModelConfigStoreTests(unittest.TestCase):
	"""Persistence: set / get / clear round-trips, per-provider isolation."""

	def setUp(self) -> None:
		_with_temp_store(self)

	def test_round_trip_get_set_clear(self) -> None:
		store = model_config_module.ModelConfigStore()
		store.set("openai", "gpt-4o", {"temperature": 0.7, "top_k": 40})
		self.assertEqual(
			store.get("openai", "gpt-4o"),
			{"temperature": 0.7, "top_k": 40},
		)
		store.clear("openai", "gpt-4o")
		self.assertEqual(store.get("openai", "gpt-4o"), {})

	def test_missing_model_returns_empty(self) -> None:
		store = model_config_module.ModelConfigStore()
		self.assertEqual(store.get("ollama", "llama3.2"), {})

	def test_providers_are_isolated(self) -> None:
		store = model_config_module.ModelConfigStore()
		store.set("openai", "gemma-4-E2B", {"num_ctx": 4096})
		store.set("litert-lm", "gemma-4-E2B", {"num_ctx": 32768})
		self.assertEqual(store.get("openai", "gemma-4-E2B"), {"num_ctx": 4096})
		self.assertEqual(store.get("litert-lm", "gemma-4-E2B"), {"num_ctx": 32768})

	def test_clear_keeps_other_models(self) -> None:
		store = model_config_module.ModelConfigStore()
		store.set("ollama", "a", {"temperature": 0.5})
		store.set("ollama", "b", {"temperature": 0.9})
		store.clear("ollama", "a")
		self.assertEqual(store.get("ollama", "a"), {})
		self.assertEqual(store.get("ollama", "b"), {"temperature": 0.9})

	def test_all_returns_every_pinned_model_for_provider(self) -> None:
		store = model_config_module.ModelConfigStore()
		store.set("litert-lm", "model-a", {"num_ctx": 32768})
		store.set("litert-lm", "model-b", {"temperature": 0.5})
		store.set("openai", "gpt-4o", {"temperature": 0.7})
		self.assertEqual(
			store.all("litert-lm"),
			{
				"model-a": {"num_ctx": 32768},
				"model-b": {"temperature": 0.5},
			},
		)

	def test_all_empty_for_unconfigured_provider(self) -> None:
		store = model_config_module.ModelConfigStore()
		self.assertEqual(store.all("litert-lm"), {})

	def test_all_does_not_share_mutable_values(self) -> None:
		store = model_config_module.ModelConfigStore()
		store.set("litert-lm", "model-a", {"num_ctx": 32768})
		all_pins = store.all("litert-lm")
		all_pins["model-a"]["num_ctx"] = 999
		self.assertEqual(store.get("litert-lm", "model-a"), {"num_ctx": 32768})


class ModelSamplingHelpersTests(unittest.TestCase):
	"""API helpers: get / set / clear / resolve semantics."""

	def setUp(self) -> None:
		_with_temp_store(self)

	def test_set_skips_none_fields(self) -> None:
		model_config_module.set_model_sampling(
			"openai",
			"gpt-4o",
			ModelSamplingConfig(temperature=0.7),
		)
		raw = model_config_module.ModelConfigStore().get("openai", "gpt-4o")
		self.assertEqual(raw, {"temperature": 0.7})

	def test_get_returns_explicit_only(self) -> None:
		model_config_module.set_model_sampling(
			"ollama",
			"llama3.2",
			ModelSamplingConfig(num_ctx=4096, top_k=20),
		)
		cfg = model_config_module.get_model_sampling("ollama", "llama3.2")
		self.assertEqual(cfg.num_ctx, 4096)
		self.assertEqual(cfg.top_k, 20)
		self.assertIsNone(cfg.temperature)
		self.assertIsNone(cfg.repeat_penalty)

	def test_get_all_returns_explicit_only_for_all_models(self) -> None:
		model_config_module.set_model_sampling(
			"litert-lm",
			"model-a",
			ModelSamplingConfig(num_ctx=32768, top_k=40),
		)
		model_config_module.set_model_sampling(
			"litert-lm",
			"model-b",
			ModelSamplingConfig(temperature=0.5),
		)
		all_cfg = model_config_module.get_all_model_sampling("litert-lm")
		self.assertEqual(set(all_cfg), {"model-a", "model-b"})
		self.assertEqual(all_cfg["model-a"].num_ctx, 32768)
		self.assertEqual(all_cfg["model-a"].top_k, 40)
		self.assertIsNone(all_cfg["model-a"].temperature)
		self.assertEqual(all_cfg["model-b"].temperature, 0.5)
		self.assertIsNone(all_cfg["model-b"].num_ctx)

	def test_get_all_empty_for_unconfigured_provider(self) -> None:
		self.assertEqual(model_config_module.get_all_model_sampling("litert-lm"), {})

	def test_resolve_explicit_overrides_base(self) -> None:
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		model_config_module.set_model_sampling(
			"openai",
			"gpt-4o",
			ModelSamplingConfig(temperature=0.9, max_tokens=2048),
		)
		resolved = model_config_module.resolve_model_sampling("openai", "gpt-4o", base)
		self.assertEqual(resolved.temperature, 0.9)
		self.assertEqual(resolved.max_tokens, 2048)
		self.assertEqual(resolved.num_ctx, 8192)
		self.assertEqual(resolved.top_p, 0.85)

	def test_resolve_unpinned_returns_base(self) -> None:
		base = ModelSamplingConfig(num_ctx=4096, temperature=0.1, top_p=0.9, max_tokens=512)
		resolved = model_config_module.resolve_model_sampling("ollama", "llama3.2", base)
		self.assertEqual(resolved, base)

	def test_resolve_pinned_only_fields_none_without_explicit(self) -> None:
		# top_k / repeat_penalty must never leak from a global base.
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		resolved = model_config_module.resolve_model_sampling("openai", "gpt-4o", base)
		self.assertIsNone(resolved.top_k)
		self.assertIsNone(resolved.repeat_penalty)

	def test_resolve_pinned_only_fields_used_when_pinned(self) -> None:
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		model_config_module.set_model_sampling(
			"litert-lm",
			"gemma-4-E2B",
			ModelSamplingConfig(top_k=40, repeat_penalty=1.1),
		)
		resolved = model_config_module.resolve_model_sampling("litert-lm", "gemma-4-E2B", base)
		self.assertEqual(resolved.top_k, 40)
		self.assertEqual(resolved.repeat_penalty, 1.1)
		# Wire-fallback fields still come from the base.
		self.assertEqual(resolved.num_ctx, 8192)

	def test_resolve_cloud_suppresses_num_ctx(self) -> None:
		"""num_ctx must be None for cloud providers when not explicitly pinned."""
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		resolved = model_config_module.resolve_model_sampling(
			"openai", "gpt-4o", base, local_backend=False,
		)
		self.assertIsNone(resolved.num_ctx)
		self.assertEqual(resolved.temperature, 0.2)
		self.assertEqual(resolved.max_tokens, 1024)

	def test_resolve_cloud_respects_explicit_num_ctx(self) -> None:
		"""Explicitly pinned num_ctx is still sent for cloud providers."""
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		model_config_module.set_model_sampling(
			"openai",
			"gpt-4o",
			ModelSamplingConfig(num_ctx=2048),
		)
		resolved = model_config_module.resolve_model_sampling(
			"openai", "gpt-4o", base, local_backend=False,
		)
		self.assertEqual(resolved.num_ctx, 2048)

	def test_resolve_local_falls_back_num_ctx(self) -> None:
		"""num_ctx falls back to base for local backends (existing behavior)."""
		base = ModelSamplingConfig(num_ctx=4096, temperature=0.1, top_p=0.9, max_tokens=512)
		resolved = model_config_module.resolve_model_sampling(
			"ollama", "llama3.2", base, local_backend=True,
		)
		self.assertEqual(resolved.num_ctx, 4096)

	def test_clear_model_sampling_removes_entry(self) -> None:
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		model_config_module.set_model_sampling(
			"openai",
			"gpt-4o",
			ModelSamplingConfig(temperature=0.9),
		)
		model_config_module.clear_model_sampling("openai", "gpt-4o")
		resolved = model_config_module.resolve_model_sampling("openai", "gpt-4o", base)
		self.assertEqual(resolved, base)


class ModelConfigFieldTests(unittest.TestCase):
	"""Field registry: provider-agnostic, complete, defaulted."""

	def test_field_ids_match_sampling_fields(self) -> None:
		self.assertEqual(
			{spec.id for spec in MODEL_CONFIG_FIELDS},
			set(SAMPLING_FIELD_IDS) - {"seed"},
		)

	def test_fields_cover_sampling_fields(self) -> None:
		ids = [spec.id for spec in MODEL_CONFIG_FIELDS]
		self.assertEqual(
			ids,
			["num_ctx", "temperature", "top_k", "top_p", "max_tokens", "repeat_penalty"],
		)

	def test_every_field_has_display_default(self) -> None:
		for spec in MODEL_CONFIG_FIELDS:
			self.assertIsNotNone(spec.default, spec.id)

	def test_every_field_has_minimum(self) -> None:
		for spec in MODEL_CONFIG_FIELDS:
			self.assertIsNotNone(spec.minimum, spec.id)

	def test_get_model_config_fields_returns_registry(self) -> None:
		self.assertIs(model_config_module.get_model_config_fields(), MODEL_CONFIG_FIELDS)

	def test_field_by_id_map_complete(self) -> None:
		self.assertEqual(
			set(model_config_module.MODEL_FIELD_BY_ID),
			set(SAMPLING_FIELD_IDS),
		)


class EffectiveFieldValueTests(unittest.TestCase):
	"""Configure-dialog display values."""

	def setUp(self) -> None:
		_with_temp_store(self)

	def test_falls_back_to_static_default_when_unset(self) -> None:
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		value = model_config_module.effective_field_value("openai", "gpt-4o", base, "num_ctx")
		self.assertEqual(value, 8192)

	def test_prefers_pinned_value(self) -> None:
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		model_config_module.set_model_sampling(
			"openai",
			"gpt-4o",
			ModelSamplingConfig(num_ctx=2048),
		)
		value = model_config_module.effective_field_value("openai", "gpt-4o", base, "num_ctx")
		self.assertEqual(value, 2048)

	def test_unpinned_top_k_uses_static_default(self) -> None:
		base = ModelSamplingConfig(num_ctx=8192, temperature=0.2, top_p=0.85, max_tokens=1024)
		value = model_config_module.effective_field_value("openai", "gpt-4o", base, "top_k")
		self.assertEqual(value, 10)


class FallbackFieldValueTests(unittest.TestCase):
	"""Values shown next to a checked "Use default" box (P1)."""

	def setUp(self) -> None:
		_with_temp_store(self)

	def test_wire_fallback_field_uses_provider_global(self) -> None:
		base = ModelSamplingConfig(num_ctx=4096, temperature=0.5, top_p=0.9, max_tokens=512)
		spec = model_config_module.MODEL_FIELD_BY_ID["temperature"]
		value = model_config_module.fallback_field_value(base, "temperature", spec)
		self.assertEqual(value, 0.5)

	def test_pinned_only_field_uses_static_default(self) -> None:
		# top_k has no global fallback — unpinned means static default.
		base = ModelSamplingConfig(num_ctx=4096, temperature=0.5, top_p=0.9, max_tokens=512)
		spec = model_config_module.MODEL_FIELD_BY_ID["top_k"]
		value = model_config_module.fallback_field_value(base, "top_k", spec)
		self.assertEqual(value, 10)

	def test_repeat_penalty_falls_back_to_static_default(self) -> None:
		base = ModelSamplingConfig(num_ctx=4096, temperature=0.5, top_p=0.9, max_tokens=512)
		spec = model_config_module.MODEL_FIELD_BY_ID["repeat_penalty"]
		value = model_config_module.fallback_field_value(base, "repeat_penalty", spec)
		self.assertEqual(value, 0)

	def test_unknown_spec_returns_zero(self) -> None:
		base = ModelSamplingConfig(num_ctx=4096, temperature=0.5, top_p=0.9, max_tokens=512)
		self.assertEqual(model_config_module.fallback_field_value(base, "bogus", None), 0)


class ModelConfigureTitleTests(unittest.TestCase):
	"""Title helper is wx-free and translatable."""

	def test_title_format(self) -> None:
		self.assertEqual(
			model_config_module.model_configure_title("Gemma 4 E2B"),
			"Configure Gemma 4 E2B",
		)


class LiteRTServerConfigChangeEventTests(unittest.TestCase):
	"""set_model_sampling fires the LiteRT config-change event for litert-lm."""

	def setUp(self) -> None:
		_with_temp_store(self)
		self.fired: list[bool] = []
		self._state = importlib.import_module(f"{PACKAGE_NAME}.config.state")
		self._state.subscribe_litert_server_config_change(self._record)

	def tearDown(self) -> None:
		self._state.unsubscribe_litert_server_config_change(self._record)

	def _record(self) -> None:
		self.fired.append(True)

	def test_litert_pin_fires_event(self) -> None:
		model_config_module.set_model_sampling(
			"litert-lm",
			"gemma-4-E2B",
			ModelSamplingConfig(num_ctx=32768),
		)
		self.assertEqual(len(self.fired), 1)

	def test_other_provider_pin_does_not_fire(self) -> None:
		model_config_module.set_model_sampling(
			"openai",
			"gpt-4o",
			ModelSamplingConfig(num_ctx=32768),
		)
		self.assertEqual(self.fired, [])


if __name__ == "__main__":
	unittest.main()


def test_failed_model_config_replace_keeps_previous_preferences(monkeypatch, tmp_path):
	path = tmp_path / "model_configs.json"
	monkeypatch.setattr(model_config_module, "_store_path", lambda: path)
	store = model_config_module.ModelConfigStore()
	store.set("litert-lm", "model", {"thinking": True})
	with mock.patch.object(Path, "replace", side_effect=OSError("cannot replace")):
		with pytest.raises(OSError, match="cannot replace"):
			store.update("litert-lm", "model", {"thinking": False})
	assert store.get("litert-lm", "model") == {"thinking": True}
	assert list(tmp_path.iterdir()) == [path]



def test_concurrent_litert_edits_preserve_thinking_and_sampling(monkeypatch, tmp_path):
	monkeypatch.setattr(model_config_module, "_store_path", lambda: tmp_path / "model_configs.json")
	with ThreadPoolExecutor(max_workers=2) as pool:
		thinking = pool.submit(model_config_module.set_model_thinking, "litert-lm", "model", True)
		sampling = pool.submit(
			model_config_module.set_model_sampling, "litert-lm", "model", ModelSamplingConfig(num_ctx=4096),
		)
		thinking.result()
		sampling.result()
	assert model_config_module.ModelConfigStore().get("litert-lm", "model") == {
		"thinking": True, "num_ctx": 4096,
	}
