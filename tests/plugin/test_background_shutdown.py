"""Shutdown behavior for plugin-owned background work."""

from __future__ import annotations

import ast
import sys
import threading
import time
from types import SimpleNamespace
import types

from tests.support import ADDON_ROOT, load_module, register_package


NAMESPACE = "background_shutdown_testpkg"
register_package(NAMESPACE, ADDON_ROOT)
register_package(f"{NAMESPACE}.plugin", ADDON_ROOT / "plugin")
for package_name in ("config", "providers", "providers.runtime", "service", "ui", "use_case"):
	register_package(f"{NAMESPACE}.{package_name}", ADDON_ROOT.joinpath(*package_name.split(".")))


def _stub(relative_name: str, **attributes: object) -> types.ModuleType:
	module = types.ModuleType(f"{NAMESPACE}.{relative_name}")
	for name, value in attributes.items():
		setattr(module, name, value)
	sys.modules[module.__name__] = module
	return module


class _ProviderConfigurationError(Exception):
	pass


class _LiteRTServerError(Exception):
	pass


_stub(
	"providers.interfaces",
	LLMProviderError=RuntimeError,
	ProviderConfigurationError=_ProviderConfigurationError,
)
_stub(
	"providers.runtime.server",
	LiteRTServerError=_LiteRTServerError,
	get_litert_supervisor=lambda: SimpleNamespace(),
)
_stub("providers.runtime.llama_server", shutdown_llama_servers=lambda: None)
_stub("providers.llama_manager", LlamaCppModelManager=object)
_stub(
	"service.error_reporter",
	ErrorContext=lambda **kwargs: kwargs,
	error_reporter=SimpleNamespace(report=lambda *_args, **_kwargs: None),
)
_stub("service.llm", LLMService=object)
_stub(
	"service.provider_readiness",
	ProviderReadinessService=lambda: SimpleNamespace(),
	get_provider_display_name=str,
)
_stub("config.settings", get_provider=lambda: "none", get_model_name=lambda: "", is_progress_enabled=lambda: True)
_stub(
	"config.state",
	subscribe_litert_server_config_change=lambda _callback: None,
	subscribe_llama_server_config_change=lambda _callback: None,
)
nvda_ui = _stub("ui.nvda_ui", queue=lambda *_args: None, message=lambda *_args: None)
_stub("ui.session_state", build_provider_status_message=lambda *_args: "")
_stub("use_case.engine", UseCaseEngine=object)
_stub(
	"use_case.types",
	ATTACH_FOCUSED_IMAGE_TO_CHAT="attach-focused",
	OPEN_CHAT="open-chat",
	OPEN_CHAT_WITH_PAGE_CONTENT="open-page-chat",
	OPEN_CHAT_WITH_SCREENSHOT="open-screenshot-chat",
	UseCaseId=str,
)
background = load_module(
	f"{NAMESPACE}.plugin.background",
	ADDON_ROOT / "plugin" / "background.py",
)


def test_one_shot_preparation_feedback_obeys_output_mode(monkeypatch) -> None:
	settings = sys.modules[f"{NAMESPACE}.config.settings"]
	spoken = []
	monkeypatch.setattr(background.nvda_ui, "message", spoken.append)
	monkeypatch.setattr(background, "ensure_provider_server_ready", lambda on_progress: on_progress("Starting local AI server…"))
	runner = background.BackgroundTaskRunner(object(), SimpleNamespace(execute=lambda *_args, **_kwargs: None), lambda _event: None)
	monkeypatch.setattr(runner, "_start_worker", lambda **kwargs: kwargs["target"]())
	monkeypatch.setattr(runner, "_queue_delivery", lambda _token, callback, *args: callback(*args))
	for mode in ("display_only", "speak_only", "speak_then_display"):
		monkeypatch.setattr(settings, "get_one_shot_output_mode", lambda: mode, raising=False)
		monkeypatch.setattr(settings, "is_progress_enabled", lambda: True, raising=False)
		spoken.clear()
		runner.run_use_case_in_background("summary", "Summary", lambda _result: None)
		assert spoken == ([] if mode == "display_only" else ["Starting local AI server…"])
	monkeypatch.setattr(settings, "get_one_shot_output_mode", lambda: "speak_only", raising=False)
	monkeypatch.setattr(settings, "is_progress_enabled", lambda: False, raising=False)
	spoken.clear()
	runner.run_use_case_in_background("summary", "Summary", lambda _result: None)
	assert spoken == []


