from __future__ import annotations

import unittest

import pytest

from tests.support import load_addon_module


budget_module = load_addon_module("context.budget", namespace="budget_tests")
resolve_context_window_tokens = budget_module.resolve_context_window_tokens


class ContextWindowResolutionTests(unittest.TestCase):
	def test_model_metadata_is_authoritative_for_cloud(self) -> None:
		self.assertEqual(
			resolve_context_window_tokens(
				provider_id="openai",
				model_context_tokens=128000,
				model_configured_tokens=4096,
				global_configured_tokens=8192,
			),
			128000,
		)

	def test_local_model_pin_is_capped_by_model_metadata(self) -> None:
		self.assertEqual(
			resolve_context_window_tokens(
				provider_id="ollama",
				model_context_tokens=8192,
				model_configured_tokens=16384,
				global_configured_tokens=4096,
			),
			8192,
		)

	def test_local_model_pin_precedes_global_setting_without_metadata(self) -> None:
		self.assertEqual(
			resolve_context_window_tokens(
				provider_id="llama-cpp-server",
				model_context_tokens=None,
				model_configured_tokens=16384,
				global_configured_tokens=4096,
			),
			16384,
		)

	def test_local_global_setting_is_next_fallback(self) -> None:
		self.assertEqual(
			resolve_context_window_tokens(
				provider_id="litert-lm",
				model_context_tokens=None,
				model_configured_tokens=None,
				global_configured_tokens=4096,
			),
			4096,
		)

	def test_cloud_uses_256k_default_without_metadata(self) -> None:
		self.assertEqual(
			resolve_context_window_tokens(
				provider_id="gemini",
				model_context_tokens=None,
				model_configured_tokens=4096,
				global_configured_tokens=8192,
			),
			262144,
		)


if __name__ == "__main__":
	unittest.main()



def test_fixed_model_capacity_honors_lower_global_context():
	assert resolve_context_window_tokens(
		provider_id="litert-lm", model_context_tokens=2048,
		model_configured_tokens=None, global_configured_tokens=1024,
	) == 1024



def test_long_summary_prompt_fails_preflight_with_effective_input_budget():
	window = resolve_context_window_tokens(
		provider_id="litert-lm", model_context_tokens=2048,
		model_configured_tokens=32768, global_configured_tokens=16384,
	)
	assert window == 2048
	budget = budget_module.ContextWindowBudget(
		context_window_tokens=window, reserved_output_tokens=1024, model_name="lfm3-vl-2b",
	)
	counter = budget_module.ApproximateTokenCounter()
	assert budget_module.validate_prompt_budget("Short passage", budget, counter) > 0
	with pytest.raises(budget_module.ContextOverflowError) as caught:
		budget_module.validate_prompt_budget("x" * (5176 * 4), budget, counter)
	assert caught.value.model == "lfm3-vl-2b"
	assert caught.value.input_tokens == 5176
	assert caught.value.limit == 768
	assert caught.value.estimated
