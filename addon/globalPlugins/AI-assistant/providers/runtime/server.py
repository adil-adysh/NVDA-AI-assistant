# -*- coding: utf-8 -*-
"""LiteRT-LM server process supervisor.

Manages the lifecycle of a ``litert-lm serve`` process that exposes an
OpenAI-compatible HTTP API on localhost.  The server runs inside a
self-contained Python 3.13 embeddable runtime that is downloaded
on demand — users do not need Python installed separately.

Usage::

    supervisor = LiteRTServerSupervisor()
    supervisor.install("0.15.0")
    supervisor.start()
    supervisor.wait_until_ready()
    # ... use the provider at http://127.0.0.1:9379 ...
    supervisor.stop()
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import types
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import RuntimeConfig
from ...core.runtime_selection import runtime_launch
from .download import DownloadCancelledError, RuntimeDownloadService
from .paths import get_runtime_path
from ..interfaces import LLMProviderError
from ..endpoints import EndpointConfigurationError, resolve_litert_endpoint
from ...core.litert_contract import DEFAULT_LITERT_VERSION, validate_litert_artifact
from ...core.cancellation import RequestCancelled, cancellation_event_scope
from ...core.translation import _
from ...core.readiness_progress import run_with_readiness_progress

_CONFIG_WRITE_LOCK = threading.Lock()

if TYPE_CHECKING:
	from collections.abc import Callable, Mapping

log = logging.getLogger(__name__)

DEFAULT_LITERT_PORT = 9379
DEFAULT_LITERT_HOST = "127.0.0.1"

SERVER_READY_POLL_INTERVAL = 0.5  # seconds

# GitHub release URL template for the self-contained runtime ZIP.
_RUNTIME_DOWNLOAD_BASE = (
	"https://github.com/adil-adysh/NVDA-AI-assistant/releases/download/"
	"litert-runtime-v{version}/litert-lm-{version}-windows-x64-runtime.zip"
)

_supervisor: LiteRTServerSupervisor | None = None


def _default_litert_dir() -> Path:
	"""Return the add-on-owned LiteRT-LM registry directory.

	LiteRT-LM's CLI defaults to ``%USERPROFILE%/.litert-lm``.  That is a
	process-global location and can be shared with another installation or
	CLI version, so the add-on must give both import and serve the same
	private registry instead.
	"""
	appdata = os.getenv("APPDATA")
	base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
	return base / "nvda" / "AIAssistant" / "litert-lm"


def _status_dict_to_namespace(data: dict[str, Any]) -> types.SimpleNamespace:
	return types.SimpleNamespace(
		state=str(data.get("state", "stopped")),
		is_ready=bool(data.get("is_ready", False)),
		is_running=bool(data.get("is_running", False)),
		is_adopted=bool(data.get("is_adopted", False)),
		pid=data.get("pid"),
		generation=int(data.get("generation", 0)),
		error_code=data.get("error_code"),
		error_message=data.get("error_message"),
		startup_identity=data.get("startup_identity"),
		running_model=data.get("running_model"),
		base_url=str(data.get("base_url", "")),
	)


def _idle_runtime_status(host: str, port: int) -> types.SimpleNamespace:
	url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
	return types.SimpleNamespace(
		state="stopped",
		is_ready=False,
		is_running=False,
		is_adopted=False,
		pid=None,
		generation=0,
		error_message=None,
		startup_identity=None,
		running_model=None,
		base_url=f"http://{url_host}:{port}",
	)


def get_litert_supervisor(worker_client: Any | None = None) -> LiteRTServerSupervisor:
	"""Return the module-level singleton or client-configured :class:`LiteRTServerSupervisor`."""
	global _supervisor  # pylint: disable=global-statement
	if worker_client is not None:
		return LiteRTServerSupervisor(worker_client=worker_client)
	if _supervisor is None:
		_supervisor = LiteRTServerSupervisor()
	return _supervisor



def _subprocess_flags() -> int:
	"""Return ``creationflags`` that suppress the console window on Windows.

	Without this flag, every ``subprocess.Popen`` or ``subprocess.run``
	call that launches the bundled Python runtime flashes a command-prompt
	window on screen.  ``CREATE_NO_WINDOW`` (0x08000000) tells Windows to
	run the process without a console.
	"""
	if sys.platform == "win32":
		return subprocess.CREATE_NO_WINDOW  # 0x08000000
	return 0


def _resolve_litert_python(python_exe: Path) -> Path:
	"""Verify *python_exe* exists or raise :exc:`LiteRTServerError`."""
	if not python_exe.is_file():
		raise LiteRTServerError(
			_("LiteRT runtime is not installed. Call install() first or download it from the settings panel.")
		)
	return python_exe


def _build_serve_args(host: str, port: int) -> list[str]:
	"""Build the CLI argument list for ``litert-lm serve``."""
	return ["serve", "--host", host, "--port", str(port)]


def _build_import_args(model_path: str | Path, model_id: str) -> list[str]:
	"""Build the CLI argument list for ``litert-lm import``."""
	return ["import", str(model_path), model_id]


def _build_huggingface_import_args(
	repository: str,
	artifact: str,
	model_id: str,
	token: str | None = None,
) -> list[str]:
	"""Build LiteRT-LM's native Hugging Face import command."""
	args = ["import", "--from-huggingface-repo", repository, artifact, model_id]
	if token:
		args.extend(["--huggingface-token", token])
	return args


def _build_delete_args(model_id: str) -> list[str]:
	"""Build the CLI argument list for ``litert-lm delete``."""
	return ["delete", model_id]


def _build_rename_args(old_id: str, new_id: str) -> list[str]:
	"""Build the CLI argument list for ``litert-lm rename``."""
	return ["rename", old_id, new_id]


