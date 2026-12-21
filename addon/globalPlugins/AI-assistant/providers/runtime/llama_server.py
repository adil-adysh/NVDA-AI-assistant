# -*- coding: utf-8 -*-
"""Managed ``llama-server`` runtime.

The application talks to llama.cpp through its OpenAI-compatible HTTP API.
This module owns process lifecycle and command construction so the rest of
the provider layer never needs to know how a GGUF model is launched.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from ..interfaces import LLMProviderError
from ...core.cancellation import RequestCancelled
from ...core.runtime_selection import runtime_launch
from ...core.translation import _
from ...core.readiness_progress import render_readiness_stage, run_with_readiness_progress

log = logging.getLogger(__name__)

DEFAULT_LLAMA_HOST = "127.0.0.1"
DEFAULT_LLAMA_PORT = 8080
DEFAULT_LLAMA_SERVER = "llama-server"
POLL_INTERVAL = 0.25


class LlamaServerError(LLMProviderError):
	"""Raised when llama-server cannot be launched or reached."""


def _creation_flags() -> int:
	return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def build_llama_server_args(
	model: str | None = None,
	*,
	host: str = DEFAULT_LLAMA_HOST,
	port: int = DEFAULT_LLAMA_PORT,
	models_preset: str | Path | None = None,
	alias: str | None = None,
	threads: int = 0,
	context: int = 0,
) -> list[str]:
	"""Build safe, provider-owned llama-server arguments.

	A model beginning with ``hf://`` is converted to llama.cpp's ``-hf``
	argument.  A local path uses ``-m``.  No shell is involved.
	"""
	model = str(model or "").strip()
	if not model and models_preset is None:
		raise LlamaServerError(_("A GGUF model or Hugging Face model reference is required"))
	args = ["--host", host, "--port", str(port)]
	if models_preset is not None:
		args.extend(["--models-preset", str(models_preset)])
	if models_preset is None:
		if model.startswith("hf://"):
			args.extend(["-hf", model[5:]])
		else:
			args.extend(["-m", model])
	if alias:
		args.extend(["--alias", alias])
	if threads >= 1:
		args.extend(["-t", str(threads)])
	if context >= 1:
		args.extend(["-c", str(context)])
	return args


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
		error_code=None,
		error_message=None,
		startup_identity=None,
		running_model=None,
		base_url=f"http://{url_host}:{port}",
	)


class LlamaServerSupervisor:
	"""Thread-safe lifecycle manager for one llama-server endpoint."""

	def __init__(
		self,
		*,
		executable: str | Path = DEFAULT_LLAMA_SERVER,
		host: str = DEFAULT_LLAMA_HOST,
		port: int = DEFAULT_LLAMA_PORT,
		process_factory: Callable[..., subprocess.Popen[str]] | None = None,
		native_supervisor: Any | None = None,
		worker_client: Any | None = None,
	) -> None:
		self.executable = str(executable)
		self.host = host
		self.port = port
		self._process_factory = process_factory
		self._native_supervisor = native_supervisor
		self._worker_client = worker_client
		self._test_shim: Any | None = None
		self._models_cache: tuple[dict[str, object], ...] | None = None
		self._models_cache_lock = threading.Lock()
		self.models_error: str | None = None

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
				raise LlamaServerError(_("Could not start local AI worker: {details}").format(details=exc)) from exc
			log.debug("Passive worker lookup failed", exc_info=True)
		return None

	def _get_native(self) -> Any:
		if self._native_supervisor is not None:
			return self._native_supervisor
		return None

	def pause_startup(self) -> int:
		native = self._get_native()
		if native is not None:
			return native.pause_startup()
		client = self._get_worker_client(start=True)
		if client is None:
			raise LlamaServerError(_("The local AI worker is unavailable."))
		response = client.send_command({"type": "llama_pause_startup"}, timeout=5.0)
		if not response.get("success") or not isinstance(response.get("token"), int):
			raise LlamaServerError(response.get("error_message") or _("Unable to fence llama.cpp startup."))
		return response["token"]

	def resume_startup(self, token: int) -> None:
		native = self._get_native()
		if native is not None:
			native.resume_startup(token)
			return
		client = self._get_worker_client()
		if client is None:
			raise LlamaServerError(_("The local AI worker is unavailable."))
		response = client.send_command({"type": "llama_resume_startup", "token": token}, timeout=5.0)
		if not response.get("success"):
			raise LlamaServerError(response.get("error_message") or _("Unable to release llama.cpp startup fence."))

	def status(self, *, refresh: bool = False, strict: bool = False) -> Any:
		"""Return an immutable snapshot of supervisor status (non-blocking)."""
		native = self._get_native()
		if native is not None:
			return native.status()
		client = self._get_worker_client(start=True) if strict else self._get_worker_client()
		if client is not None:
			if not strict and not refresh and threading.current_thread() is threading.main_thread() and callable(getattr(type(client), "get_runtime_status_snapshot", None)):
				snapshot = client.get_runtime_status_snapshot("llama")
				if snapshot:
					return _status_dict_to_namespace(snapshot)
				return _idle_runtime_status(self.host, self.port)

			try:
				resp = client.send_command(
					{"type": "llama_get_status", "command": "llama_get_status"},
					timeout=5.0,
				)
				if strict and (not resp.get("success") or not isinstance(resp.get("status"), dict) or "is_running" not in resp["status"]):
					raise LlamaServerError(resp.get("error_message") or _("Unable to verify llama.cpp runtime status."))
				if resp.get("status"):
					return _status_dict_to_namespace(resp["status"])
				if resp.get("success") is False or resp.get("type") == "error":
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
						base_url=self.base_url,
					)
			except RequestCancelled:
				raise
			except Exception as exc:
				if strict:
					raise LlamaServerError(_("Unable to verify llama.cpp runtime status: {error}").format(error=exc)) from exc
				log.debug("Worker llama_get_status query failed: %s", exc)
		if strict:
			raise LlamaServerError(_("The local AI worker is unavailable; runtime ownership could not be verified."))
		return _idle_runtime_status(self.host, self.port)

	@property
	def base_url(self) -> str:
		url_host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
		return f"http://{url_host}:{self.port}"

	@property
	def is_running(self) -> bool:
		return bool(self.status().is_running)

	@property
	def is_adopted(self) -> bool:
		return bool(self.status().is_adopted)

	@property
	def running_model(self) -> str | None:
		return self.status().running_model

	def matches_startup_configuration(
		self,
		model: str,
		*,
		model_id: str | None = None,
		models_preset: str | Path | None = None,
		threads: int = 0,
		context: int = 0,
	) -> bool:
		"""Whether the owned live process was created from these inputs."""
		startup_identity = self._build_startup_identity(
			model,
			model_id=model_id,
			models_preset=models_preset,
			threads=threads,
			context=context,
		)
		native = self._get_native()
		if native is not None:
			try:
				return native.matches_startup_configuration(startup_identity)
			except RequestCancelled:
				raise
			except Exception:
				return False
		status = self.status(refresh=True)
		alive = bool(status.is_running)
		return alive and getattr(status, "startup_identity", None) == startup_identity

	@runtime_launch("llama-cpp-server")
	def ensure_ready(
		self,
		model: str,
		*,
		model_id: str | None = None,
		models_preset: str | Path | None = None,
		threads: int = 0,
		context: int = 0,
		on_progress: Callable[[str], None] | None = None,
		timeout: float = 60.0,
	) -> Any:
		"""Ensure the llama-server is running and ready.

		Atomic startup and health check serialized in Rust with in-flight deduplication.
		"""
		startup_identity = self._build_startup_identity(
			model,
			model_id=model_id,
			models_preset=models_preset,
			threads=threads,
			context=context,
		)
		args = build_llama_server_args(
			model,
			host=self.host,
			port=self.port,
			models_preset=models_preset,
			alias=model_id if models_preset is None else None,
			threads=threads,
			context=context,
		)
		log.debug("Checking llama-server readiness for %s", model_id or model)
		started_at = time.monotonic()

		native = self._get_native()
		if native is not None:
			env = dict(os.environ)
			try:
				status = run_with_readiness_progress(lambda: native.ensure_ready(
					self.executable,
					args,
					env,
					startup_identity,
					running_model=model_id or model,
					timeout_seconds=timeout,
				), on_progress, native.status)
				with self._models_cache_lock:
					self._models_cache = None
				log.info(
					"llama-server ready at %s (model=%s state=%s adopted=%s elapsed_ms=%d)",
					self.base_url,
					model_id or model,
					getattr(status, "state", "unknown"),
					bool(getattr(status, "is_adopted", False)),
					int((time.monotonic() - started_at) * 1000),
				)
				return status
			except RequestCancelled:
				raise
			except RuntimeError as exc:
				raise LlamaServerError(
					_("Could not prepare llama-server: {details}").format(details=exc)
				) from exc

		client = self._get_worker_client(start=True)
		if client is None:
			raise LlamaServerError(_("Worker process is not available"))

		cmd = {
			"type": "llama_ensure_ready",
			"command": "llama_ensure_ready",
			"model": model,
			"model_id": model_id,
			"models_preset": str(models_preset) if models_preset is not None else None,
			"threads": threads,
			"context": context,
			"timeout_seconds": timeout,
			"host": self.host,
			"port": self.port,
			"executable": self.executable,
			"startup_identity": startup_identity,
		}
		cmd["report_readiness_progress"] = on_progress is not None
		resp = client.send_command(cmd, timeout=timeout + 5.0, **({"on_progress": on_progress} if on_progress else {}))
		if not resp.get("success", False) or resp.get("type") == "error":
			err_msg = resp.get("error_message") or "Failed to start llama-server"
			raise LlamaServerError(err_msg)

		with self._models_cache_lock:
			self._models_cache = None
		status = _status_dict_to_namespace(resp.get("status", {}))
		log.info(
			"llama-server ready at %s (model=%s state=%s adopted=%s elapsed_ms=%d)",
			self.base_url,
			model_id or model,
			getattr(status, "state", "unknown"),
			bool(getattr(status, "is_adopted", False)),
			int((time.monotonic() - started_at) * 1000),
		)
		return status

	@runtime_launch("llama-cpp-server")
	def restart(
		self,
		model: str,
		*,
		model_id: str | None = None,
		models_preset: str | Path | None = None,
		threads: int = 0,
		context: int = 0,
		on_progress: Callable[[str], None] | None = None,
		timeout: float = 60.0,
	) -> Any:
		"""Restart the llama-server with fresh configuration."""
		startup_identity = self._build_startup_identity(
			model,
			model_id=model_id,
			models_preset=models_preset,
			threads=threads,
			context=context,
		)
		args = build_llama_server_args(
			model,
			host=self.host,
			port=self.port,
			models_preset=models_preset,
			alias=model_id if models_preset is None else None,
			threads=threads,
			context=context,
		)
		if on_progress:
			on_progress(_("Restarting llama-server for {model}...").format(model=model_id or model))
		log.info("Restarting llama-server at %s (model=%s)", self.base_url, model_id or model)
		started_at = time.monotonic()

		native = self._get_native()
		if native is not None:
			env = dict(os.environ)
			try:
				status = run_with_readiness_progress(lambda: native.restart(
					self.executable,
					args,
					env,
					startup_identity,
					running_model=model_id or model,
					timeout_seconds=timeout,
				), on_progress, native.status)
				with self._models_cache_lock:
					self._models_cache = None
				return status
			except RequestCancelled:
				raise
			except RuntimeError as exc:
				raise LlamaServerError(str(exc)) from exc

		client = self._get_worker_client(start=True)
		if client is None:
			raise LlamaServerError(_("Worker process is not available"))

		cmd = {
			"type": "llama_restart",
			"command": "llama_restart",
			"model": model,
			"model_id": model_id,
			"models_preset": str(models_preset) if models_preset is not None else None,
			"threads": threads,
			"context": context,
			"timeout_seconds": timeout,
			"host": self.host,
			"port": self.port,
			"executable": self.executable,
			"startup_identity": startup_identity,
		}
		cmd["report_readiness_progress"] = on_progress is not None
		resp = client.send_command(cmd, timeout=timeout + 5.0, **({"on_progress": on_progress} if on_progress else {}))
		if not resp.get("success", False) or resp.get("type") == "error":
			err_msg = resp.get("error_message") or "Failed to restart llama-server"
			raise LlamaServerError(err_msg)

		with self._models_cache_lock:
			self._models_cache = None
		status = _status_dict_to_namespace(resp.get("status", {}))
		log.info(
			"llama-server restarted at %s (model=%s state=%s elapsed_ms=%d)",
			self.base_url,
			model_id or model,
			getattr(status, "state", "unknown"),
			int((time.monotonic() - started_at) * 1000),
		)
		return status

	@runtime_launch("llama-cpp-server")
	def start(
		self,
		model: str,
		*,
		model_id: str | None = None,
		models_preset: str | Path | None = None,
		threads: int = 0,
		context: int = 0,
		on_progress: Callable[[str], None] | None = None,
	) -> None:
		self.ensure_ready(
			model,
			model_id=model_id,
			models_preset=models_preset,
			threads=threads,
			context=context,
			on_progress=on_progress,
		)

	@runtime_launch("llama-cpp-server")
	def adopt(self, model_id: str | None = None) -> Any:
		native = self._get_native()
		if native is not None:
			try:
				status = native.adopt(model_id)
				with self._models_cache_lock:
					self._models_cache = None
				return status
			except RequestCancelled:
				raise
			except RuntimeError as exc:
				raise LlamaServerError(str(exc)) from exc

		client = self._get_worker_client(start=True)
		if client is None:
			raise LlamaServerError(_("Worker process is not available"))

		cmd = {
			"type": "llama_adopt",
			"command": "llama_adopt",
			"model_id": model_id,
		}
		resp = client.send_command(cmd, timeout=5.0)
		if not resp.get("success", False) or resp.get("type") == "error":
			raise LlamaServerError(resp.get("error_message") or "Failed to adopt llama-server")

		with self._models_cache_lock:
			self._models_cache = None
		return _status_dict_to_namespace(resp.get("status", {}))

	def is_healthy(self, timeout: float = 2.0) -> bool:
		try:
			request = urllib.request.Request(f"{self.base_url}/v1/models", method="GET")
			with urllib.request.urlopen(request, timeout=timeout) as response:
				return response.status == 200
		except (OSError, urllib.error.URLError):
			return False

	def wait_until_ready(
		self,
		timeout: float = 60.0,
		on_progress: Callable[[str], None] | None = None,
	) -> bool:
		status = self.status(refresh=True)
		if not status.is_running and not status.is_adopted:
			raise LlamaServerError(_("llama-server exited before becoming ready"))
		if not self.is_healthy():
			started_at = time.monotonic()
			deadline = started_at + timeout
			delayed_reported = False
			log.debug("Waiting for llama-server health at %s (timeout=%.1fs)", self.base_url, timeout)
			while time.monotonic() < deadline:
				time.sleep(POLL_INTERVAL)
				if not delayed_reported and time.monotonic() - started_at >= 10.0:
					delayed_reported = True
					log.debug("llama-server still not healthy after 10s at %s", self.base_url)
					if on_progress is not None:
						message = render_readiness_stage("delayed")
						if message:
							on_progress(message)
				status = self.status(refresh=True)
				if not status.is_running and not status.is_adopted:
					raise LlamaServerError(_("llama-server exited before becoming ready"))
				if self.is_healthy():
					log.info(
						"llama-server became healthy at %s (elapsed_ms=%d)",
						self.base_url,
						int((time.monotonic() - started_at) * 1000),
					)
					return True
			log.warning("Timed out waiting for llama-server health at %s (timeout=%.1fs)", self.base_url, timeout)
			self.stop()
			return False
		return True

	def list_models(
		self,
		timeout: float = 1.5,
		*,
		refresh: bool = False,
	) -> tuple[dict[str, object], ...]:
		with self._models_cache_lock:
			if self._models_cache is not None and not refresh:
				return self._models_cache
		error = _("The server did not return a valid model catalog.")
		for path in ("/models", "/v1/models"):
			try:
				request = urllib.request.Request(f"{self.base_url}{path}", method="GET")
				with urllib.request.urlopen(request, timeout=timeout) as response:
					payload = json.loads(response.read().decode("utf-8"))
			except urllib.error.HTTPError as exc:
				if exc.code == 404:
					continue
				error = str(exc)
				log.debug("llama-server list_models HTTP error on %s: %s", path, error)
				break
			except (OSError, urllib.error.URLError, json.JSONDecodeError, UnicodeError) as exc:
				error = str(exc)
				log.debug("llama-server list_models error on %s: %s", path, error)
				break
			items = payload.get("data") if isinstance(payload, dict) else None
			if isinstance(items, list) and all(isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip() for item in items):
				models = tuple(items)
				with self._models_cache_lock:
					self._models_cache = models
					self.models_error = None
				return models
		with self._models_cache_lock:
			self.models_error = error
			return self._models_cache or ()

	def cached_models(self) -> tuple[dict[str, object], ...]:
		"""Return the last-known model catalog without performing I/O."""
		with self._models_cache_lock:
			return self._models_cache or ()

	def stop(self, *, strict: bool = False) -> None:
		native = self._get_native()
		if native is not None:
			try:
				native.stop()
			except RequestCancelled:
				raise
			except Exception:
				if strict:
					raise
		else:
			client = self._get_worker_client()
			if strict and client is None:
				raise LlamaServerError(_("The local AI worker is unavailable; the model was not removed."))
			if client is not None:
				try:
					response = client.send_command(
						{"type": "llama_stop", "command": "llama_stop", "timeout_seconds": 10.0},
						timeout=15.0,
					)
					if strict and (not response.get("success") or response.get("status", {}).get("is_running")):
						raise LlamaServerError(response.get("error_message") or _("Unable to stop llama.cpp before removing the model."))
				except RequestCancelled:
					raise
				except Exception:
					if strict:
						raise
		with self._models_cache_lock:
			self._models_cache = None
		log.info("llama-server stop completed for %s", self.base_url)

	def close(self) -> None:
		self.stop()

	def shutdown(self) -> None:
		try:
			self.stop()
		except RequestCancelled:
			raise
		except Exception:
			pass
		with self._models_cache_lock:
			self._models_cache = None

	def _build_startup_identity(
		self,
		model: str,
		*,
		model_id: str | None,
		models_preset: str | Path | None,
		threads: int,
		context: int,
	) -> str:
		"""Snapshot every value that binds when ``llama-server`` starts."""
		preset_identity: tuple[str, str] | None = None
		if models_preset is not None:
			path = Path(models_preset).resolve()
			try:
				digest = hashlib.sha256(path.read_bytes()).hexdigest()
			except OSError:
				digest = ""
			preset_identity = (os.path.normcase(str(path)), digest)
		identity_data = {
			"executable": self.executable,
			"model": None if preset_identity is not None else (model_id or model),
			"preset": preset_identity,
			"threads": max(0, int(threads)),
			"context": max(0, int(context)),
		}
		return json.dumps(identity_data, sort_keys=True)


def default_llama_server_executable() -> str:
	"""Resolve the executable without baking a machine-specific path in config."""
	return shutil.which(DEFAULT_LLAMA_SERVER) or DEFAULT_LLAMA_SERVER


_supervisors: dict[tuple[str, str, int], LlamaServerSupervisor] = {}
_supervisors_lock = threading.RLock()


def get_llama_supervisor(
	executable: str | Path = DEFAULT_LLAMA_SERVER,
	host: str = DEFAULT_LLAMA_HOST,
	port: int = DEFAULT_LLAMA_PORT,
	worker_client: Any | None = None,
) -> LlamaServerSupervisor:
	"""Return the application-owned supervisor for an endpoint."""
	if worker_client is not None:
		return LlamaServerSupervisor(
			executable=executable,
			host=host,
			port=port,
			worker_client=worker_client,
		)
	executable_text = str(executable)
	resolved_executable = shutil.which(executable_text) or executable_text
	key = (
		os.path.normcase(os.path.abspath(os.path.normpath(resolved_executable))),
		host.casefold(),
		port,
	)
	with _supervisors_lock:
		if key not in _supervisors:
			_supervisors[key] = LlamaServerSupervisor(
				executable=executable,
				host=host,
				port=port,
			)
		return _supervisors[key]


def shutdown_llama_servers() -> None:
	with _supervisors_lock:
		for supervisor in _supervisors.values():
			supervisor.shutdown()
		_supervisors.clear()
