import ast
import builtins
import importlib

from tests.support import ADDON_ROOT, register_package


def test_addon_translator_is_used_for_native_and_web_labels(monkeypatch):
	# NVDA's builtins translator belongs to NVDA. The add-on has its own catalog.
	monkeypatch.setattr(builtins, "_", lambda text: f"NVDA: {text}", raising=False)
	namespace = "addon_translation_tests"
	register_package(namespace, ADDON_ROOT)
	translation = importlib.import_module(f"{namespace}.core.translation")
	translation.register_translator(lambda text: f"Addon: {text}")
	model_config = importlib.import_module(f"{namespace}.config.model_config")
	litert_models = importlib.import_module(f"{namespace}.providers.litert_models")
	session_state = importlib.import_module(f"{namespace}.ui.session_state")

	assert model_config.get_model_config_fields()[0].label == "Addon: Context window size:"
	assert litert_models.GEMMA_4_E2B.description.startswith("Addon: Google Gemma")
	labels = session_state.build_localized_strings(translation._)
	assert labels["send_button"] == "Addon: Send"
	assert labels["composer_heading"] == "Addon: Compose message"
	assert labels["role_user"] == "Addon: You"
	assert labels["response_ready_status"] == "Addon: Response ready."
	translation.register_translator(None)
	assert translation._("Send") == "NVDA: Send"


def test_visible_gesture_scripts_have_extractable_descriptions():
	controller = ast.parse((ADDON_ROOT / "plugin" / "controller.py").read_text(encoding="utf-8"))
	for node in ast.walk(controller):
		if not isinstance(node, ast.FunctionDef) or not node.name.startswith("script_"):
			continue
		if node.name == "script_error":
			# Internal fallback is deliberately absent from the Input Gestures dialog.
			assert not ast.get_docstring(node)
			continue
		description = next((
			kw.value for decorator in node.decorator_list
			if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Name) and decorator.func.id == "script"
			for kw in decorator.keywords if kw.arg == "description"
		), None)
		assert isinstance(description, ast.Call), node.name
		assert isinstance(description.func, ast.Name) and description.func.id == "_", node.name
		assert len(description.args) == 1 and isinstance(description.args[0], ast.Constant), node.name