def _validate_model_id(model_id: str) -> str:
	"""Validate an ID before passing it to LiteRT-LM or using it as a path."""
	value = str(model_id or "").strip()
	if (
		not value
		or any(ord(char) < 0x20 for char in value)
		or "\\" in value
		or any(part in {"", ".", ".."} for part in value.split("/"))
	):
		raise LiteRTServerError(_('Invalid LiteRT-LM model ID: {model_id!r}').format(model_id=model_id))
	return value


def _validate_huggingface_artifact(artifact: str) -> str:
	"""Reject artifact paths that could escape the resolver's repository root."""
	value = str(artifact or "").strip()
	if (
		not value
		or "\\" in value
		or "\x00" in value
		or value.startswith("/")
		or any(part in {"", ".", ".."} for part in value.split("/"))
	):
		raise LiteRTServerError(_('Invalid Hugging Face artifact: {artifact!r}').format(artifact=artifact))
	return value


def build_server_config(
	default_num_ctx: int,
	pinned_models: Mapping[str, Any],
	*,
	backend: str = "",
	model_backends: Mapping[str, str] | None = None,
	cache: str = "",
	cpu_thread_count: int = 0,
) -> dict[str, Any]:
	"""Build the ``config.json`` payload for the LiteRT-LM server engine.

	Maps the add-on's context-window setting (``num_ctx``) onto
	litert-lm's ``max_num_tokens`` — the engine's combined input+output
	KV-cache budget.  ``max_num_tokens`` is fixed when the engine is
	first initialized and has no ``serve`` CLI flag, so it belongs in
	the server config rather than the request body (litert-lm ignores
	``num_ctx`` on the wire).  The add-on's global ``num_ctx`` becomes
	``default``; per-model pins that differ from the global value
	become per-model overrides, mirroring ``resolve_model_sampling``.

	Optional server engine knobs (``backend``, ``cache``,
	``cpu_thread_count``) ride along in the ``default`` section; empty
	or zero values are omitted so litert-lm uses its own defaults.

	Per-model sampling pins and fixed catalog backends are written into
	the ``models.<id>`` section, matching litert-lm's per-model
	``ModelConfig`` keys. litert-lm resolves per-model config at request
	time for whichever model a chat request targets, so settings for
	non-active models must be present too. Values are validated
	against litert-lm's schema bounds (temperature >= 0, top_p in
	[0, 1], top_k >= 1) so an out-of-range pin can never crash
	``serve`` at startup; ``max_tokens`` and ``repeat_penalty`` have no
	litert-lm config key. Send the output limit as max_completion_tokens.

	Args:
	    default_num_ctx: The global context window size.
	    pinned_models: Mapping of server registration model ID to its
	        explicit pinned sampling config (fields that are ``None``
	        are not pinned and are skipped).
	    backend: ``'cpu'``, ``'gpu'`` or ``'npu'`` compute backend, or ``''``
	        to let litert-lm decide.
	    model_backends: Fixed catalog artifact backends keyed by the exact
	        registered model ID. Multi-backend artifacts are omitted so the
	        global backend remains user-selectable for those models.
	    cache: ``'disk'``, ``'memory'`` or ``'no'`` cache policy, or
	        ``''`` to let litert-lm decide.
	    cpu_thread_count: CPU thread count, or ``0`` to let litert-lm
	        decide.

	Returns:
	    The config dict to write to ``LITERT_LM_DIR/config.json``.
	    Empty when there is nothing meaningful to configure.
	"""
	config: dict[str, Any] = {}
	default_cfg: dict[str, Any] = {}
	if default_num_ctx:
		default_cfg["max_num_tokens"] = default_num_ctx
	if backend:
		default_cfg["backend"] = backend
	if cache:
		default_cfg["cache"] = cache
	if cpu_thread_count and cpu_thread_count >= 1:
		default_cfg["cpu_thread_count"] = cpu_thread_count
	if default_cfg:
		config["default"] = default_cfg
	models_cfg: dict[str, Any] = {}
	for model_id, sampling in pinned_models.items():
		model_cfg: dict[str, Any] = {}
		if (
			sampling.num_ctx is not None
			and sampling.num_ctx >= 1
			and sampling.num_ctx != default_num_ctx
		):
			model_cfg["max_num_tokens"] = sampling.num_ctx
		if sampling.temperature is not None and sampling.temperature >= 0.0:
			model_cfg["temperature"] = sampling.temperature
		if sampling.top_p is not None and 0.0 <= sampling.top_p <= 1.0:
			model_cfg["top_p"] = sampling.top_p
		if sampling.top_k is not None and sampling.top_k >= 1:
			model_cfg["top_k"] = sampling.top_k
		if model_cfg:
			models_cfg[model_id] = model_cfg
	for model_id, model_backend in (model_backends or {}).items():
		if model_backend not in {"cpu", "gpu", "npu"}:
			continue
		models_cfg.setdefault(model_id, {})["backend"] = model_backend
	if models_cfg:
		config["models"] = models_cfg
	return config


def _current_server_config() -> dict[str, Any]:
	"""Return an empty low-level fallback when no app port is configured.

	Production code injects the application-owned provider at the
	composition root.  Keeping this fallback empty prevents a standalone
	provider-runtime import from reaching into config storage.
	"""
	return {}


