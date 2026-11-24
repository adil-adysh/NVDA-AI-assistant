# -*- coding: utf-8 -*-
from __future__ import annotations

from collections.abc import Callable, Sequence
import threading
from typing import Any
from uuid import uuid4

import logging

from ..base import BaseCoordinator
from ...core.cancellation import CancellationToken, RequestCancelled, cancellation_scope, check_cancelled
from ...core.translation import _
from ...core.canonical import Message, Tool
from ...tools import ToolCatalogSnapshot
from ...core.message_transforms import build_user_message
from ...context.budget import (
	ApproximateTokenCounter,
	ContextBudgetError,
	ContextOverflowError,
	ContextWindowBudget,
	resolve_context_window_tokens,
)
from ...core.messages import ChatMessage, LLMResponse
from ...core.events import ProgressHandler
from ..llm import ProviderLLMService
from ...providers.interfaces import ProviderModelInfo
from .projector import project_chat_history, project_chat_history_transport
from .repository import ConversationRepository, ConversationSummary
from .session import ConversationSession
from .types import ConversationTurnResult
from .transaction import ChatTurnTransaction

log = logging.getLogger(__name__)


# ChatCoordinator drives chat synchronously through send()/send_message() and
# never uses BaseCoordinator's background-task hooks (_run_task_logic,
# _present_result, _format_progress_message), so those stay unimplemented.
class ChatCoordinator(BaseCoordinator):  # pylint: disable=abstract-method
	def __init__(
		self,
		client: ProviderLLMService,
		session_factory: Callable[[], ConversationSession] = ConversationSession,
		repository: ConversationRepository | None = None,
		conversation_id_factory: Callable[[], str] | None = None,
		history_projector: Callable[[list[Message]], list[ChatMessage]] = project_chat_history,
		history_transport_projector: Callable[
			[list[Message]], list[dict[str, Any]]
		] = project_chat_history_transport,
		page_context_provider: object | None = None,
		ui_port: Any | None = None,
	) -> None:
		super().__init__(ui_port=ui_port)
		self._llm_service = client
		self._session = session_factory()
		self._session_factory = session_factory
		self._session_lock = threading.RLock()
		# UI submissions are dispatched on independent worker threads. Keep a
		# complete turn atomic so a rapid second submission sees the first turn.
		self._turn_lock = threading.Lock()
		self._session_generation = 0
		self._repository = repository
		self._conversation_id_factory = conversation_id_factory or (lambda: str(uuid4()))
		self._active_conversation_id: str | None = None
		self._last_turn_committed: bool = False
		self._history_projector = history_projector
		self._history_transport_projector = history_transport_projector
		self._page_context_provider = page_context_provider

	def set_page_context(self, context: Any, conversation_id: str) -> None:
		provider = self._page_context_provider
		if provider is not None:
			provider.set(context, conversation_id)

	def clear_page_context(self) -> None:
		provider = self._page_context_provider
		if provider is not None:
			provider.clear()

	def send(
		self,
		messages: list[Message],
		tools: list[Tool] | None = None,
		progress: ProgressHandler | None = None,
	) -> LLMResponse:
		with self._turn_lock:
			if not messages:
				raise ValueError("ChatCoordinator.send requires at least one message")
			transaction, generation = self._begin_transaction(tuple(messages))
			return self._send_transaction(
				transaction,
				generation=generation,
				tools=tools,
				stream_handler=None,
				progress=progress,
			)

	def send_message(
		self,
		text: str | None = None,
		image_base64: str | None = None,
		progress_callback: Callable[[str, int], None] | None = None,
		tools: list[dict[str, Any]] | None = None,
		progress: ProgressHandler | None = None,
		expected_conversation_id: str | None = None,
		cancellation_token: CancellationToken | None = None,
		tool_catalog: ToolCatalogSnapshot | None = None,
	) -> LLMResponse:
		with self._turn_lock, cancellation_scope(cancellation_token):
			return self._send_message_locked(
				text=text,
				image_base64=image_base64,
				progress_callback=progress_callback,
				tools=tools,
				progress=progress,
				expected_conversation_id=expected_conversation_id,
				tool_catalog=tool_catalog,
			)

	def _send_message_locked(
		self,
		text: str | None,
		image_base64: str | None,
		progress_callback: Callable[[str, int], None] | None,
		tools: list[dict[str, Any]] | None,
		progress: ProgressHandler | None,
		expected_conversation_id: str | None,
		tool_catalog: ToolCatalogSnapshot | None = None,
	) -> LLMResponse:
		if expected_conversation_id is not None:
			with self._session_lock:
				if expected_conversation_id != self._active_conversation_id:
					raise RuntimeError(
						"Chat submission was discarded because the conversation changed"
					)
		user_message = self._build_user_message(text=text, image_base64=image_base64)
		canonical_tools = self._convert_tool_definitions(tools)
		transient_context: tuple[Message, ...] = ()
		provider = self._page_context_provider
		if provider is not None and isinstance(text, str) and text.strip():
			retrieve = getattr(provider, "retrieve", None)
			if callable(retrieve):
				with self._session_lock:
					prior_messages = tuple(self._session.snapshot())
				context_text = retrieve(
					text,
					self.get_active_conversation_id(),
					prompt_budget=self._build_context_budget(
						reserved_input_tokens=4 + self._estimate_messages_tokens(
							(*prior_messages, user_message)
						)
					),
				)
				if isinstance(context_text, str) and context_text.strip():
					transient_context = (build_user_message(text=context_text),)
		transaction, generation = self._begin_transaction(
			(user_message,), transient_context_messages=transient_context,
			expected_conversation_id=expected_conversation_id,
		)
		log.debug(
			"ChatCoordinator.send_message starting: text=%r image_attached=%s tools=%s",
			text,
			image_base64 is not None,
			[tool.get("function", {}).get("name") for tool in tools] if tools else None,
		)
		response = self._send_transaction(
			transaction,
			generation=generation,
			tools=canonical_tools,
			stream_handler=progress_callback,
			progress=progress,
			tool_catalog=tool_catalog,
		)
		log.debug(
			"ChatCoordinator.send_message finished: response_text=%r tool_calls=%s",
			response.text,
			[tc.name for tc in response.tool_calls] if response.tool_calls else None,
		)
		return response

	def get_history(self) -> list[ChatMessage]:
		with self._session_lock:
			return self._history_projector(self._session.snapshot())

	def get_history_transport(self) -> list[dict[str, Any]]:
		with self._session_lock:
			return self._history_transport_projector(self._session.snapshot())

	def get_active_conversation_id(self) -> str | None:
		with self._session_lock:
			return self._active_conversation_id

	def activate_conversation(
		self,
		conversation_id: str | None = None,
		seed_messages: Sequence[Message] = (),
	) -> str:
		self.clear_page_context()
		with self._session_lock:
			resolved_conversation_id = (
				conversation_id.strip()
				if isinstance(conversation_id, str) and conversation_id.strip()
				else self._conversation_id_factory()
			)
			previous_conversation_id = self._active_conversation_id
			previous_messages = self._session.snapshot()
			if previous_conversation_id and previous_conversation_id != resolved_conversation_id:
				self._persist_conversation_locked(
					previous_conversation_id, previous_messages, delete_if_empty=False
				)
			self._active_conversation_id = resolved_conversation_id
			self._session_generation += 1
			if self._repository is not None and self._repository.exists(resolved_conversation_id):
				self._session = self._repository.load(resolved_conversation_id)
			else:
				self._session = self._session_factory()
			if seed_messages:
				self._session.extend(seed_messages)
			self._persist_locked()
			return resolved_conversation_id

	def list_conversations(self) -> list[ConversationSummary]:
		if self._repository is None:
			return []
		with self._session_lock:
			return self._repository.list_summaries()

	def delete_conversation(self, conversation_id: str) -> bool:
		if self._repository is None:
			return False
		with self._session_lock:
			deleted = self._repository.delete(conversation_id)
			if deleted and conversation_id == self._active_conversation_id:
				self._active_conversation_id = None
				self._session = self._session_factory()
				self._session_generation += 1
			return deleted

	def reset(self) -> None:
		self.clear_page_context()
		with self._session_lock:
			self._session.reset()
			self._session_generation += 1
			self._persist_locked()

	def seed_history(self, messages: Sequence[Message]) -> None:
		if not messages:
			return
		with self._session_lock:
			self._session.extend(messages)
			self._persist_locked()

	def list_models(self) -> tuple[ProviderModelInfo, ...]:
		return self._llm_service.list_models()

	def get_model_info(self, model_name: str | None = None) -> ProviderModelInfo | None:
		return self._llm_service.get_model_info(model_name=model_name)

	def _build_context_budget(self, reserved_input_tokens: int = 0) -> ContextWindowBudget:
		model_info = None
		try:
			model_info = self._llm_service.get_model_info()
		except Exception:
			log.debug("Unable to resolve chat model context metadata", exc_info=True)
		provider_id = self._llm_service.provider_name()
		model_id = getattr(model_info, "id", None)
		model_configured_context = None
		global_configured_context = None
		try:
			from ...config.model_config import get_model_sampling
			from ...config.settings import get_num_ctx

			if isinstance(model_id, str) and model_id:
				model_configured_context = get_model_sampling(provider_id, model_id).num_ctx
			global_configured_context = get_num_ctx()
		except Exception:
			log.debug("Unable to resolve configured chat model context metadata", exc_info=True)
		context_window = resolve_context_window_tokens(
			provider_id=provider_id,
			model_context_tokens=getattr(model_info, "context_window", None),
			model_configured_tokens=model_configured_context,
			global_configured_tokens=global_configured_context,
		)
		output_limit = getattr(model_info, "output_token_limit", None)
		reserved_output = 1024
		if isinstance(output_limit, int) and output_limit > 0:
			reserved_output = min(reserved_output, output_limit)
		return ContextWindowBudget(
			context_window_tokens=max(1, context_window),
			reserved_output_tokens=reserved_output,
			safety_margin_tokens=256,
			reserved_input_tokens=max(0, reserved_input_tokens),
			model_name=model_id if isinstance(model_id, str) else None,
		)

	@staticmethod
	def _estimate_messages_tokens(messages: Sequence[Message]) -> int:
		counter = ApproximateTokenCounter()
		# Provider serializers add different framing overhead; the shared safety
		# margin remains authoritative for the remaining provider-specific cost.
		return sum(
			4 + sum(counter.count(part.text or "") for part in message.parts)
			for message in messages
		)

	def _begin_transaction(
		self,
		staged_messages: tuple[Message, ...],
		transient_context_messages: tuple[Message, ...] = (),
		expected_conversation_id: str | None = None,
	) -> tuple[ChatTurnTransaction, int]:
		with self._session_lock:
			if expected_conversation_id is not None and expected_conversation_id != self._active_conversation_id:
				raise RuntimeError("Chat submission was discarded because the conversation changed")
			generation = self._session_generation
			prior_messages = tuple(self._session.snapshot())
			return ChatTurnTransaction(
				prior_messages=prior_messages,
				staged_messages=staged_messages,
				transient_context_messages=transient_context_messages,
			), generation

	def _send_transaction(
		self,
		transaction: ChatTurnTransaction,
		generation: int,
		tools: list[Tool] | None = None,
		stream_handler: Callable[[str, int], None] | None = None,
		progress: ProgressHandler | None = None,
		tool_catalog: ToolCatalogSnapshot | None = None,
	) -> LLMResponse:
		if threading.current_thread() is threading.main_thread():
			log.warning(
				"ChatCoordinator.send called on main thread; should be invoked from a background worker"
			)

		try:
			check_cancelled()
			self._validate_transaction_budget(transaction)
			if tool_catalog is not None and tools is None:
				tools = self._convert_canonical_tools(tool_catalog)
			turn_result = self._llm_service.generate_with_transcript(
				messages=transaction.request_messages(),
				tools=tools,
				stream_handler=stream_handler,
				progress=progress,
				tool_catalog=tool_catalog,
			)
			check_cancelled()
		except RequestCancelled as error:
			turn_result = self._stopped_result(error.partial_text)

		with self._session_lock:
			if generation == self._session_generation:
				self._session.extend(transaction.committed_messages(turn_result.messages))
				self._persist_locked()
				self._last_turn_committed = True
			else:
				log.debug("Discarding stale chat turn after session reset")
				self._last_turn_committed = False
		return turn_result.response

	@staticmethod
	def _stopped_result(partial_text: str) -> ConversationTurnResult:
		from ...core.canonical import Part
		stopped = _("[Stopped]")
		text = f"{partial_text}\n\n{stopped}" if partial_text else stopped
		return ConversationTurnResult(
			response=LLMResponse(text=text, raw={"cancelled": True}),
			messages=(Message(role="assistant", parts=(Part(type="text", text=text),)),),
		)

	def record_stopped_turn(
		self,
		text: str | None,
		image_base64: str | None,
		partial_text: str = "",
		expected_conversation_id: str | None = None,
	) -> LLMResponse:
		"""Save a request stopped before provider readiness completed."""
		with self._turn_lock, self._session_lock:
			if expected_conversation_id is not None and expected_conversation_id != self._active_conversation_id:
				raise RuntimeError("Chat submission was discarded because the conversation changed")
			user_message = self._build_user_message(text, image_base64)
			turn = self._stopped_result(partial_text)
			self._session.extend((user_message, *turn.messages))
			self._persist_locked()
			self._last_turn_committed = True
			return turn.response

	def _validate_transaction_budget(self, transaction: ChatTurnTransaction) -> None:
		budget = self._build_context_budget()
		tokens = self._estimate_messages_tokens(transaction.request_messages())
		if tokens > budget.input_token_limit:
			if budget.model_name:
				raise ContextOverflowError(budget.model_name, tokens, budget.input_token_limit, estimated=True, chat=True)
			raise ContextBudgetError(
				"Chat transcript exceeds the available input budget: "
				f"{tokens} > {budget.input_token_limit} tokens"
			)

	def last_turn_committed(self) -> bool:
		"""Whether the most recently completed chat turn was committed to the session.

		A turn may be discarded when the conversation was switched, reset, or
		deleted while the LLM request was in flight (the session generation
		changed between the request and its completion).
		"""
		with self._session_lock:
			return self._last_turn_committed

	def _persist_locked(self) -> None:
		if (
			self._repository is None
			or not isinstance(self._active_conversation_id, str)
			or not self._active_conversation_id
		):
			return
		self._persist_conversation_locked(self._active_conversation_id, self._session.snapshot())

	def _persist_conversation_locked(
		self,
		conversation_id: str,
		messages: Sequence[Message],
		*,
		delete_if_empty: bool = True,
	) -> None:
		if self._repository is None or not conversation_id:
			return
		if messages:
			self._repository.save(conversation_id, messages)
			return
		if delete_if_empty:
			self._repository.delete(conversation_id)

	def _build_user_message(self, text: str | None, image_base64: str | None) -> Message:
		return build_user_message(text=text, image_base64=image_base64)

	@staticmethod
	def _convert_canonical_tools(tool_catalog: ToolCatalogSnapshot) -> list[Tool]:
		return tool_catalog.provider_tools()

	def _convert_tool_definitions(
		self,
		tools: list[dict[str, Any]] | list[Tool] | None,
	) -> list[Tool] | None:
		if tools is None:
			return None

		canonical_tools: list[Tool] = []
		for tool_def in tools:
			if isinstance(tool_def, Tool):
				canonical_tools.append(tool_def)
				continue
			if not isinstance(tool_def, dict):
				continue
			function_payload = None
			if tool_def.get("type") == "function" and isinstance(tool_def.get("function"), dict):
				function_payload = tool_def["function"]
			if function_payload is None:
				continue
			name = str(function_payload.get("name", "")).strip()
			if not name:
				continue
			description = str(function_payload.get("description", ""))
			parameters = (
				function_payload.get("parameters")
				if isinstance(function_payload.get("parameters"), dict)
				else {}
			)
			required = (
				tuple(item for item in parameters.get("required", []) if isinstance(item, str))
				if isinstance(parameters, dict)
				else ()
			)
			properties = parameters.get("properties") if isinstance(parameters, dict) else {}
			canonical_tools.append(
				Tool(
					name=name,
					description=description,
					parameters=properties if isinstance(properties, dict) else {},
					required=required,
					input_schema=parameters,
				)
			)
		return canonical_tools if canonical_tools else None
