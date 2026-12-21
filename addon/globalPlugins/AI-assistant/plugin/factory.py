# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportUnknownParameterType=false
from __future__ import annotations

import builtins
from typing import Callable, cast

from ..context.collectors.image import ImageContextCollector
from ..context.collectors.focused_text import FocusedTextCollector
from ..context.collectors.language import LanguageContextCollector
from ..context.collectors.page import ExtractionStructureCollector, ExtractionTextCollector
from ..context.extractors.browser import BrowserAwarePageExtractor
from ..context.extractors.generic_extractor import GenericPageExtractor
from ..context.extractors.manager import ExtractionManager
from ..context.extractors.focused_text import extract_focused_text
from ..context.pipeline import ContextPipeline
from ..context.reduction import ContextReducer, CurrentPageContext
from ..config.settings import (
	get_embedding_enabled,
	get_embedding_page_chat_enabled,
	get_litert_backend,
	get_litert_cache,
	get_litert_server_url,
	get_mcp_approved_tool_ids,
	get_mcp_server_token,
	get_num_ctx,
	get_max_tool_calls,
)
from ..config.model_config import get_all_model_sampling
from ..service.chat.repository_worker import WorkerConversationRepository
from ..embeddings import CandleEmbeddingAdapter
from ..image.services import ImageEncoder, ImagePreprocessor
from ..observability.reporter import FileMetricsReporter
from ..observability.task_diagnostics import AsyncTaskDiagnostics
from ..ui import nvda_ui
from ..ui.task_runner import background_tasks
from ..providers.provider_proxy import ProviderProxy
from ..providers.litert_models import catalog_backend_overrides
from ..providers.runtime.server import build_server_config, get_litert_supervisor
from ..service.chat import ChatCoordinator, ConversationService
from ..service.llm import ProviderLLMService
from ..tools import ToolExecutionBudget, ToolExecutor, ToolRegistry, register_default_tools
from ..tools.mcp_catalog import McpCatalogService
from ..tools.policy import DefaultToolPermissionPolicy
from ..service.mcp_dispatch import dispatch_mcp_worker_command
from ..use_case.engine import UseCaseEngine
from .types import PluginServices


def _translate(message: str) -> str:
	return message


_ = cast(Callable[[str], str], getattr(builtins, "_", _translate))


def build_plugin_services() -> PluginServices:
	# Wire application configuration into the provider runtime at the
	# composition root; the supervisor remains independent of config storage.
	get_litert_supervisor().configure(
		config_provider=lambda: build_server_config(
			get_num_ctx(),
			get_all_model_sampling("litert-lm"),
			backend=get_litert_backend(),
			model_backends=catalog_backend_overrides(),
			cache=get_litert_cache(),
		),
		endpoint_provider=get_litert_server_url,
	)
	provider = ProviderProxy()
	metrics_reporter = FileMetricsReporter()
	background_tasks.configure_diagnostics(AsyncTaskDiagnostics(metrics_reporter))
	browser_extractor = BrowserAwarePageExtractor()
	generic_extractor = GenericPageExtractor()
	page_extractor = ExtractionManager((browser_extractor, generic_extractor))
	page_text_collector = ExtractionTextCollector()
	page_structure_collector = ExtractionStructureCollector()
	focused_text_collector = FocusedTextCollector()
	image_context_collector = ImageContextCollector(
		preprocessor=ImagePreprocessor(),
		encoder=ImageEncoder(),
	)
	language_collector = LanguageContextCollector()
	context_pipeline = ContextPipeline(
		collectors=(
			page_text_collector,
			page_structure_collector,
			focused_text_collector,
			image_context_collector,
			language_collector,
		),
		main_thread_executor=nvda_ui.call,
		page_extractor=page_extractor.extract,
		focused_text_extractor=extract_focused_text,
	)
	# The native model remains lazy.  ContextReducer has a deterministic
	# fallback when the optional extension is unavailable.
	context_reducer = ContextReducer(embedder=CandleEmbeddingAdapter())
	page_context_provider = CurrentPageContext(
		context_reducer,
		embeddings_enabled=lambda: get_embedding_enabled() and get_embedding_page_chat_enabled(),
	)
	tool_registry = ToolRegistry()
	register_default_tools(tool_registry)
	mcp_catalog = McpCatalogService(
		tool_registry,
		dispatch_mcp_worker_command,
		credential_resolver=get_mcp_server_token,
	)
	tool_executor = ToolExecutor(
		tool_registry,
		policy=DefaultToolPermissionPolicy(approved_tool_ids=get_mcp_approved_tool_ids()),
		budget_provider=_configured_tool_budget,
	)
	llm_service = ProviderLLMService(
		provider,
		tool_executor=tool_executor,
		metrics_reporter=metrics_reporter,
	)
	chat_coordinator = ChatCoordinator(
		client=llm_service,
		ui_port=nvda_ui,
		repository=WorkerConversationRepository(),
		page_context_provider=page_context_provider,
	)
	conversation_service = ConversationService(chat_coordinator)
	use_case_engine = UseCaseEngine(
		llm_service=llm_service,
		context_pipeline=context_pipeline,
		context_reducer=context_reducer,
	)
	return PluginServices(
		provider=provider,
		page_text_collector=page_text_collector,
		page_structure_collector=page_structure_collector,
		image_context_collector=image_context_collector,
		context_pipeline=context_pipeline,
		tool_registry=tool_registry,
		tool_executor=tool_executor,
		mcp_catalog=mcp_catalog,
		llm_service=llm_service,
		chat_coordinator=chat_coordinator,
		conversation_service=conversation_service,
		use_case_engine=use_case_engine,
	)


def _configured_tool_budget() -> ToolExecutionBudget:
	limit = get_max_tool_calls()
	return ToolExecutionBudget(max_tool_calls=limit, max_iterations=limit)
