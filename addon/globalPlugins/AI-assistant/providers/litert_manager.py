# -*- coding: utf-8 -*-
"""LiteRT-LM model manager.

The friendly_name is the universal model identity — stored in config,
sent to the server as the model ID, used in the UI, and matched against
``/v1/models``.  No derived or compound IDs anywhere.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any

import logging

from ..core.litert_contract import validate_litert_artifact
from ..core.translation import _
from ..core.cancellation import cancellation_event_scope, RequestCancelled

from ..config.settings import (
	get_litert_model_name,
	set_litert_model_name,
)
from .config import OpenAICompatConfig
from .interfaces import LLMProviderError, DownloadCancelledError
from .model_import import ModelImportRequest, ModelImportError, ModelSourceKind, parse_model_import_source
from .litert_models import (
	download_url,
	effective_capabilities_for,
	lookup_catalog_friendly_name,
	recommended_models,
)
from .model_manager import (
	DownloadProgressCallback,
	ManagedModel,
	ModelManagerProvider,
	ModelState,
	ProviderFeatures,
)
from .runtime.model_download import ModelDownloadService
from .runtime.server import LiteRTServerError, get_litert_supervisor

log = logging.getLogger(__name__)


class LiteRTModelManager(ModelManagerProvider):
	"""Model manager for LiteRT-LM local models."""

	provider_id = "litert-lm"

	@staticmethod
	def _catalog_description(model_def, variant=None) -> str:
		"""Describe artifact capabilities and its selected compute target."""
		parts = [model_def.description]
		if variant is None:
			backends = model_def.backends
			target = model_def.backend_target
			preferred_backend = model_def.preferred_backend
			variant_description = ""
		else:
			backends = variant.backends
			target = variant.backend_target
			preferred_backend = variant.preferred_backend
			variant_description = variant.description
		if variant_description:
			parts.append(variant_description)
		if backends:
			backend_labels = {"cpu": _("CPU"), "gpu": _("GPU"), "npu": _("NPU")}
			labels = ", ".join(backend_labels[backend] for backend in backends)
			parts.append(_("Supported compute backends: {backends}").format(backends=labels))
		if preferred_backend != "universal":
			backend_labels = {"cpu": _("CPU"), "gpu": _("GPU"), "npu": _("NPU")}
			parts.append(_("Preferred compute backend: {backend}").format(backend=backend_labels[preferred_backend]))
		if target:
			parts.append(_("Hardware target: {target}").format(target=target))
		return "\n".join(part for part in parts if part)

	def __init__(
		self,
		config: OpenAICompatConfig | None = None,
		download_service: ModelDownloadService | None = None,
		worker_client: Any | None = None,
		supervisor: Any | None = None,
	) -> None:
		self._config = config
		self._download_service = download_service
		self._worker_client = worker_client
		self._supervisor = supervisor

	def _get_supervisor(self) -> Any:
		if self._supervisor is not None:
			return self._supervisor
		if self._worker_client is not None:
			return get_litert_supervisor(worker_client=self._worker_client)
		return get_litert_supervisor()


	def _invalidate_caches(self) -> None:
		try:
			from ..service.model_cache import model_catalog_cache, model_capability_cache
			model_catalog_cache.invalidate(self.provider_id)
			model_capability_cache.invalidate(self.provider_id)
		except Exception:
			pass

	# ------------------------------------------------------------------
	# ModelManagerProvider protocol
	# ------------------------------------------------------------------

	@property
	def features(self) -> ProviderFeatures:
		return ProviderFeatures(download=True, delete=True, import_model=True)

	@property
	def active_model_id(self) -> str | None:
		"""The stored friendly_name of the active model."""
		return get_litert_model_name() or None

	def list_managed_models(self) -> list[ManagedModel]:
		"""Build the model list from server /v1/models and catalog.

		Each row is identified by its friendly_name which matches the
		server registration ID exactly.
		"""
		svc = self._download_service or ModelDownloadService()
		supervisor = self._get_supervisor()
		models = recommended_models()
		server_ids = supervisor.list_server_models()
		server_ids_lower: set[str] = {s.lower() for s in server_ids}
		registered_catalog_ids = set(server_ids_lower)
		for server_id in server_ids:
			parsed = lookup_catalog_friendly_name(server_id)
			if parsed is not None:
				model_def, variant = parsed
				registered_catalog_ids.add(
					(variant.friendly_name if variant else model_def.friendly_name).lower()
				)

		result: list[ManagedModel] = []

		for model in models:
			if model.has_variants:
				variant_filenames = {variant.filename for variant in model.variants}
				if model.filename not in variant_filenames:
					fn = model.friendly_name
					registered = (
						fn.lower() in registered_catalog_ids
						or model.model_id.lower() in server_ids_lower
					)
					in_cache = svc.is_downloaded(model.local_filename)
					result.append(ManagedModel(
						id=fn,
						display_name=model.display_name,
						state=ModelState.DOWNLOADED if (registered or in_cache) else ModelState.NOT_DOWNLOADED,
						priority=model.priority,
						size_hint=model.size_hint_human,
						capabilities=effective_capabilities_for(model),
						description=self._catalog_description(model),
					))
				for variant in model.variants:
					fn = variant.friendly_name
					registered = fn.lower() in registered_catalog_ids
					in_cache = svc.is_downloaded(variant.filename)
					caps = effective_capabilities_for(model, variant)
					display = f"{model.display_name} — {variant.display_label}"
					result.append(ManagedModel(
						id=fn,
						display_name=display,
						state=ModelState.DOWNLOADED if (registered or in_cache) else ModelState.NOT_DOWNLOADED,
						priority=model.priority,
						size_hint=variant.size_hint_human or model.size_hint_human,
						capabilities=caps,
						description=self._catalog_description(model, variant),
						canonical_id=model.friendly_name,
					))
			else:
				fn = model.friendly_name
				registered = fn.lower() in registered_catalog_ids
				in_cache = svc.is_downloaded(model.local_filename)
				caps = effective_capabilities_for(model)
				result.append(ManagedModel(
					id=fn,
					display_name=model.display_name,
					state=ModelState.DOWNLOADED if (registered or in_cache) else ModelState.NOT_DOWNLOADED,
					priority=model.priority,
					size_hint=model.size_hint_human,
					capabilities=caps,
					description=self._catalog_description(model),
				))

		# Surface server-registered models not in the static catalog.
		known_ids: set[str] = {m.id.lower() for m in result}
		for server_id in supervisor.list_server_models():
			if server_id.lower() in known_ids:
				continue
			parsed = lookup_catalog_friendly_name(server_id)
			if parsed is not None:
				model_def, variant = parsed
				caps = effective_capabilities_for(model_def, variant)
				fn = variant.friendly_name if variant else model_def.friendly_name
				if fn.lower() in known_ids:
					continue
				display = f"{model_def.display_name} — {variant.display_label}" if variant else model_def.display_name
				result.append(ManagedModel(
					id=fn,
					display_name=display,
					state=ModelState.DOWNLOADED,
					priority=model_def.priority,
					size_hint=variant.size_hint_human if variant else model_def.size_hint_human,
					capabilities=caps,
					description=self._catalog_description(model_def, variant),
					canonical_id=model_def.friendly_name if variant else None,
				))
				known_ids.add(fn.lower())
			else:
				result.append(ManagedModel(
					id=server_id,
					display_name=server_id,
					state=ModelState.DOWNLOADED,
					priority=100,
					capabilities=("completion", "chat", "streaming", "text_input", "text_output"),
				))
				known_ids.add(server_id.lower())

		return result

	# ------------------------------------------------------------------
	# Download
	# ------------------------------------------------------------------

	def download_model(self, model_id, on_progress, cancel_event=None):
		try:
			with cancellation_event_scope(cancel_event):
				return self._download_model(model_id, on_progress, cancel_event)
		except RequestCancelled as exc:
			raise DownloadCancelledError(_("Model download cancelled.")) from exc

	def _download_model(
		self,
		model_id: str,
		on_progress: DownloadProgressCallback,
		cancel_event: threading.Event | None = None,
	) -> None:
		"""Download and register the model.

		*model_id* is a friendly_name.  The HF file is downloaded,
		then imported into the server under the same friendly_name.
		"""
		parsed = lookup_catalog_friendly_name(model_id)
		if parsed is None:
			raise LLMProviderError(_('Unknown model: {model_id}').format(model_id=model_id))

		model_def, variant = parsed
		if variant is not None:
			fn = variant.friendly_name
			artifact_filename = variant.filename
			dl_filename = variant.filename
		else:
			fn = model_def.friendly_name
			artifact_filename = model_def.filename
			dl_filename = model_def.local_filename

		svc = self._download_service or ModelDownloadService()

		def _on_bytes(downloaded: int, total: int) -> None:
			if total > 0:
				pct = downloaded * 100 // total
				on_progress(_("Downloading {name} ({percent}%)").format(name=dl_filename, percent=pct), downloaded, total)
			else:
				mb = downloaded / 1024 / 1024
				on_progress(_("Downloading {name} ({mb:.0f} MB)").format(name=dl_filename, mb=mb), downloaded, total)

		svc.download(
			model_name=dl_filename,
			url=download_url(model_def, artifact_filename),
			on_progress=None,
			on_bytes_progress=_on_bytes,
			cancel_event=cancel_event,
		)

		# Auto-register under the friendly_name.
		supervisor = self._get_supervisor()
		model_path = svc.model_path(dl_filename)
		supervisor.inspect_model_context(fn, model_path=model_path)
		try:
			supervisor.import_model(model_path, fn)
			log.info("Registered %s as %s", dl_filename, fn)
		except LiteRTServerError as exc:
			log.warning("Could not register %s: %s", dl_filename, exc)
		finally:
			self._invalidate_caches()

	def import_model(self, request, on_progress, cancel_event=None, huggingface_token=None):
		try:
			with cancellation_event_scope(cancel_event):
				return self._import_model(request, on_progress, cancel_event, huggingface_token)
		except RequestCancelled as exc:
			raise DownloadCancelledError(_("Model import cancelled.")) from exc

	def _import_model(
		self,
		request: ModelImportRequest,
		on_progress: DownloadProgressCallback,
		cancel_event: threading.Event | None = None,
		huggingface_token: str | None = None,
	) -> None:
		"""Import a local LiteRT artifact or HF repository artifact.

		GGUF is intentionally rejected here: it belongs to a llama.cpp-style
		provider, while this adapter only registers LiteRT artifacts. The same
		request contract can be implemented by that future provider.
		"""
		try:
			parsed = parse_model_import_source(request.source, request.model_id, self.provider_id)
			if parsed.kind is ModelSourceKind.HUGGING_FACE:
				parsed = replace(parsed, artifact=request.artifact or parsed.artifact,
					revision=request.revision if request.revision != "main" else parsed.revision)
		except ModelImportError as exc:
			raise LLMProviderError(str(exc)) from exc
		if parsed.file_suffix == ".gguf":
			raise LLMProviderError(_("GGUF files require a llama.cpp-compatible provider"))
		if parsed.kind is ModelSourceKind.HUGGING_FACE and not parsed.artifact:
			raise LLMProviderError(_("Select a single LiteRT-LM artifact using repo#file=model.litertlm."))

		try:
			validate_litert_artifact(parsed.source if parsed.is_local_file else parsed.artifact or "", local=parsed.is_local_file)
		except ValueError as exc:
			raise LLMProviderError(str(exc)) from exc
		if not parsed.is_local_file and parsed.revision != "main":
			raise LLMProviderError(_("LiteRT-LM imports currently support the main Hugging Face revision only."))

		# LiteRT-LM owns Hugging Face repository resolution and its registry.
		# Do not duplicate that logic with a generic "first .litertlm" download.
		if parsed.kind is ModelSourceKind.HUGGING_FACE:
			supervisor = self._get_supervisor()
			try:
				supervisor.import_huggingface_model(
					parsed.source,
					parsed.artifact,
					parsed.model_id,
					on_progress=lambda message: on_progress(message, None, None),
					huggingface_token=huggingface_token,
				)
			except LiteRTServerError as exc:
				raise LLMProviderError(str(exc)) from exc
			self._invalidate_caches()
			return

		svc = self._download_service or ModelDownloadService()
		cache_name = f"{parsed.model_id}{parsed.file_suffix or '.litertlm'}"
		if parsed.kind is ModelSourceKind.LOCAL_FILE:
			try:
				model_path = svc.stage_local_file(parsed.source, cache_name)
			except Exception as exc:
				raise LLMProviderError(_('Could not stage model file: {exc}').format(exc=exc)) from exc
			delete_source = False
		else:
			raise LLMProviderError(_("Unsupported LiteRT import source"))

		supervisor = self._get_supervisor()
		supervisor.inspect_model_context(parsed.model_id, model_path=model_path)
		try:
			supervisor.import_model(
				model_path,
				parsed.model_id,
				on_progress=lambda message: on_progress(message, None, None),
				delete_source=delete_source,
			)
		except LiteRTServerError as exc:
			raise LLMProviderError(str(exc)) from exc
		self._invalidate_caches()

	# ------------------------------------------------------------------
	# Delete
	# ------------------------------------------------------------------

	def delete_model(self, model_id: str) -> None:
		"""Delete all registered variants of this model and remove cache."""
		supervisor = self._get_supervisor()
		svc = self._download_service or ModelDownloadService()
		server_ids = supervisor.list_server_models()
		parsed = lookup_catalog_friendly_name(model_id)
		if parsed is None:
			# Unknown IDs came from the server registry. Remove only that exact
			# imported ID; aliases like "model.litertlm" are not identities.
			if model_id.lower() not in {item.lower() for item in server_ids}:
				raise LLMProviderError(_('Unknown model: {model_id}').format(model_id=model_id))
			try:
				supervisor.delete_model(model_id)
			except LiteRTServerError as exc:
				raise LLMProviderError(str(exc)) from exc
			staged_path = svc.model_path(f"{model_id}.litertlm")
			if staged_path.exists():
				staged_path.unlink()
			if (get_litert_model_name() or "").lower() == model_id.lower():
				set_litert_model_name("")
			self._invalidate_caches()
			return

		model_def, _variant = parsed

		# Collect all friendly_names belonging to this model.
		sibling_fns: set[str] = {model_def.friendly_name, model_def.model_id}
		for v in model_def.variants:
			sibling_fns.add(v.friendly_name)
		active_model = (get_litert_model_name() or "").lower()
		if active_model in {name.lower() for name in sibling_fns}:
			set_litert_model_name("")

		# Unregister any server IDs matching our friendly_names.
		for server_id in server_ids:
			if server_id.lower() in {name.lower() for name in sibling_fns}:
				try:
					supervisor.delete_model(server_id)
				except LiteRTServerError as exc:
					log.warning("Failed to unregister %s: %s", server_id, exc)

		# Remove cache files for all variants.
		for v in model_def.variants:
			path = svc.model_path(v.filename)
			if path.exists():
				path.unlink()
				log.info("Deleted cache: %s", path)
		path = svc.model_path(model_def.local_filename)
		if path.exists():
			path.unlink()
			log.info("Deleted cache: %s", path)
		self._invalidate_caches()

	# ------------------------------------------------------------------
	# Activate
	# ------------------------------------------------------------------

	def set_active_model(self, model_id: str) -> None:
		"""Import if needed, then persist the friendly_name.

		If the model is already registered under friendly_name on the
		server, persist it. If only a cache file exists, import it.
		"""
		supervisor = self._get_supervisor()
		server_ids = supervisor.list_server_models()
		parsed = lookup_catalog_friendly_name(model_id)
		if parsed is None and model_id.lower() in {item.lower() for item in server_ids}:
			# A registered non-catalog ID is an imported model, even if its ID
			# happens to look like a catalog artifact filename.
			set_litert_model_name(model_id)
			return
		if parsed is None:
			set_litert_model_name(model_id)
			return

		model_def, variant = parsed
		fn = variant.friendly_name if variant else model_def.friendly_name
		dl_filename = variant.filename if variant else model_def.local_filename
		server_ids_lower = {s.lower() for s in server_ids}

		# Already registered under the right name.
		if fn.lower() in server_ids_lower:
			set_litert_model_name(fn)
			return

		# Import from cache.
		svc = self._download_service or ModelDownloadService()
		if not svc.is_downloaded(dl_filename):
			log.warning("%s not in cache; download first", dl_filename)
			return
		supervisor.import_model(svc.model_path(dl_filename), fn)
		set_litert_model_name(fn)

	# ------------------------------------------------------------------
	# Available model IDs (WebView dropdown)
	# ------------------------------------------------------------------

	def get_available_model_ids(self) -> list[str]:
		"""Return friendly_names for all registered or downloaded models."""
		models = recommended_models()
		svc = self._download_service or ModelDownloadService()
		supervisor = self._get_supervisor()
		server_ids = supervisor.list_server_models()
		registered_catalog_ids = {server_id.lower() for server_id in server_ids}
		for server_id in server_ids:
			parsed = lookup_catalog_friendly_name(server_id)
			if parsed is not None:
				model_def, variant = parsed
				registered_catalog_ids.add(
					(variant.friendly_name if variant else model_def.friendly_name).lower()
				)

		available: list[str] = []
		for model in models:
			if model.has_variants:
				variant_filenames = {variant.filename for variant in model.variants}
				if model.filename not in variant_filenames:
					fn = model.friendly_name
					if fn.lower() in registered_catalog_ids or svc.is_downloaded(model.local_filename):
						available.append(fn)
				elif model.friendly_name.lower() in registered_catalog_ids:
					available.append(model.friendly_name)
				for variant in model.variants:
					fn = variant.friendly_name
					if fn.lower() in registered_catalog_ids or svc.is_downloaded(variant.filename):
						available.append(fn)
			else:
				fn = model.friendly_name
				if fn.lower() in registered_catalog_ids or svc.is_downloaded(model.local_filename):
					available.append(fn)
		return available

	def resolve_model_identity(self, model_id: str) -> str:
		"""Use the selected registration ID as-is."""
		return model_id
