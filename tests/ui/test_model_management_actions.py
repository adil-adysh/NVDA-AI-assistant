import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.support import load_addon_module
from tests.support.settings_ui import load_settings_ui


@pytest.fixture
def module(monkeypatch):
    load_settings_ui(monkeypatch)
    speech_port = ModuleType("deterministic_model_ui.ui.nvda_ui")
    speech_port.queue = Mock()
    speech_port.message = Mock()
    monkeypatch.setitem(sys.modules, speech_port.__name__, speech_port)
    return load_addon_module("ui.model_manager", namespace="deterministic_model_ui")


def dialog_shell(module, model=None):
    state = SimpleNamespace(_is_destroyed=False, _mutation_task=None, _fetch_task=None,
        _refresh_generation=2, _refresh_pending=False, _mutation_focus=None,
		_provider=SimpleNamespace(provider_id="test-provider", features=SimpleNamespace(download=False, delete=True, import_model=True)),
		_enabled_store=SimpleNamespace(is_model_visible=Mock(return_value=True)),
        _get_selected_model=lambda: model, _pending_downloads=set(), _models=[],
        _list=Mock(), _populate_model_list=Mock())
    for name in ("_download_btn", "_delete_btn", "_cache_delete_btn", "_import_file_btn",
	             "_import_hf_btn", "_set_active_btn", "_configure_btn", "_enable_btn", "_disable_btn"):
        setattr(state, name, Mock())
    return state


def test_empty_catalog_keeps_import_buttons_enabled(module):
    dialog = dialog_shell(module)
    module.ModelManagerDialog._update_buttons(dialog)
    dialog._import_file_btn.Enable.assert_called_with(True)
    dialog._import_hf_btn.Enable.assert_called_with(True)


def test_missing_registered_source_is_removable(module):
    model = module.ManagedModel(id="missing", display_name="missing", state=module.ModelState.NOT_DOWNLOADED,
        registered=True, actions=(module.ModelAction.REMOVE,))
    dialog = dialog_shell(module, model)
    module.ModelManagerDialog._update_buttons(dialog)
    dialog._delete_btn.Enable.assert_called_with(True)
    dialog._download_btn.Enable.assert_called_with(False)
    dialog._cache_delete_btn.Enable.assert_called_with(False)


def test_old_refresh_completion_cannot_replace_post_mutation_rows(module):
    dialog = dialog_shell(module)
    module.ModelManagerDialog._on_models_fetched(dialog, ["stale"], generation=1)
    dialog._populate_model_list.assert_not_called()


def test_set_active_dispatches_off_event_thread(module):
    dialog = dialog_shell(module, module.ManagedModel("model", "model", module.ModelState.REGISTERED))
    dialog._provider.set_active_model = Mock()
    dialog._run_mutation = Mock()
    module.ModelManagerDialog._on_set_active(dialog, None)
    dialog._provider.set_active_model.assert_not_called()
    dialog._run_mutation.assert_called_once()


def test_explicit_model_ids_do_not_share_loose_active_markers(module):
    model = module.ManagedModel("model-a", "model-a", module.ModelState.REGISTERED,
        actions=(module.ModelAction.SELECT,))
    assert not module._model_matches_active(model, "modela")

def test_inline_download_disables_conflicting_actions(module):
    model = module.ManagedModel("model", "Model", module.ModelState.NOT_DOWNLOADED,
        actions=(module.ModelAction.DOWNLOAD, module.ModelAction.REMOVE, module.ModelAction.SELECT))
    dialog = dialog_shell(module, model)
    dialog._download_task = Mock()
    module.ModelManagerDialog._update_buttons(dialog)
    for control in (dialog._download_btn, dialog._import_file_btn, dialog._import_hf_btn,
                    dialog._delete_btn, dialog._set_active_btn):
        control.Enable.assert_called_with(False)


def test_close_requests_inline_cancellation_without_closing_parent(module):
    dialog = dialog_shell(module)
    dialog._download_task = Mock()
    dialog._cancel_inline_download = Mock()
    dialog.EndModal = Mock()
    close = module.wx.CloseEvent(module.wx.wxEVT_CLOSE_WINDOW)
    close.SetCanVeto(True)
    module.ModelManagerDialog._on_close(dialog, close)
    dialog._cancel_inline_download.assert_called_once()
    assert close.GetVeto()
    dialog.EndModal.assert_not_called()
    assert not dialog._is_destroyed


def test_litert_backends_label_formats_verified_backends(module):
    assert module._litert_backends_label("qwen4-35b-a3b-q2") == "GPU, NPU"
    assert module._litert_backends_label("nonexistent-model") == ""
