# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportUnknownParameterType=false
from __future__ import annotations

import builtins
import threading
import time
from threading import Event, Timer
from collections.abc import Callable
from typing import Any, cast

import addonHandler
from logHandler import log

from ..config.state import (
	ProviderState,
	subscribe_litert_server_config_change,
	subscribe_provider_state_change,
	unsubscribe_litert_server_config_change,
	unsubscribe_provider_state_change,
)
from ..config.settings import (
	get_enabled_providers,
	get_active_provider_config,
	get_local_startup_mode,
	get_provider,
	get_provider_state,
	get_mcp_servers,
)
from ..context.extractors.selection import safe_extract_selection
from ..core.cancellation import RequestCancelled
from ..core.runtime_selection import set_runtime_selection_gate
from ..context.graph_store import save_accessibility_graph
from ..service import get_provider_display_name, provider_control_service
from ..service.error_reporter import ErrorContext, error_reporter
from ..service.model_cache import model_catalog_cache
from ..service.local_provider_lifecycle import LocalProviderLifecycle
from ..ui.host_process import configure_host_lifecycle, fence_host_startup, stop_host
from ..ui.adapter import ui_adapter
from ..ui import nvda_ui
from ..ui.session_state import build_provider_status_message
from ..utils.clipboard import safe_read_clipboard
from ..use_case.types import (
	ATTACH_FOCUSED_IMAGE_TO_CHAT,
	DESCRIBE_FOCUSED_IMAGE,
	DESCRIBE_IMAGE,
	OPEN_CHAT,
	OPEN_CHAT_WITH_PAGE_CONTENT,
	OPEN_CHAT_WITH_SCREENSHOT,
	STRUCTURE_SUMMARY,
	SUMMARY,
	PROOFREAD,
)
from .background import BackgroundTaskRunner, ensure_provider_server_ready
from .factory import build_plugin_services
from .layer_mode import AssistantLayerController
from ..core.command_session import Choice
from .local_provider_startup import schedule_active_local_provider_start
from .presenter import UseCasePresenter
from .types import PluginServices
from .worker_supervisor import configure_worker_owner, shutdown_worker_owner


def _translate(message: str) -> str:
	return message


_ = cast(Callable[[str], str], getattr(builtins, "_", _translate))


_MODEL_LIST_LOADING_DELAY_SECONDS = 0.4


def _translate_llama_model_state(status: object) -> str:
	if not isinstance(status, dict):
		return ""
	if status.get("failed") or status.get("value") == "failed":
		# TRANSLATORS: Runtime status label for a llama.cpp model that failed to load.
		return _("failed")
	value = str(status.get("value") or "").strip().lower()
	return {
		# TRANSLATORS: Runtime status label for a loaded llama.cpp model.
		"loaded": _("loaded"),
		# TRANSLATORS: Runtime status label for a llama.cpp model currently loading.
		"loading": _("loading"),
		# TRANSLATORS: Runtime status label for an unloaded llama.cpp model.
		"unloaded": _("unloaded"),
	}.get(value, "")


def _extract_llama_model_state(items: Any, model_id: str) -> str:
	for item in items:
		if not isinstance(item, dict):
			continue
		if str(item.get("id") or "").strip() == model_id:
			return _translate_llama_model_state(item.get("status"))
	return ""


def _format_model_choice_label(provider_id: str, model: Any) -> str:
	label = model.display_name or model.id
	if provider_id != "llama-cpp-server":
		return label
	raw = getattr(model, "raw", None)
	state = _translate_llama_model_state(raw.get("status") if isinstance(raw, dict) else None)
	if not state:
		return label
	# TRANSLATORS: Model selector entry with its current runtime state.
	return _("{model} ({state})").format(model=label, state=state)