def _run_litert_cli(
	python_exe: Path,
	args: list[str],
	*,
	env: dict[str, str],
	timeout: float | None = None,
	capture: bool = False,
) -> subprocess.Popen[str] | subprocess.CompletedProcess[str]:
	"""Launch a ``litert-lm`` CLI command via the bundled Python runtime.

	Args:
	    python_exe: Path to the bundled ``python.exe``.
	    args: CLI subcommand and arguments (e.g. ``["serve", "--host", ...]``).
	    env: Full environment dict (must include ``LITERT_LM_DIR``).
	    timeout: If set, uses ``subprocess.run`` with a deadline.
	        If ``None``, spawns a long-running ``subprocess.Popen``.
	    capture: When ``True`` (used with *timeout*), capture stdout/stderr.
	        When ``False``, discard output via ``DEVNULL``.

	Returns:
	    A ``Popen`` instance for long-running commands or a
	    ``CompletedProcess`` for finite commands.
	"""

	raise LiteRTServerError(_("LiteRT CLI operations must run in the local AI worker."))


_real_run_litert_cli = _run_litert_cli


class LiteRTServerError(LLMProviderError):
	"""Raised when the LiteRT-LM server cannot be started or is unhealthy."""


class _InvalidInstalledRuntime(LiteRTServerError):
	"""The cached managed package needs to be downloaded again."""


