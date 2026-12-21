# -*- coding: utf-8 -*-
# Intentional structural mirror of the other use cases: spec definitions
# follow the same shape by design (R0801).
# pylint: disable=duplicate-code
from __future__ import annotations

import logging
from collections.abc import Callable

from ..core.translation import _
from ..context.pipeline import ContextPipeline
from ..context.types import ExtractionIntent, ForegroundImageRequest, PageTextRequest, PromptContext
from ..service.llm import LLMService
from .base import UseCase
from .types import UseCaseResult, UseCaseSpec

logger = logging.getLogger(__name__)


class OpenChatUseCase(UseCase):
	@property
	def spec(self) -> UseCaseSpec:
		return UseCaseSpec(
			id="open_chat",
			description=_("Open a blank chat session."),
			extraction_intent=ExtractionIntent(),
			prompt_key="chat",
			tools=(),
			requires_input=False,
		)

	def execute(
		self,
		context_pipeline: ContextPipeline | None,
		llm_service: LLMService,
		emit: Callable[[str, str], None] | None = None,
		**kwargs: object,
	) -> UseCaseResult:
		provider = "unknown"
		model = "unknown"
		return UseCaseResult(
			success=True,
			initial_text=kwargs.get("initial_text"),
			initial_image_base64=kwargs.get("initial_image_base64"),
			message=_("Chat window ready"),
			prompt_context=PromptContext(
				use_case_id=self.spec.id,
				facts={},
				text=kwargs.get("initial_text"),
				image_base64=kwargs.get("initial_image_base64"),
				metadata={"prompt_key": self.spec.prompt_key},
			),
			metadata={
				"provider": provider,
				"model": model,
				"prompt_key": self.spec.prompt_key,
			},
		)


class OpenChatWithPageContentUseCase(UseCase):
	@property
	def spec(self) -> UseCaseSpec:
		return UseCaseSpec(
			id="open_chat_with_page_content",
			description=_("Open chat about the current page."),
			extraction_intent=ExtractionIntent(requests=(
				PageTextRequest(),
			)),
			prompt_key="chat_with_page_context",
			tools=(),
			requires_input=True,
			context_policy="query_retrieval",
			context_token_budget=4500,
		)

	def execute(
		self,
		context_pipeline: ContextPipeline | None,
		llm_service: LLMService,
		emit: Callable[[str, str], None] | None = None,
		**kwargs: object,
	) -> UseCaseResult:
		if emit is not None:
			emit("collecting_context", _("Collecting page content..."))
		prompt_context = None
		try:
			prompt_context = self.collect_prompt_context(
				context_pipeline,
				emit=emit,
			)
		# Opening the chat must never fail because context collection did
		# (e.g. the focused window is not a document with extractable text).
		except Exception as error:  # pylint: disable=broad-exception-caught
			logger.warning(
				"open_chat_with_page_content context collection failed: %s", error,
				exc_info=True,
			)
		if emit is not None:
			emit("building_prompt", _("Building chat prompt..."))

		provider = getattr(prompt_context, "provider", None) or "unknown"
		model = getattr(prompt_context, "model", None) or "unknown"
		return UseCaseResult(
			success=True,
			initial_text=kwargs.get("page_content") if isinstance(kwargs.get("page_content"), str) else None,
			message=_("Chat window ready"),
			prompt_context=prompt_context,
			metadata={
				"provider": provider,
				"model": model,
				"prompt_key": self.spec.prompt_key,
			},
		)


class OpenChatWithScreenshotUseCase(UseCase):
	@property
	def spec(self) -> UseCaseSpec:
		return UseCaseSpec(
			id="open_chat_with_screenshot",
			description=_("Open chat with a screenshot attached."),
			extraction_intent=ExtractionIntent(requests=(
				ForegroundImageRequest(),
			)),
			prompt_key="chat_with_image_context",
			tools=(),
			requires_input=True,
		)

	def execute(
		self,
		context_pipeline: ContextPipeline | None,
		llm_service: LLMService,
		emit: Callable[[str, str], None] | None = None,
		**kwargs: object,
	) -> UseCaseResult:
		if emit is not None:
			emit("collecting_context", _("Collecting screenshot context..."))
		prompt_context = None
		try:
			prompt_context = self.collect_prompt_context(context_pipeline, emit=emit)
		# Opening the chat must never fail because the screenshot could not
		# be captured (e.g. screen curtain active, no usable window bounds).
		except Exception as error:  # pylint: disable=broad-exception-caught
			logger.warning(
				"open_chat_with_screenshot context collection failed: %s", error,
				exc_info=True,
			)
		if emit is not None:
			emit("building_prompt", _("Building chat prompt..."))

		initial_text = kwargs.get("initial_text")
		image_base64 = kwargs.get("image_base64")
		if prompt_context is not None:
			image_base64 = prompt_context.image_base64 or image_base64
			if not initial_text:
				initial_text = "Describe this screenshot."

		provider = getattr(prompt_context, "provider", None) or "unknown"
		model = getattr(prompt_context, "model", None) or "unknown"
		return UseCaseResult(
			success=True,
			initial_text=initial_text,
			initial_image_base64=image_base64,
			message=_("Chat window ready"),
			prompt_context=prompt_context,
			metadata={
				"provider": provider,
				"model": model,
				"prompt_key": self.spec.prompt_key,
			},
		)