class AIAssistantApplication:
	def __init__(self, host: Any) -> None:
		super().__init__()
		addonHandler.initTranslation()
		from ..utils.logger import attach_nvda_log_bridge

		attach_nvda_log_bridge()
		try:
			import languageHandler
			from ..config.settings import register_language_resolver

			register_language_resolver(languageHandler.getLanguage)
		except Exception:
			pass
		log.debug("Browser Assistant plugin initializing")
		self._host = host
		self._terminating = threading.Event()
		self._litert_config_lock = threading.Lock()
		self._litert_config_pending = False
		self._litert_config_running = False
		configure_host_lifecycle()
		from ..providers.runtime.server import get_litert_supervisor
		from ..providers.runtime.llama_server import get_llama_supervisor

		self._local_lifecycle = LocalProviderLifecycle(
			get_provider=get_provider,
			stop_servers={
				"litert-lm": lambda: get_litert_supervisor().stop(),
				"llama-cpp-server": lambda: get_llama_supervisor().stop(),
			},
		)
		set_runtime_selection_gate(self._local_lifecycle.gate)
		from ..service.llama_operations import initialize_model_operations
		initialize_model_operations()
		self._worker_owner = configure_worker_owner()
		self._services = build_plugin_services()
		self._auto_start_active_local_provider()
		self._last_provider_state = get_provider_state()
		self.presenter = UseCasePresenter(
			chat_coordinator=self._services.chat_coordinator,
			conversation_service=self._services.conversation_service,
			tool_registry=self._services.tool_registry,
		)
		ui_adapter.register_provider_ready_handler(ensure_provider_server_ready)
		self.background = BackgroundTaskRunner(
			llm_service=self._services.llm_service,
			use_case_engine=self._services.use_case_engine,
			progress_handler=self.presenter.progress_handler,
			error_handler=self.presenter.present_use_case_error,
		)
		self.layer_mode = AssistantLayerController(
			bindings=(
				("s", host.script_summarizeCurrentPage),
				("o", host.script_summarizePageStructure),
				("g", host.script_proofreadFocusedText),
				("i", host.script_describeCurrentWindow),
				("f", host.script_describeFocusedObject),
				("c", host.script_openChatWindow),
				("p", host.script_openChatWithPageContent),
				("x", host.script_openChatWithScreenshot),
				("z", host.script_attachFocusedObjectToChat),
				("v", host.script_attachSelectionToChat),
				("b", host.script_attachClipboardToChat),
				("t", host.script_toggleAIProvider),
				("m", host.script_selectModel),
				("r", host.script_reportCurrentProviderModel),
				("l", host.script_showLastResult),
				("h", host.script_assistantLayerHelp),
				("q", host.script_stopActiveRequests),
			),
			bind_gesture=host.bindGesture,
			clear_gesture_bindings=host.clearGestureBindings,
			restore_default_gestures=host._restore_default_gesture_bindings,
		)
		subscribe_provider_state_change(self._on_provider_state_change)
		subscribe_litert_server_config_change(self._on_litert_config_changed)
		# Preload model catalog for all enabled providers in the background
		# so that the first "m" gesture or model manager dialog open is instant.
		try:
			model_catalog_cache.preload_all()
		except Exception as error:
			error_reporter.report(
				error,
				ErrorContext(operation="model catalog preload", origin="application startup", optional=True),
			)
		log.debug("Browser Assistant plugin initialized")
		try:
			self._services.mcp_catalog.start_configured(get_mcp_servers())
		except Exception:
			log.exception("Error scheduling MCP server startup")

	@property
	def services(self) -> PluginServices:
		return self._services

	def _auto_start_active_local_provider(self) -> None:
		"""Apply the active local provider's startup policy in the background.

		The check is cheap — only reads config and checks disk paths.
		Actual server startup (including the health/adopt probe for a
		server that survived an NVDA restart) runs on a daemon thread so
		NVDA startup is never delayed or blocked on socket I/O.
		"""
		try:
			provider = get_provider()
			from ..providers.runtime.server import get_litert_supervisor

			if "litert-lm" in get_enabled_providers():
				supervisor = get_litert_supervisor()
				cleanup_pending = supervisor.cleanup_pending
				if cleanup_pending or supervisor.upgrade_available:
					from ..ui.litert_upgrade_notice import show_litert_upgrade_notice

					nvda_ui.queue(show_litert_upgrade_notice, cleanup_pending=cleanup_pending)
			startup_mode = get_local_startup_mode(provider)
			if startup_mode != "server":
				return
			# A llama server without a selected configuration has nothing to
			# start. Keep model management available without raising a startup error.
			if provider == "llama-cpp-server" and startup_mode == "server" and not str(get_active_provider_config().model_name or "").strip():
				log.debug("Skipping llama.cpp server startup because no model is configured")
				return
			litert_installed = True
			if provider == "litert-lm" and startup_mode == "server":
				litert_installed = get_litert_supervisor().is_installed

			thread = schedule_active_local_provider_start(
				provider=provider,
				litert_installed=litert_installed,
				startup_mode=startup_mode,
				ensure_ready=lambda: self._local_lifecycle.run_selected(provider, ensure_provider_server_ready),
				should_start=lambda: not self._terminating.is_set() and get_provider() == provider,
				report_error=lambda error, active_provider: error_reporter.report(
					error,
					ErrorContext(
						operation="provider server startup",
						provider=active_provider,
						origin="application startup",
					),
				),
			)
			if thread is not None:
				log.debug("%s %s startup scheduled in background", provider, startup_mode)
		except Exception:
			log.exception("Error during local-provider auto-start check")

	def cancel_active_requests(self) -> int:
		"""Request cancellation for chat, summary, and image inference."""
		count = self.background.cancel_active_requests() + ui_adapter.cancel_chat_requests()
		# TRANSLATORS: Spoken after requesting cancellation of active AI inference.
		nvda_ui.message(_("Stopping active AI requests.") if count else _("No active AI requests to stop."))
		return count

	def terminate(self) -> None:
		self._terminating.set()
		unsubscribe_litert_server_config_change(self._on_litert_config_changed)
		self.layer_mode.close()
		fence_host_startup()
		self._local_lifecycle.close()
		try:
			from ..service.llama_operations import shutdown_model_operations
			shutdown_model_operations()
		except Exception:
			log.exception("Error closing model operations during terminate")
		try:
			self._services.mcp_catalog.close()
		except Exception:
			log.exception("Error closing MCP catalog event service during terminate")
		try:
			self.background.close()
		except Exception:
			log.exception("Error closing background tasks during terminate")
		try:
			shutdown_worker_owner()
		except Exception:
			log.exception("Error closing worker owner during terminate")
		try:
			self.presenter.close()
		except Exception:
			log.exception("Error closing presenter during terminate")
		try:
			unsubscribe_provider_state_change(self._on_provider_state_change)
		except Exception:
			log.exception("Error unsubscribing provider state listener")
		try:
			self._services.provider.close()
		except Exception:
			log.exception("Error closing provider during terminate")
		try:
			stop_host()
		except Exception:
			log.exception("Error stopping UI host during terminate")
		try:
			from ..config.settings import register_language_resolver

			register_language_resolver(None)
		except Exception:
			log.exception("Error unregistering language resolver during terminate")

	def _on_litert_config_changed(self) -> None:
		if self._terminating.is_set() or get_provider() != "litert-lm":
			return
		with self._litert_config_lock:
			self._litert_config_pending = True
			if self._litert_config_running:
				return
			self._litert_config_running = True
		threading.Thread(
			target=self._apply_litert_config_changes,
			name="LiteRTSettingsApply",
			daemon=True,
		).start()

	def _apply_litert_config_changes(self) -> None:
		from ..config.settings import is_progress_enabled
		from ..providers.runtime.server import get_litert_supervisor

		def can_announce() -> bool:
			return not self._terminating.is_set() and get_provider() == "litert-lm" and is_progress_enabled()

		def deliver_progress(message: str) -> None:
			if can_announce():
				nvda_ui.message(message)

		def apply_if_running() -> None:
			supervisor = get_litert_supervisor()
			status = supervisor.status(refresh=True)
			if status.is_running and not status.is_adopted and not supervisor.matches_current_configuration(status=status):
				restarting = Event()
				restarting.set()

				def report_progress(message: str) -> None:
					if message and restarting.is_set() and can_announce():
						nvda_ui.queue(deliver_progress, message)

				restart_started = time.monotonic()
				log.info("Restarting LiteRT-LM server to apply saved settings")
				try:
					supervisor.ensure_ready(timeout=60.0, on_progress=report_progress)
				finally:
					restarting.clear()
				log.info(
					"LiteRT-LM settings restart completed (elapsed_ms=%d)",
					int((time.monotonic() - restart_started) * 1000),
				)
				if can_announce():
					# TRANSLATORS: Spoken after saving LiteRT-LM settings finishes restarting the server.
					nvda_ui.queue(deliver_progress, _("LiteRT-LM server restarted."))

		while True:
			with self._litert_config_lock:
				if self._terminating.is_set() or not self._litert_config_pending:
					self._litert_config_running = False
					return
				self._litert_config_pending = False
			try:
				self._local_lifecycle.gate.run("litert-lm", apply_if_running)
			except RequestCancelled:
				continue
			except Exception as error:
				error_reporter.report(
					error, ErrorContext(operation="apply LiteRT-LM settings", provider="litert-lm", origin="settings"),
				)

	def _on_provider_state_change(self, provider_state: ProviderState) -> None:
		"""Handle provider state changes off the main thread.

		The call chain includes synchronous IPC (``sync_session_state``
		via ``update_provider_state``) which can block for seconds while
		the host process starts or responds.  We must not block the
		NVDA main thread.
		"""
		self.layer_mode.provider_changed(provider_state.provider)
		threading.Thread(
			target=self._handle_provider_state_change,
			args=(provider_state,),
			name="ProviderStateChange",
			daemon=True,
		).start()

	def _handle_provider_state_change(self, provider_state: ProviderState) -> None:
		self._local_lifecycle.run_selected(
			provider_state.provider, lambda: self._present_provider_state_change(provider_state),
		)

	def _present_provider_state_change(self, provider_state: ProviderState) -> None:
		if provider_state != get_provider_state():
			return
		previous_state = self._last_provider_state
		self._last_provider_state = provider_state
		self.presenter.update_provider_state(provider_state)
		if provider_state != previous_state:
			self.background.start_model_preload()

	def run_summary(self) -> None:
		log.debug("AIAssistantApplication.run_summary called")
		self.background.run_use_case_in_background(
			SUMMARY,
			# TRANSLATORS: Title shown for the page summary result.
		title=_("Page summary"),
			# TRANSLATORS: Title shown for the page summary result.
			render_result=lambda result: self.presenter.present_use_case_result(result, title=_("Page summary")),
		)

	def run_structure_summary(self) -> None:
		log.debug("AIAssistantApplication.run_structure_summary called")
		self.background.run_use_case_in_background(
			STRUCTURE_SUMMARY,
			# TRANSLATORS: Title shown for the structure summary result.
		title=_("Structure summary"),
			# TRANSLATORS: Title shown for the structure summary result.
			 render_result=lambda result: self.presenter.present_use_case_result(result, title=_("Structure summary")),
		)

	def run_proofread(self) -> None:
		log.debug("AIAssistantApplication.run_proofread called")
		self.background.run_use_case_in_background(
			PROOFREAD,
			# TRANSLATORS: Title shown for the spelling and grammar result.
			title=_("Spelling and grammar correction"),
			render_result=lambda result: self.presenter.present_use_case_result(
				result, title=_("Spelling and grammar correction")
			),
		)

	def describe_current_window(self) -> None:
		self.background.run_use_case_in_background(
			DESCRIBE_IMAGE,
			# TRANSLATORS: Title shown for the image description result.
		title=_("Image description"),
			# TRANSLATORS: Title shown for the image description result.
			render_result=lambda result: self.presenter.present_use_case_result(result, title=_("Image description")),
		)

	def open_chat_window(
		self,
		initial_text: str | None = None,
		initial_image_base64: str | None = None,
		page_context: object | None = None,
	) -> None:
		self.presenter.open_chat_window(
			initial_text=initial_text,
			initial_image_base64=initial_image_base64,
			page_context=page_context,
		)

	def open_chat(self) -> None:
		self.background.run_use_case_in_background(
			OPEN_CHAT,
			# TRANSLATORS: Title shown for the AI chat window.
			title=_("AI Chat"),
			render_result=lambda result: self.open_chat_window(
				initial_text=result.initial_text,
				initial_image_base64=result.initial_image_base64,
			),
		)

	def open_chat_with_page_content(self) -> None:
		self.background.run_use_case_in_background(
			OPEN_CHAT_WITH_PAGE_CONTENT,
			# TRANSLATORS: Title shown for the AI chat window.
			title=_("AI Chat"),
			render_result=lambda result: self.open_chat_window(
				initial_text=result.initial_text,
				page_context=result.prompt_context,
			),
		)

	def open_chat_with_screenshot(self) -> None:
		self.background.run_use_case_in_background(
			OPEN_CHAT_WITH_SCREENSHOT,
			# TRANSLATORS: Title shown for the AI chat window.
			title=_("AI Chat"),
			render_result=lambda result: self.open_chat_window(
				initial_text=result.initial_text,
				initial_image_base64=result.initial_image_base64,
			),
		)

	def describe_focused_object(self) -> None:
		self.background.run_use_case_in_background(
			DESCRIBE_FOCUSED_IMAGE,
			# TRANSLATORS: Title shown for the focused object image description result.
			title=_("Focused object description"),
			# TRANSLATORS: Title shown for the focused object image description result.
			render_result=lambda result: self.presenter.present_use_case_result(result, title=_("Focused object description")),
		)

	def attach_focused_object_to_chat(self) -> None:
		self.background.run_use_case_in_background(
			ATTACH_FOCUSED_IMAGE_TO_CHAT,
			# TRANSLATORS: Title shown for the AI chat window.
			title=_("AI Chat"),
			render_result=lambda result: self.open_chat_window(
				initial_text=result.initial_text,
				initial_image_base64=result.initial_image_base64,
			),
		)

	def attach_selection_to_chat(self) -> None:
		"""Extract selected text from the focused NVDA object and inject it into the current chat conversation."""
		selected_text = safe_extract_selection()
		if selected_text is None:
			# TRANSLATORS: Message spoken when nothing is selected in the current focus.
			nvda_ui.message(_("No text is currently selected."))
			return

		# TRANSLATORS: Message spoken when selected text is extracted and injected into chat.
		nvda_ui.message(_("Adding selected text to chat."))
		self.open_chat_window(
			initial_text=selected_text,
		)

	def attach_clipboard_to_chat(self) -> None:
		"""Read text from the system clipboard and inject it into the current chat conversation."""
		clipboard_text = safe_read_clipboard()
		if clipboard_text is None:
			# TRANSLATORS: Message spoken when the clipboard is empty or contains non-text content.
			nvda_ui.message(_("No text content found in clipboard."))
			return

		# TRANSLATORS: Message spoken when clipboard text is read and injected into chat.
		nvda_ui.message(_("Adding clipboard content to chat."))
		self.open_chat_window(
			initial_text=clipboard_text,
		)

	def activate_assistant_layer(self) -> None:
		self.layer_mode.activate()

	def capture_accessibility_graph(self) -> None:
		nvda_ui.message(_("Capturing the current accessibility graph."))
		threading.Thread(
			target=self._capture_accessibility_graph_worker,
			name="AccessibilityGraphCapture",
			daemon=True,
		).start()

	def _capture_accessibility_graph_worker(self) -> None:
		try:
			snapshot = self._services.context_pipeline.capture_current_page_snapshot()
			graph = getattr(snapshot, "graph", None) if snapshot is not None else None
			if graph is None:
				nvda_ui.queue(nvda_ui.message, _("No accessibility graph is available for the current window."))
				return
			path = save_accessibility_graph(
				graph,
				title=getattr(snapshot, "title", ""),
				app_title=getattr(snapshot, "appTitle", ""),
				source=getattr(snapshot, "source", ""),
			)
			nvda_ui.queue(
				nvda_ui.message,
				_("Accessibility graph saved as {filename}.").format(filename=path.name),
			)
		except Exception:
			log.exception("Unable to capture accessibility graph")
			nvda_ui.queue(nvda_ui.message, _("Unable to save the accessibility graph."))

	def report_current_provider_model(self) -> None:
		"""Announce configured status without starting services or moving focus."""
		state = get_provider_state()
		model = (state.model_name or "").strip() or _("Not selected")
		# TRANSLATORS: Spoken status of the configured AI provider and model.
		parts = [_("Provider: {provider}. Model: {model}.").format(
			provider=get_provider_display_name(state.provider), model=model,
		)]
		status_note = self._passive_local_status_message(state.provider, (state.model_name or "").strip())
		if status_note:
			parts.append(status_note)
		nvda_ui.message(" ".join(parts))

	@staticmethod
	def _passive_local_status_message(provider_id: str, model_id: str) -> str:
		if provider_id not in {"litert-lm", "llama-cpp-server"}:
			return ""
		try:
			if provider_id == "litert-lm":
				from ..providers.runtime.server import get_litert_supervisor
				supervisor = get_litert_supervisor()
				status = supervisor.status()
				models = ()
				config = get_active_provider_config()
				litert_backend = str(getattr(config, "litert_backend", "") or "").strip().upper()
				litert_upgrade = bool(getattr(supervisor, "upgrade_available", False))
			else:
				from ..providers.llama_manager import LlamaCppModelManager
				from ..providers.runtime.llama_server import default_llama_server_executable, get_llama_supervisor
				config = get_active_provider_config()
				host, port = LlamaCppModelManager._server_address(config)
				executable = str(getattr(config, "server_executable", "") or "").strip() or default_llama_server_executable()
				supervisor = get_llama_supervisor(executable=executable, host=host, port=port)
				status = supervisor.status()
				models = supervisor.cached_models()
				litert_backend = ""
				litert_upgrade = False
		except Exception:
			return ""
		state = str(getattr(status, "state", "") or "")
		is_active = bool(getattr(status, "is_running", False) or getattr(status, "is_adopted", False))
		if is_active and bool(getattr(status, "is_ready", False)):
			message = _("Server: running.")
		elif state in {"starting", "restarting"}:
			message = _("Server: starting.")
		elif state == "failed":
			message = _("Server: failed.")
		else:
			message = _("Server: stopped.")
		if provider_id == "litert-lm":
			if litert_backend:
				message = f"{message} {_('Backend: {backend}.').format(backend=litert_backend)}"
			if litert_upgrade:
				message = f"{message} {_('Runtime upgrade available.')}"
		if provider_id == "llama-cpp-server" and is_active and model_id:
			raw_items = models or tuple(
				getattr(item, "raw", None)
				for item in model_catalog_cache.get_models_or_empty(provider_id)
				if getattr(item, "id", "") == model_id and isinstance(getattr(item, "raw", None), dict)
			)
			model_state = _extract_llama_model_state(raw_items, model_id)
			if model_state:
				message = f"{message} {_('Model state: {state}.').format(state=model_state)}"
		return message

	def show_last_result(self) -> None:
		ui_adapter.show_last_result()

	def toggle_provider(self) -> None:
		"""Announce enabled providers with digit labels and enter digit-selection mode."""
		enabled = get_enabled_providers()
		if not enabled:
			# TRANSLATORS: Message spoken when no AI providers are enabled.
			nvda_ui.message(_("No AI providers are enabled."))
			self.layer_mode.finish()
			return
		token = self.layer_mode.begin_choices(get_provider())
		self.layer_mode.show_choices(
			token, get_provider(),
			[Choice(pid, get_provider_display_name(pid)) for pid in enabled],
			self._select_provider_by_id,
		)

	def _select_provider_by_id(self, provider_id: str) -> None:
		"""Activate a provider by ID and announce the result."""
		try:
			result = provider_control_service.select_provider(provider_id)
		except Exception as error:
			error_reporter.report(
				error,
				ErrorContext(operation="select provider", provider=provider_id, origin="provider selector"),
			)
			return
		provider_label = get_provider_display_name(result.provider_state.provider)
		# TRANSLATORS: Message spoken when the AI provider is switched.
		message = _("AI provider switched to {provider}.").format(provider=provider_label)
		guidance = build_provider_status_message(_, result.readiness)
		if guidance:
			message = f"{message} {guidance}"
		nvda_ui.message(message)

	def select_model_for_current_provider(self) -> None:
		"""Fetch enabled models from cache on a background thread, then announce digit labels.

		Model lists are served from the central ``ModelCatalogCache`` which is
		preloaded at startup.  A cache miss will trigger a synchronous network
		fetch on the background thread — the NVDA main thread is never blocked.
		"""
		layer = self.layer_mode
		provider_id = get_provider()
		provider_label = get_provider_display_name(provider_id)
		token = layer.begin_choices(provider_id)
		fetching = Event()
		readiness_announced = Event()

		def current() -> bool:
			return layer.accepts(token, get_provider()) and get_provider() == provider_id

		def deliver_progress(message: str) -> None:
			if fetching.is_set() and current():
				nvda_ui.message(message)

		def report_progress(message: str) -> None:
			if not message or not fetching.is_set():
				return
			readiness_announced.set()
			nvda_ui.queue(deliver_progress, message)

		def announce_if_slow() -> None:
			if fetching.is_set() and not readiness_announced.is_set():
				nvda_ui.queue(
					deliver_progress,
					# TRANSLATORS: Message spoken when fetching the model list for the current provider takes a moment.
					_("Loading models for {provider}…").format(provider=provider_label),
				)

		def deliver(models=None, error=None) -> None:
			if not current():
				return
			if error is not None:
				layer.finish()
				error_reporter.report(error, ErrorContext(
					operation="select model", provider=provider_id, origin="model selector"))
			elif not models:
				nvda_ui.message(_("No enabled models for the current provider."))
				layer.finish()
			else:
				layer.show_choices(token, provider_id,
					[Choice(model.id, _format_model_choice_label(provider_id, model)) for model in models],
					lambda model_id: self._select_model_by_id(model_id) if current() else None)

		def fetch() -> None:
			fetch_started = time.monotonic()
			fetching.set()
			loading_timer = Timer(_MODEL_LIST_LOADING_DELAY_SECONDS, announce_if_slow)
			loading_timer.daemon = True
			loading_timer.start()
			models = None
			error = None
			try:
				if provider_id == "litert-lm":
					ensure_provider_server_ready(on_progress=report_progress, refresh_catalog=False)
				if provider_id in {"litert-lm", "llama-cpp-server"}:
					if readiness_announced.is_set():
						nvda_ui.queue(
							deliver_progress,
							# TRANSLATORS: Message spoken after starting a local AI server when fetching its model list.
							_("Fetching models for {provider}…").format(provider=provider_label),
						)
					provider_control_service.refresh_models(provider_id)
				models = provider_control_service.list_enabled_models(provider_id)
			except Exception as exc:
				error = exc
			finally:
				fetching.clear()
				loading_timer.cancel()
			log.debug(
				"ModelListFetch completed (provider=%s count=%d elapsed_ms=%d readiness_announced=%s error=%s)",
				provider_id,
				len(models or ()),
				int((time.monotonic() - fetch_started) * 1000),
				readiness_announced.is_set(),
				type(error).__name__ if error is not None else None,
			)
			if error is not None:
				nvda_ui.call(deliver, error=error)
			else:
				nvda_ui.call(deliver, models=models)

		threading.Thread(target=fetch, name="ModelListFetch", daemon=True).start()

	def _select_model_by_id(self, model_id: str) -> None:
		"""Activate a model by ID and announce the result.

		Uses ``ProviderControlService.select_model`` which returns a
		``ModelSwitchResult`` with pre-resolved display names — the
		gesture layer no longer performs its own model info lookups.
		"""
		try:
			result = provider_control_service.select_model(model_id)
		except Exception as error:
			error_reporter.report(
				error,
				ErrorContext(operation="select model", model=model_id, origin="model selector"),
			)
			return
		# TRANSLATORS: Message spoken when the AI model is switched.
		message = _("Model switched to {model} on {provider}.").format(
			model=result.model_display_name,
			provider=result.provider_display_name,
		)
		nvda_ui.message(message)

	def show_assistant_layer_help(self) -> None:
		nvda_ui.message(
			# TRANSLATORS: Help message listing all available AI assistant layer commands.
			_(
				"Assistant layer commands: S for summary, O for structure summary, G for spelling and grammar, I for window image describe, F for focused object describe, C for chat, P for page content, X for screenshot, Z for attach focused object to chat, V for attach selection to chat, B for attach clipboard to chat, T for provider select, M for model select, R for current provider and model, L for last result, Q to stop active requests, H for help. Press the key after activating the layer with NVDA+Shift+A."
			)
		)

	def on_provider_state_changed(self, provider_state: ProviderState) -> None:
		self.presenter.update_provider_state(provider_state)