def test_model_preload_only_announces_when_progress_occurs(monkeypatch) -> None:
	settings = sys.modules[f"{NAMESPACE}.config.settings"]
	monkeypatch.setattr(settings, "is_progress_enabled", lambda: True, raising=False)
	spoken = []
	monkeypatch.setattr(background.nvda_ui, "message", spoken.append)
	readiness = SimpleNamespace(provider="openai", can_infer=True, is_ready=True)

	def run_preload(progress_message=None, *, progress_enabled=True):
		spoken.clear()
		monkeypatch.setattr(settings, "is_progress_enabled", lambda: progress_enabled, raising=False)
		def ensure_model_available(on_progress=None):
			if progress_message and on_progress:
				on_progress(progress_message)
			return "model-1"
		runner = background.BackgroundTaskRunner(
			SimpleNamespace(ensure_model_available=ensure_model_available),
			SimpleNamespace(execute=lambda *_args, **_kwargs: None),
			lambda _event: None,
			readiness_service=SimpleNamespace(evaluate_active=lambda: readiness),
		)
		monkeypatch.setattr(runner, "_start_worker", lambda **kwargs: kwargs["target"]())
		monkeypatch.setattr(runner, "_queue_delivery", lambda _token, callback, *args: callback(*args))
		runner.start_model_preload()
		return list(spoken)

	assert run_preload() == []
	assert run_preload("Downloading model…") == ["Downloading model…", "openai model model-1 is ready."]
	assert run_preload("Downloading model…", progress_enabled=False) == []


def test_queued_preparation_notice_is_discarded_after_readiness_finishes(monkeypatch) -> None:
	queued, spoken = [], []
	monkeypatch.setattr(background.nvda_ui, "message", spoken.append)
	monkeypatch.setattr(background, "ensure_provider_server_ready", lambda on_progress: on_progress("Still preparing local AI. Please wait."))
	runner = background.BackgroundTaskRunner(object(), SimpleNamespace(execute=lambda *_args, **_kwargs: None), lambda _event: None)
	monkeypatch.setattr(runner, "_start_worker", lambda **kwargs: kwargs["target"]())
	monkeypatch.setattr(runner, "_queue_delivery", lambda _token, callback, *args: queued.append(lambda: callback(*args)))
	runner.run_use_case_in_background("summary", "Summary", lambda _result: None)
	for deliver in queued:
		deliver()
	assert spoken == []


class _BlockingEngine:
	def __init__(self) -> None:
		self.started = threading.Event()
		self.release = threading.Event()
		self.calls = 0

	def execute(self, _use_case_id, progress=None):
		self.calls += 1
		self.started.set()
		assert self.release.wait(timeout=2)
		return SimpleNamespace(message="done")


def _runner(engine: _BlockingEngine):
	return background.BackgroundTaskRunner(
		llm_service=SimpleNamespace(),
		use_case_engine=engine,
		progress_handler=lambda _event: None,
		readiness_service=SimpleNamespace(),
	)


def test_close_suppresses_late_result_delivery(monkeypatch) -> None:
	engine = _BlockingEngine()
	runner = _runner(engine)
	queued: list[tuple[object, ...]] = []
	monkeypatch.setattr(background.nvda_ui, "queue", lambda *args: queued.append(args))

	runner.run_use_case_in_background(background.OPEN_CHAT, "Chat", lambda _result: None)
	assert engine.started.wait(timeout=2)
	runner.close()
	engine.release.set()

	for _ in range(100):
		with runner._threads_lock:
			if not runner._threads:
				break
		time.sleep(0.01)
	assert queued == []


def test_close_rejects_new_background_work() -> None:
	engine = _BlockingEngine()
	runner = _runner(engine)
	runner.close()

	runner.run_use_case_in_background(background.OPEN_CHAT, "Chat", lambda _result: None)

	assert engine.calls == 0
	with runner._threads_lock:
		assert not runner._threads


def test_preload_readiness_failure_is_reported_without_unbound_state(monkeypatch) -> None:
	reported: list[BaseException] = []
	monkeypatch.setattr(
		background,
		"error_reporter",
		SimpleNamespace(report=lambda error, *_args, **_kwargs: reported.append(error)),
	)
	engine = _BlockingEngine()
	runner = background.BackgroundTaskRunner(
		llm_service=SimpleNamespace(),
		use_case_engine=engine,
		progress_handler=lambda _event: None,
		readiness_service=SimpleNamespace(
			evaluate_active=lambda: (_ for _ in ()).throw(RuntimeError("readiness failed"))
		),
	)

	runner.start_model_preload()
	for _ in range(100):
		with runner._threads_lock:
			if not runner._threads:
				break
		time.sleep(0.01)

	assert len(reported) == 1
	assert str(reported[0]) == "readiness failed"


def test_idle_lazy_runtime_is_not_preloaded_or_announced_ready(monkeypatch) -> None:
	calls = []
	runner = background.BackgroundTaskRunner(
		llm_service=SimpleNamespace(ensure_model_available=lambda **_kwargs: calls.append("preload")),
		use_case_engine=_BlockingEngine(), progress_handler=lambda _event: None,
		readiness_service=SimpleNamespace(evaluate_active=lambda: SimpleNamespace(
			provider="litert-lm", can_infer=True, is_ready=False,
		)),
	)
	monkeypatch.setattr(runner, "_start_worker", lambda *, target, **_kwargs: target())
	monkeypatch.setattr(runner, "_queue_delivery", lambda *_args: calls.append("announcement"))
	runner.start_model_preload()
	assert calls == []
	runner.close()