class LiteRTServerSupervisor:
	"""Manages the lifecycle of a ``litert-lm serve`` process.

	The server runs inside a self-contained Python 3.13 runtime that is
	downloaded on first use.  No system Python installation is required.
	"""

	def __init__(
		self,
		*,
		port: int = DEFAULT_LITERT_PORT,
		host: str = DEFAULT_LITERT_HOST,
		version: str = DEFAULT_LITERT_VERSION,
		config_provider: Callable[[], Mapping[str, Any]] | None = None,
		endpoint_provider: Callable[[], str] | None = None,
		worker_client: Any | None = None,
		native_supervisor: Any | None = None,
	) -> None:
		self._port = port
		self._host = host
		self._version = version
		# Runtime code depends on these ports rather than importing the
		# application settings module. The composition root wires them in.
		self._config_provider = config_provider
		self._endpoint_provider = endpoint_provider
		self._worker_client = worker_client
		self._native_supervisor = native_supervisor
		self._native: Any | None = None
		self._metadata_lock = threading.Lock()
		self._artifact_metadata: dict[str, tuple[Path, tuple[int, int, int, int], int | None]] = {}
		self._test_shim: Any | None = None
		self._download_service = RuntimeDownloadService(
			url_builder=self._build_download_url,
		)

	def _get_worker_client(self, *, start: bool = False) -> Any | None:
		if self._worker_client is not None:
			try:
				conn = getattr(self._worker_client, "is_connected", False)
				is_connected = conn() if callable(conn) else bool(conn)
				if is_connected:
					return self._worker_client
			except RequestCancelled:
				raise
			except Exception:
				pass
			return None
		try:
			from ...plugin.worker_supervisor import ensure_worker_client, get_worker_client

			client = ensure_worker_client() if start else get_worker_client()
			if client is not None:
				conn = getattr(client, "is_connected", False)
				is_connected = conn() if callable(conn) else bool(conn)
				if is_connected:
					return client
		except RequestCancelled:
			raise
		except Exception as exc:
			if start:
				raise LiteRTServerError(_("Could not start local AI worker: {details}").format(details=exc)) from exc
			log.debug("Passive worker lookup failed", exc_info=True)
		return None

	def _get_native(self) -> Any:
		if self._native_supervisor is not None:
			return self._native_supervisor
		return None

	def status(self, *, refresh: bool = False) -> Any:
		"""Return an immutable snapshot of supervisor status (non-blocking)."""
		native = self._get_native()
		if native is not None:
			return native.status()
		client = self._get_worker_client()
		if client is not None:
			if not refresh and threading.current_thread() is threading.main_thread() and callable(getattr(type(client), "get_runtime_status_snapshot", None)):
				snapshot = client.get_runtime_status_snapshot("litert")
				if snapshot:
					return _status_dict_to_namespace(snapshot)
				host, port = self._effective_host_port(strict=False)
				return _idle_runtime_status(host, port)

			try:
				resp = client.send_command(
					{"type": "litert_get_status", "command": "litert_get_status"},
					timeout=5.0,
				)
				if resp.get("status"):
					return _status_dict_to_namespace(resp["status"])
				if resp.get("success") is False or resp.get("type") == "error":
					host, port = self._effective_host_port(strict=False)
					url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
					err_code = resp.get("error_code")
					err_msg = resp.get("error_message") or err_code
					return types.SimpleNamespace(
						state="failed",
						is_ready=False,
						is_running=False,
						is_adopted=False,
						pid=None,
						generation=int(resp.get("generation", 0)),
						error_code=err_code,
						error_message=err_msg,
						startup_identity=None,
						running_model=None,
						base_url=f"http://{url_host}:{port}",
					)
			except RequestCancelled:
				raise
			except Exception as exc:
				log.debug("Worker litert_get_status query failed: %s", exc)
		host, port = self._effective_host_port(strict=False)
		return _idle_runtime_status(host, port)


	# ------------------------------------------------------------------
	# public API
	# ------------------------------------------------------------------

	def configure(
		self,
		*,
		config_provider: Callable[[], Mapping[str, Any]] | None = None,
		endpoint_provider: Callable[[], str] | None = None,
	) -> None:
		"""Inject application-owned configuration ports before startup."""
		if self.is_running or self.is_adopted:
			raise LiteRTServerError(_("Cannot reconfigure a running LiteRT server"))
		if config_provider is not None:
			self._config_provider = config_provider
		if endpoint_provider is not None:
			self._endpoint_provider = endpoint_provider

	@property
	def base_url(self) -> str:
		"""The base URL clients should use to reach the server."""
		host, port = self._effective_host_port()
		url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
		return f"http://{url_host}:{port}"

	@property
	def is_installed(self) -> bool:
		"""True when the self-contained runtime has been downloaded and extracted."""
		return self._server_python().is_file()

	@property
	def target_version(self) -> str:
		"""Target LiteRT-LM runtime version managed by this add-on."""
		return self._version

	@property
	def installed_previous_version(self) -> str | None:
		"""Return the newest older installed runtime version on disk, if any."""
		from ...core.runtime_upgrade import _previous_packages

		root = self._server_dir().parent
		candidates: list[tuple[tuple[int, ...], str]] = []
		for obsolete, candidate, retired in _previous_packages(root, self._version):
			if retired or candidate.name != obsolete:
				continue
			if not (candidate / "Scripts" / "python.exe").is_file() and not (candidate / "python.exe").is_file():
				continue
			candidates.append((tuple(map(int, obsolete.split("."))), obsolete))
		if not candidates:
			return None
		return max(candidates)[1]

	@property
	def upgrade_available(self) -> bool:
		"""True when an older add-on-managed LiteRT runtime can be upgraded."""
		if self.is_installed:
			return False
		return self._has_previous_runtime(installed_only=True)

	@property
	def cleanup_pending(self) -> bool:
		"""True when an installed replacement still has a recognized old package."""
		return self.is_installed and self._has_previous_runtime()

	def _has_previous_runtime(self, *, installed_only: bool = False) -> bool:
		from ...core.runtime_upgrade import has_previous_litert_runtime

		return has_previous_litert_runtime(self._server_dir().parent, self._version, installed_only=installed_only)

	@property
	def is_running(self) -> bool:
		"""True when the server process is alive."""
		return bool(self.status().is_running)

	@property
	def is_adopted(self) -> bool:
		"""True when a healthy server was adopted without a process handle."""
		return bool(self.status().is_adopted)

	def matches_current_configuration(self, *, status: Any | None = None) -> bool:
		"""Whether the owned live process matches all current startup inputs."""
		try:
			config = self._server_config_snapshot()
			host, port = self._effective_host_port()
			identity = self._configuration_identity(config, host, port)
			native = self._get_native()
			if native is not None:
				return native.matches_startup_configuration(identity)
			status = self.status() if status is None else status
			if not status.is_ready or status.is_adopted or not status.startup_identity:
				return False
			return json.loads(status.startup_identity) == json.loads(identity)
		except RequestCancelled:
			raise
		except (AttributeError, ValueError, LiteRTServerError):
			return False

	def install(self, on_progress=None, on_bytes_progress=None, cancel_event=None) -> Path:
		try:
			with cancellation_event_scope(cancel_event):
				return self._install(on_progress, on_bytes_progress, cancel_event)
		except RequestCancelled as exc:
			raise DownloadCancelledError(_("Runtime installation cancelled.")) from exc

	def _install(
		self,
		on_progress: Callable[[str], None] | None = None,
		on_bytes_progress: Callable[[int, int], None] | None = None,
		cancel_event: threading.Event | None = None,
	) -> Path:
		"""Download and extract the self-contained litert-lm runtime.

		The runtime includes Python 3.13 and litert-lm — no system
		Python or pip is needed.

		Args:
		    on_progress: Optional callback receiving status strings.
		    on_bytes_progress: Optional callback ``(downloaded_bytes, total_bytes)``
		        for byte-level progress during download.
		    cancel_event: Optional ``threading.Event``; when set the download
		        is cancelled and partial data is preserved.

		Returns the path to the runtime directory.

		Raises:
		    LiteRTServerError: If the download or extraction fails.
		"""
		server_dir = self._server_dir()
		python_exe = self._server_python()
		if cancel_event is not None and cancel_event.is_set():
			raise DownloadCancelledError(_("Runtime installation cancelled"))

		repair = False
		if python_exe.is_file():
			log.debug("LiteRT runtime already present at %s", server_dir)
			try:
				self._finalize_upgrade(on_progress)
			except _InvalidInstalledRuntime:
				repair = True
			else:
				return server_dir

		self._report(on_progress, _("Downloading LiteRT-LM runtime..."))

		try:
			self._download_service.download(
				runtime="litert-lm",
				version=self._version,
				platform="windows-x64",
				on_progress=on_progress,
				on_bytes_progress=on_bytes_progress,
				cancel_event=cancel_event,
				**({"recheck_cache": True} if repair else {}),
			)
		except DownloadCancelledError:
			raise
		except RequestCancelled:
			raise
		except Exception as exc:
			raise LiteRTServerError(_('Failed to download LiteRT-LM runtime {_version}: {exc}').format(_version=self._version, exc=exc)) from exc

		if not python_exe.is_file():
			raise LiteRTServerError(_('Runtime extracted but python.exe not found at {python_exe}').format(python_exe=python_exe))

		if cancel_event is not None and cancel_event.is_set():
			raise DownloadCancelledError(_("Runtime installation cancelled"))
		self._finalize_upgrade(on_progress)
		log.info("LiteRT runtime installed at %s", server_dir)
		return server_dir

	def _finalize_upgrade(self, on_progress=None) -> None:
		self._report(on_progress, _("Verifying LiteRT-LM runtime and removing previous packages..."))
		try:
			client = self._get_worker_client(start=True)
			if client is None:
				raise RuntimeError(_("The local AI worker is unavailable."))
			response = client.send_command({
				"type": "litert_finalize_upgrade", "command": "litert_finalize_upgrade",
				"version": self._version,
			}, timeout=120.0)
			if not response.get("success"):
				message = response.get("error_message") or _("Runtime upgrade failed.")
				if response.get("error_code") == "LITERT_PACKAGE_INVALID":
					raise _InvalidInstalledRuntime(_("Invalid LiteRT-LM package: {error}").format(error=message))
				raise RuntimeError(message)
			if response.get("pending"):
				log.warning("LiteRT-LM cleanup deferred for %s. %s",
					response["pending"], response.get("cleanup_diagnostics", []))
				self._report(on_progress, _("Cleanup of previous LiteRT-LM packages is still pending."))
		except (RequestCancelled, _InvalidInstalledRuntime):
			raise
		except Exception as exc:
			raise LiteRTServerError(_("Unable to finalize runtime upgrade: {error}").format(error=exc)) from exc

	@runtime_launch("litert-lm")
	def ensure_ready(
		self,
		timeout: float = 60.0,
		on_progress: Callable[[str], None] | None = None,
	) -> Any:
		"""Ensure the LiteRT-LM server is running and healthy."""
		native = self._get_native()
		if native is not None:
			config = self._server_config_snapshot()
			host, port = self._effective_host_port()
			startup_identity = self._configuration_identity(config, host, port)

			python_exe = _resolve_litert_python(self._server_python())
			self._litert_dir().mkdir(parents=True, exist_ok=True)
			self._write_server_config(config)

			serve_args = _build_serve_args(host, port)
			cmd_args = ["-m", "litert_lm_cli.main", *serve_args]
			env = self._process_environment()

			log.debug("Checking LiteRT-LM server readiness on port %s", port)
			try:
				status = run_with_readiness_progress(lambda: native.ensure_ready(
					str(python_exe),
					cmd_args,
					env,
					startup_identity,
					timeout_seconds=timeout,
				), on_progress, native.status)
				if status.is_ready:
					log.info("LiteRT server is ready at %s", self.base_url)
				return status
			except RequestCancelled:
				raise
			except RuntimeError as exc:
				raise LiteRTServerError(str(exc)) from exc

		client = self._get_worker_client(start=True)
		if client is None:
			raise LiteRTServerError(_("Worker process is not available"))

		config = self._server_config_snapshot()
		host, port = self._effective_host_port()
		log.debug("Checking LiteRT-LM server readiness on port %s", port)

		cmd = {
			"type": "litert_ensure_ready",
			"command": "litert_ensure_ready",
			**self._worker_runtime_paths(),
			"config": config,
			"timeout_seconds": timeout,
			"host": host,
			"port": port,
			"version": self._version,
		}
		cmd["report_readiness_progress"] = on_progress is not None
		resp = client.send_command(cmd, timeout=timeout + 5.0, **({"on_progress": on_progress} if on_progress else {}))
		if not resp.get("success", False) or resp.get("type") == "error":
			err_msg = resp.get("error_message") or "Failed to start LiteRT server"
			raise LiteRTServerError(err_msg)

		status_data = resp.get("status", {})
		status = _status_dict_to_namespace(status_data)
		if status.is_ready:
			log.info("LiteRT server is ready at %s", self.base_url)
		return status

	@runtime_launch("litert-lm")
	def start(
		self,
		*,
		on_progress: Callable[[str], None] | None = None,
	) -> None:
		"""Start the ``litert-lm serve`` process."""
		self.ensure_ready(on_progress=on_progress)

	@runtime_launch("litert-lm")
	def restart(
		self,
		on_progress: Callable[[str], None] | None = None,
		timeout: float = 60.0,
	) -> Any:
		"""Stop the server (if running) and start it again with fresh engine config."""
		native = self._get_native()
		if native is not None:
			config = self._server_config_snapshot()
			host, port = self._effective_host_port()
			startup_identity = self._configuration_identity(config, host, port)

			python_exe = _resolve_litert_python(self._server_python())
			self._litert_dir().mkdir(parents=True, exist_ok=True)
			self._write_server_config(config)

			serve_args = _build_serve_args(host, port)
			cmd_args = ["-m", "litert_lm_cli.main", *serve_args]
			env = self._process_environment()

			self._report(on_progress, _("Restarting LiteRT-LM server on port {port}...").format(port=port))
			try:
				return run_with_readiness_progress(lambda: native.restart(
					str(python_exe),
					cmd_args,
					env,
					startup_identity,
					timeout_seconds=timeout,
				), on_progress, native.status)
			except RequestCancelled:
				raise
			except RuntimeError as exc:
				raise LiteRTServerError(str(exc)) from exc

		client = self._get_worker_client(start=True)
		if client is None:
			raise LiteRTServerError(_("Worker process is not available"))

		config = self._server_config_snapshot()
		host, port = self._effective_host_port()
		self._report(on_progress, _("Restarting LiteRT-LM server on port {port}...").format(port=port))

		cmd = {
			"type": "litert_restart",
			"command": "litert_restart",
			**self._worker_runtime_paths(),
			"config": config,
			"timeout_seconds": timeout,
			"host": host,
			"port": port,
			"version": self._version,
		}
		cmd["report_readiness_progress"] = on_progress is not None
		resp = client.send_command(cmd, timeout=timeout + 5.0, **({"on_progress": on_progress} if on_progress else {}))
		if not resp.get("success", False) or resp.get("type") == "error":
			err_msg = resp.get("error_message") or "Failed to restart LiteRT server"
			raise LiteRTServerError(err_msg)

		return _status_dict_to_namespace(resp.get("status", {}))

	def stop(self, timeout: float = 10.0) -> Any:
		"""Stop the owned server through the native supervisor; leave adopted servers alone."""
		native = self._get_native()
		if native is not None:
			try:
				status = native.stop(timeout_seconds=timeout)
				log.info("LiteRT server stopped")
				return status
			except RequestCancelled:
				raise
			except RuntimeError as exc:
				raise LiteRTServerError(str(exc)) from exc

		client = self._get_worker_client()
		if client is None:
			host, port = self._effective_host_port()
			return _idle_runtime_status(host, port)

		cmd = {
			"type": "litert_stop",
			"command": "litert_stop",
			"timeout_seconds": timeout,
		}
		try:
			resp = client.send_command(cmd, timeout=timeout + 5.0)
			return _status_dict_to_namespace(resp.get("status", {}))
		except RequestCancelled:
			raise
		except Exception as exc:
			raise LiteRTServerError(str(exc)) from exc

	@runtime_launch("litert-lm")
	def adopt(self) -> Any:
		"""Acknowledge a server running on our host:port without a process handle."""
		native = self._get_native()
		if native is not None:
			try:
				status = native.adopt()
				log.info("LiteRT server adopted (no process handle) at %s", self.base_url)
				return status
			except RequestCancelled:
				raise
			except RuntimeError as exc:
				raise LiteRTServerError(str(exc)) from exc

		client = self._get_worker_client(start=True)
		if client is None:
			raise LiteRTServerError(_("Worker process is not available"))

		cmd = {"type": "litert_adopt", "command": "litert_adopt"}
		try:
			resp = client.send_command(cmd, timeout=5.0)
			return _status_dict_to_namespace(resp.get("status", {}))
		except RequestCancelled:
			raise
		except Exception as exc:
			raise LiteRTServerError(str(exc)) from exc

	def shutdown(self) -> None:
		"""Cleanly shutdown runtime during add-on termination."""
		native = self._get_native()
		if native is not None:
			try:
				native.shutdown()
			except RequestCancelled:
				raise
			except Exception:
				pass
		client = self._get_worker_client()
		if client is not None:
			try:
				client.send_command(
					{"type": "litert_stop", "command": "litert_stop", "timeout_seconds": 5.0},
					timeout=5.0,
				)
			except RequestCancelled:
				raise
			except Exception:
				pass


	def wait_until_ready(
		self,
		timeout: float = 60.0,
		on_progress: Callable[[str], None] | None = None,
	) -> bool:
		"""Wait until the server is running and ready."""
		status = self.status(refresh=True)
		if not status.is_running and not status.is_adopted:
			raise LiteRTServerError(_("LiteRT server process exited unexpectedly. Check the server logs for details."))
		if status.is_ready:
			return True
		status = self.ensure_ready(timeout=timeout, on_progress=on_progress)
		return bool(status.is_ready)

	def sync_config(self) -> None:
		"""Regenerate ``config.json`` from current settings without starting.

		Used by the config-change path when the server was adopted (no
		process handle) and therefore cannot be restarted to apply engine
		settings; the next ``start()`` then picks up the new configuration.
		"""
		self._write_server_config()

	def catalog_model_dir(self, model_id: str) -> Path | None:
		"""Return the on-disk catalog directory for *model_id*, if any.

		LiteRT-LM stores imported models under the directory supplied through
		``LITERT_LM_DIR``.  This is deliberately not the global user home.
		"""
		try:
			model_id = _validate_model_id(model_id)
		except LiteRTServerError:
			return None
		dir_name = model_id.replace("/", "--")
		return self._litert_dir() / "models" / dir_name

	@staticmethod
	def _artifact_stamp(path: Path) -> tuple[int, int, int, int]:
		info = path.stat()
		return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino

	def model_context_limit(self, model_id: str) -> int | None:
		"""Return the cached fixed context limit for the current artifact."""
		with self._metadata_lock:
			entry = self._artifact_metadata.get(model_id)
		if entry is None:
			return None
		path, stamp, limit = entry
		try:
			if self._artifact_stamp(path) == stamp:
				return limit
		except OSError:
			pass
		return None

	def inspect_model_context(self, model_id: str, *, model_path: Path | None = None) -> int | None:
		"""Refresh downloaded or registered artifact metadata through the private worker."""
		directory = self.catalog_model_dir(model_id)
		if directory is None:
			return None
		path = model_path if model_path is not None else directory / "model.litertlm"
		try:
			with self._metadata_lock:
				entry = self._artifact_metadata.get(model_id)
			if model_path is None and not path.is_file() and entry is not None:
				path = entry[0]
			stamp = self._artifact_stamp(path)
			if entry is not None and entry[:2] == (path, stamp):
				return entry[2]
			if not self.is_installed:
				return None
			client = self._get_worker_client(start=True)
			if client is None:
				return None
			response = client.send_command({
				"type": "litert_inspect_model", **self._worker_runtime_paths(),
				"model_path": str(path),
			}, timeout=20.0)
			metadata = response.get("metadata")
			if not response.get("success") or not isinstance(metadata, dict):
				log.debug("LiteRT-LM artifact inspection did not return metadata for %s", model_id)
				return None
			if self._artifact_stamp(path) != stamp:
				return None
			capacity = metadata.get("max_context_tokens")
			limit = capacity if metadata.get("dynamic_context") is False and type(capacity) is int and capacity > 0 else None
			with self._metadata_lock:
				self._artifact_metadata[model_id] = path, stamp, limit
			return limit
		except FileNotFoundError:
			return None
		except RequestCancelled:
			raise
		except Exception:
			log.debug("Could not inspect LiteRT-LM artifact for %s", model_id, exc_info=True)
			return None

	def _apply_model_context_limits(self, config: dict[str, Any]) -> None:
		with self._metadata_lock:
			model_ids = tuple(self._artifact_metadata)
		default_limit = config.get("default", {}).get("max_num_tokens")
		for model_id in model_ids:
			limit = self.model_context_limit(model_id)
			if limit is None:
				continue
			override = config.get("models", {}).get(model_id, {}).get("max_num_tokens", default_limit)
			if override is None or override > limit:
				config.setdefault("models", {}).setdefault(model_id, {})["max_num_tokens"] = limit

	def is_healthy(self, timeout: float = 5.0) -> bool:
		"""Check if the server is responding to health checks.

		Sends a GET to ``/v1/models`` — the lightest endpoint.
		Does NOT require ``is_running`` to be True so that the check
		still works after an NVDA restart when the process handle is lost.
		"""
		try:
			req = urllib.request.Request(
				f"{self.base_url}/v1/models",
				method="GET",
			)
			with urllib.request.urlopen(req, timeout=timeout) as resp:
				return resp.status == 200
		except RequestCancelled:
			raise
		except Exception:
			return False

	def list_server_models(self, *, strict: bool = False) -> set[str]:
		"""Return the set of model IDs currently registered with the server.

		Queries worker or /v1/models and extracts the id field from each entry.
		Returns an empty set if the server is not reachable.
		"""
		client = self._get_worker_client(start=True) if strict else self._get_worker_client()
		if strict and client is None:
			raise LiteRTServerError(_("The local AI worker is unavailable. Try refreshing models again."))
		if client is not None:
			try:
				resp = client.send_command(
					{"type": "litert_list_models", "command": "litert_list_models", **self._worker_runtime_paths()},
					timeout=5.0,
				)
				if resp.get("success", False) and "models" in resp:
					return set(resp["models"])
				if strict:
					raise LiteRTServerError(resp.get("error_message") or _("Unable to discover LiteRT-LM models."))
			except RequestCancelled:
				raise
			except Exception as exc:
				if strict:
					raise LiteRTServerError(str(exc)) from exc

		try:
			req = urllib.request.Request(
				f"{self.base_url}/v1/models",
				method="GET",
			)
			with urllib.request.urlopen(req, timeout=5.0) as resp:
				data = json.loads(resp.read().decode("utf-8"))
		except RequestCancelled:
			raise
		except Exception:
			return set()

		if not isinstance(data, dict):
			return set()
		model_list = data.get("data")
		if not isinstance(model_list, list):
			return set()
		return {str(m.get("id", "")).strip() for m in model_list if isinstance(m, dict) and m.get("id")}

	def import_model(
		self,
		model_path: str | Path,
		model_id: str,
		*,
		on_progress: Callable[[str], None] | None = None,
		delete_source: bool = True,
	) -> None:
		"""Import a local ``.litertlm`` file into the server's model catalog."""
		try:
			validate_litert_artifact(model_path, local=True)
		except ValueError as exc:
			raise LiteRTServerError(str(exc)) from exc
		model_path = Path(model_path)
		if not model_path.is_file():
			raise LiteRTServerError(_('Model file does not exist: {model_path}').format(model_path=model_path))
		model_id = _validate_model_id(model_id)


		client = self._get_worker_client(start=True)
		if client is None:
			raise LiteRTServerError(_("Worker process is not available"))

		self._report(
			on_progress,
			f"Registering model {model_id} with LiteRT-LM...",
		)
		cmd = {
			"type": "litert_import_model",
			"command": "litert_import_model",
			**self._worker_runtime_paths(),
			"model_path": str(model_path),
			"model_id": model_id,
			"delete_source": delete_source,
		}
		resp = client.send_command(cmd, timeout=130.0)
		if not resp.get("success", False) or resp.get("type") == "error":
			err_msg = resp.get("error_message") or f"Model import failed for {model_id}"
			raise LiteRTServerError(err_msg)

		self.inspect_model_context(model_id)
		if on_progress:
			on_progress(_("Model {model} registered.").format(model=model_id))

	def import_huggingface_model(
		self,
		repository: str,
		artifact: str,
		model_id: str,
		*,
		on_progress: Callable[[str], None] | None = None,
		huggingface_token: str | None = None,
	) -> None:
		"""Import a repository using LiteRT-LM's native resolver."""
		if (
			not repository
			or "/" not in repository
			or any(part in {"", ".", ".."} for part in repository.split("/"))
			or "\\" in repository
			or "\x00" in repository
		):
			raise LiteRTServerError(_("A repository and explicit LiteRT-LM artifact are required"))
		try:
			artifact = validate_litert_artifact(_validate_huggingface_artifact(artifact))
		except ValueError as exc:
			raise LiteRTServerError(str(exc)) from exc
		model_id = _validate_model_id(model_id)


		client = self._get_worker_client(start=True)
		if client is None:
			raise LiteRTServerError(_("Worker process is not available"))

		self._report(on_progress, _("Importing {artifact} from Hugging Face...").format(artifact=artifact))
		cmd = {
			"type": "litert_import_huggingface_model",
			"command": "litert_import_huggingface_model",
			**self._worker_runtime_paths(),
			"repository": repository,
			"artifact": artifact,
			"model_id": model_id,
			"token": huggingface_token,
		}
		resp = client.send_command(cmd, timeout=610.0)
		if not resp.get("success", False) or resp.get("type") == "error":
			err_msg = resp.get("error_message") or f"Hugging Face import failed for {repository}"
			raise LiteRTServerError(err_msg)

		self.inspect_model_context(model_id)
		if on_progress:
			on_progress(_("Model {model} registered.").format(model=model_id))

	def delete_model(self, model_id: str) -> None:
		"""Unregister *model_id* from the LiteRT-LM catalog."""
		model_id = _validate_model_id(model_id)


		client = self._get_worker_client(start=True)
		if client is None:
			raise LiteRTServerError(_("Worker process is not available"))

		log.debug("Unregistering model %s from LiteRT-LM catalog via worker", model_id)
		cmd = {
			"type": "litert_delete_model",
			"command": "litert_delete_model",
			**self._worker_runtime_paths(),
			"model_id": model_id,
		}
		resp = client.send_command(cmd, timeout=65.0)
		if not resp.get("success", False) or resp.get("type") == "error":
			err_msg = resp.get("error_message") or f"Model deletion failed for {model_id}"
			raise LiteRTServerError(err_msg)

		log.info("Model %s deleted from LiteRT-LM catalog", model_id)

	def rename_model(self, old_id: str, new_id: str) -> None:
		"""Rename a registered model via ``litert-lm rename`` CLI."""
		old_id = _validate_model_id(old_id)
		new_id = _validate_model_id(new_id)


		client = self._get_worker_client(start=True)
		if client is None:
			raise LiteRTServerError(_("Worker process is not available"))

		log.debug("Renaming model %s → %s via worker", old_id, new_id)
		cmd = {
			"type": "litert_rename_model",
			"command": "litert_rename_model",
			**self._worker_runtime_paths(),
			"old_id": old_id,
			"new_id": new_id,
		}
		resp = client.send_command(cmd, timeout=35.0)
		if not resp.get("success", False) or resp.get("type") == "error":
			err_msg = resp.get("error_message") or f"Model rename failed for {old_id} → {new_id}"
			raise LiteRTServerError(err_msg)

		log.info("Model renamed from %s to %s", old_id, new_id)


	# ------------------------------------------------------------------
	# internal helpers
	# ------------------------------------------------------------------

	def _effective_host_port(self, *, strict: bool = True) -> tuple[str, int]:
		if self._endpoint_provider is None:
			return self._host, self._port
		try:
			host, port, _ = resolve_litert_endpoint(self._endpoint_provider())
			return host, port
		except RequestCancelled:
			raise
		except EndpointConfigurationError as exc:
			if strict:
				raise LiteRTServerError(str(exc)) from exc
		except Exception:
			if strict:
				raise
			log.debug("Could not read LiteRT-LM endpoint settings", exc_info=True)
		return self._host, self._port

	def _worker_runtime_paths(self) -> dict[str, str]:
		"""Pass resolved installation and registry paths across the process boundary."""
		return {
			"python_exe": str(self._server_python()),
			"litert_dir": str(self._litert_dir()),
			"version": self._version,
		}

	def _server_dir(self) -> Path:
		"""Return the path to the self-contained runtime directory."""
		return get_runtime_path("litert-lm", self._version)

	def _server_python(self) -> Path:
		"""Return the path to the bundled Python executable."""
		return self._server_dir() / "python.exe"

	@staticmethod
	def _litert_dir() -> Path:
		return _default_litert_dir()

	@classmethod
	def _process_environment(cls) -> dict[str, str]:
		env = os.environ.copy()
		env["LITERT_LM_DIR"] = str(cls._litert_dir())
		return env

	def _server_config_snapshot(self) -> dict[str, Any]:
		raw = (
			dict(self._config_provider())
			if self._config_provider is not None
			else _current_server_config()
		)
		# Detach nested model/default mappings from mutable settings objects.
		# The same immutable value must drive both the fingerprint and file.
		snapshot = json.loads(json.dumps(raw))
		self._apply_model_context_limits(snapshot)
		return snapshot

	def _configuration_identity(
		self,
		config: Mapping[str, Any],
		host: str,
		port: int,
	) -> str:
		"""Return an immutable fingerprint of process/engine startup inputs."""
		return json.dumps(
			{
				"version": self._version,
				"python": os.path.normcase(str(self._server_python().resolve())),
				"host": host.casefold(),
				"port": port,
				"config": config,
			},
			sort_keys=True,
			separators=(",", ":"),
		)

	def _write_server_config(self, config: Mapping[str, Any] | None = None) -> None:
		"""Write ``config.json`` into ``LITERT_LM_DIR`` for the engine.

		litert-lm's ``serve`` binds engine parameters (``max_num_tokens``,
		``backend``, ...) when the engine is first initialized, and there
		is no serve CLI flag for them — they are read from ``config.json``.
		Writing it here, immediately before spawning the process, makes
		the add-on's settings take effect.  When the payload is empty any
		stale ``config.json`` is removed so a later start does not
		resurrect an outdated engine configuration.

		``config.json`` is a derived startup artifact: it is regenerated
		from the add-on settings whenever the server (re)starts.  The
		next readiness check picks up settings changes and restarts an
		add-on-owned server when its startup configuration differs.
		"""
		config = dict(config) if config is not None else self._server_config_snapshot()
		config_path = self._litert_dir() / "config.json"
		if not config:
			with _CONFIG_WRITE_LOCK:
				try:
					config_path.unlink(missing_ok=True)
				except OSError:
					log.debug("Could not remove stale LiteRT config.json", exc_info=True)
			return

		payload = json.dumps(config, indent=2) + "\n"
		with _CONFIG_WRITE_LOCK:
			config_path.parent.mkdir(parents=True, exist_ok=True)
			if config_path.exists():
				try:
					if config_path.read_text(encoding="utf-8") == payload:
						return
				except OSError:
					pass

			tmp_path = config_path.with_name(
				f".{config_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
			)
			for attempt in range(5):
				try:
					tmp_path.write_text(payload, encoding="utf-8")
					tmp_path.replace(config_path)
					break
				except OSError:
					if attempt == 4:
						raise
					time.sleep(0.02)
				finally:
					try:
						tmp_path.unlink(missing_ok=True)
					except OSError:
						pass

	@staticmethod
	def _build_download_url(config: RuntimeConfig) -> str:
		"""Build the GitHub Releases download URL for a runtime ZIP."""
		return _RUNTIME_DOWNLOAD_BASE.format(version=config.version)

	@staticmethod
	def _report(
		callback: Callable[[str], None] | None,
		message: str,
	) -> None:
		"""Invoke a progress callback if provided."""
		if callback is not None:
			try:
				callback(message)
			except RequestCancelled:
				raise
			except Exception:
				pass