def test_application_terminate_closes_background_runner_first() -> None:
	application_path = ADDON_ROOT / "plugin" / "application.py"
	tree = ast.parse(application_path.read_text(encoding="utf-8"))
	application = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AIAssistantApplication")
	terminate = next(node for node in application.body if isinstance(node, ast.FunctionDef) and node.name == "terminate")
	calls = [
		ast.unparse(node.func)
		for node in ast.walk(terminate)
		if isinstance(node, ast.Call)
	]
	assert "self.background.close" in calls
	assert calls.index("self.background.close") < calls.index("self._services.provider.close")


def test_application_terminate_has_no_runtime_shutdown_threads() -> None:
	"""Verify AIAssistantApplication.terminate does not spawn unmanaged daemon threads."""
	application_path = ADDON_ROOT / "plugin" / "application.py"
	tree = ast.parse(application_path.read_text(encoding="utf-8"))
	application = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AIAssistantApplication")
	terminate = next(node for node in application.body if isinstance(node, ast.FunctionDef) and node.name == "terminate")
	thread_names = [
		keyword.value.value
		for node in ast.walk(terminate)
		if isinstance(node, ast.Call) and ast.unparse(node.func) == "threading.Thread"
		for keyword in node.keywords
		if keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
	]
	assert "LiteRTServerShutdown" not in thread_names
	assert "LlamaServerShutdown" not in thread_names


def test_application_initialization_schedules_active_local_provider_start() -> None:
	application_path = ADDON_ROOT / "plugin" / "application.py"
	tree = ast.parse(application_path.read_text(encoding="utf-8"))
	application = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AIAssistantApplication")
	initializer = next(node for node in application.body if isinstance(node, ast.FunctionDef) and node.name == "__init__")
	calls = [
		ast.unparse(node.func)
		for node in ast.walk(initializer)
		if isinstance(node, ast.Call)
	]
	assert "self._auto_start_active_local_provider" in calls


def test_stale_healthy_litert_runtime_is_replaced_before_use(monkeypatch) -> None:
	events: list[str] = []

	class Supervisor:
		is_running = True
		is_adopted = False
		is_installed = True
		base_url = "http://127.0.0.1:9379"

		def is_healthy(self) -> bool:
			return True

		def matches_current_configuration(self) -> bool:
			return False

		def stop(self) -> None:
			events.append("stop-stale")
			self.is_running = False

		def start(self, *, on_progress=None) -> None:
			del on_progress
			events.append("start-current")
			self.is_running = True

		def wait_until_ready(self, **_kwargs) -> bool:
			events.append("ready")
			return True

	supervisor = Supervisor()
	monkeypatch.setattr(background, "get_provider", lambda: "litert-lm")
	monkeypatch.setattr(background, "get_litert_supervisor", lambda: supervisor)
	monkeypatch.setattr(
		background,
		"_ensure_model_imported",
		lambda _supervisor, on_progress=None: events.append("model"),
	)

	background.ensure_litert_server_ready()

	assert events == ["stop-stale", "start-current", "ready", "model"]

def _wait_for_workers(runner):
	for _ in range(200):
		with runner._threads_lock:
			if not runner._threads:
				return
		time.sleep(0.005)
	raise AssertionError('worker did not finish')


def test_stop_cancels_inference_during_readiness_and_skips_engine(monkeypatch):
	entered, release = threading.Event(), threading.Event()
	def ready(on_progress=None):
		entered.set()
		assert release.wait(2)
	monkeypatch.setattr(background, 'ensure_provider_server_ready', ready)
	engine = _BlockingEngine()
	runner = _runner(engine)
	runner.run_use_case_in_background('summary', 'Summary', lambda result: None)
	assert entered.wait(2)
	assert runner.cancel_active_requests() == 1
	release.set()
	_wait_for_workers(runner)
	assert engine.calls == 0


def test_stop_suppresses_result_already_queued_to_nvda(monkeypatch):
	queued, rendered = [], []
	monkeypatch.setattr(background.nvda_ui, 'queue', lambda *args: queued.append(args))
	engine = _BlockingEngine()
	engine.release.set()
	runner = _runner(engine)
	runner.run_use_case_in_background(background.OPEN_CHAT, 'Chat', rendered.append)
	_wait_for_workers(runner)
	assert queued
	assert runner.cancel_active_requests() == 1
	for callback, *args in queued:
		callback(*args)
	assert rendered == []


def test_close_cancels_request_scoped_token_and_suppresses_late_error(monkeypatch):
	entered, release = threading.Event(), threading.Event()
	seen, errors = [], []
	def execute(use_case_id, progress=None):
		from importlib import import_module
		api = import_module(f'{NAMESPACE}.core.cancellation')
		seen.append(api.current_cancellation_token())
		entered.set()
		assert release.wait(2)
		raise RuntimeError('late transport error')
	monkeypatch.setattr(background.error_reporter, 'report', lambda *a, **k: errors.append(a))
	runner = _runner(SimpleNamespace(execute=execute))
	runner.run_use_case_in_background(background.OPEN_CHAT, 'Chat', lambda result: None)
	assert entered.wait(2)
	runner.close()
	assert seen[0].cancelled
	release.set()
	_wait_for_workers(runner)
	assert errors == []
