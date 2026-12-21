# -*- coding: utf-8 -*-
"""Known LiteRT-LM model definitions.

Each entry describes a model available for download from Hugging Face.
Models are gated — they require the ``gated`` flag to indicate a Hugging
Face login may be needed.  Non-gated models can be downloaded anonymously.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

from ..core.translation import _


LiteRTBackend = Literal["cpu", "gpu", "npu"]
LiteRTPreferredBackend = Literal["cpu", "gpu", "npu", "universal"]


@dataclass(frozen=True)
class ModelVariant:
	"""A specific build of a LiteRT model targeting a particular platform.

	A single HuggingFace repo may contain multiple ``.litertlm`` files —
	each compiled with a different backend (CPU, GPU/WebGPU, Intel NPU,
	etc.).  This dataclass describes one such variant.

	Attributes:
	    variant_id: Short identifier (e.g. ``"cpu"``, ``"gpu"``,
	        ``"intel-lnl"``).  Used as a key for variant selection.
	    friendly_name: Universal short name used everywhere — server
	        import ID, config value, UI row ID, chat model field.
	        e.g. ``"gemma-4-e2b-gpu"``.  Must be unique across all
	        models and variants.
	    filename: Name of the ``.litertlm`` file inside the repo
	        (e.g. ``"gemma-4-E2B-it-gpu.litertlm"``).
	    display_label: Human-readable label for the variant shown in
	        the UI (e.g. ``"GPU (D3D12)"``).
	    preferred_backend: Preferred runtime backend for this exact artifact.
	    backends: Backend support explicitly verified for this artifact. Empty
	        means the repository does not identify the supported backend set.
	    backend_target: SoC or device target for hardware-specific variants.
	    size_hint_human: Human-readable size (e.g. ``"~2.1 GB"``).
	    description: Short description of this variant.
	    vision: Override for the parent model's ``vision`` flag.
	        ``None`` (default) inherits from the parent
	        :class:`LiteRTModelDef`.  Set ``False`` for GPU/text-only
	        builds of vision-language models (they lack the vision
	        encoder section).
	    thinking: Override for the parent model's ``thinking`` flag.
	        ``None`` (default) inherits from the parent.
	"""

	variant_id: str
	friendly_name: str
	filename: str
	display_label: str = ""
	preferred_backend: LiteRTPreferredBackend = "cpu"
	size_hint_human: str = ""
	description: str = ""
	vision: bool | None = None
	thinking: bool | None = None
	# Explicitly confirmed support; empty means the repository does not state it.
	backends: tuple[LiteRTBackend, ...] = ()
	# SoC or device target for platform-specific builds (for example, Intel PTL).
	backend_target: str = ""


@dataclass(frozen=True)
class LiteRTModelDef:
	"""Description of a downloadable LiteRT-LM model.

	Attributes:
	    model_id: Hugging Face repo id (used only for download URLs).
	    friendly_name: Universal short name used everywhere — server
	        import ID, config value, UI row ID, chat model field.
	        e.g. ``"gemma-4-e2b"`` for single-file models.  Must be
	        unique across all models.
	    filename: Name of the primary ``.litertlm`` file.  When
	        ``variants`` is non-empty this is the default/CPU variant
	        and the exact artifact filename inside the Hugging Face repo.
	    display_name: Human-readable label shown in the UI.
	    description: Short summary of the model.
	    size_hint_human: Human-readable size (e.g. ``"~2.1 GB"``).
	    gated: Whether the model requires Hugging Face authentication.
	    vision: Whether the model supports image (vision) input.
	    thinking: Whether the model supports reasoning/thinking tokens
	        (e.g. via ``<think>`` tags in the output).
	    mtp: Whether the model supports Multi-Token Prediction (MTP)
	        speculative decoding for faster generation.
	    priority: Display ordering — lower = more recommended.
	        Values ≤ 50 are shown in the "Recommended" group.
	    license_: SPDX license identifier.
	    preferred_backend: Preferred backend for the primary artifact.
	    variants: Tuple of :class:`ModelVariant` entries describing
	        platform-specific builds.  When empty the model has a
	        single file (``filename``).
	    backends: Backends verified for this primary artifact; empty if the
	        repository does not identify them.
	    backend_target: Hardware target for a platform-specific primary file.
	    cache_filename: Optional unique local filename when multiple
	        repositories publish an artifact with the same filename.
	"""

	model_id: str
	friendly_name: str
	filename: str
	display_name: str
	description: str = ""
	size_hint_human: str = ""
	gated: bool = False
	vision: bool = False
	thinking: bool = False
	mtp: bool = False
	priority: int = 100
	license_: str = "apache-2.0"
	preferred_backend: LiteRTPreferredBackend = "universal"
	variants: tuple[ModelVariant, ...] = ()
	cache_filename: str = ""
	backends: tuple[LiteRTBackend, ...] = ()
	backend_target: str = ""

	@property
	def local_filename(self) -> str:
		"""Unique local cache name, distinct from the repository artifact if needed."""
		return self.cache_filename or self.filename

	# ── Derived properties ──────────────────────────────────────

	@property
	def has_variants(self) -> bool:
		"""``True`` when this model defines multiple platform builds."""
		return len(self.variants) > 0

	@property
	def all_filenames(self) -> tuple[str, ...]:
		"""Every ``.litertlm`` filename across all variants + primary."""
		names = [self.filename]
		names.extend(v.filename for v in self.variants)
		return tuple(dict.fromkeys(names))  # deduplicate, preserve order

	def get_variant(self, variant_id: str) -> ModelVariant | None:
		"""Return the variant with *variant_id*, or ``None``."""
		for v in self.variants:
			if v.variant_id == variant_id:
				return v
		return None

	def recommended_variant(self) -> ModelVariant | None:
		"""Return the best variant for the current hardware.

		On GPU-capable machines returns the first GPU variant;
		otherwise the first CPU variant.  Returns ``None`` when
		the model has no variants declared.
		"""
		if not self.variants:
			return None
		if has_gpu():
			for v in self.variants:
				if v.preferred_backend == "gpu":
					return v
		for v in self.variants:
			if v.preferred_backend == "cpu":
				return v
		return self.variants[0]



# ── Gemma 4 family (litert-community) ─────────────────────────────

# Gemma 4 E2B variants (from: litert-community/gemma-4-E2B-it-litert-lm)
_GEMMA4_E2B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("cpu", "gemma-4-e2b-cpu", "gemma-4-E2B-it.litertlm", _("CPU (XNNPACK)"),
		"cpu", "~2.1 GB",
		_("Optimised for CPU inference via XNNPACK. Full multimodal: vision + audio + text."),
		vision=True, backends=("cpu", "gpu")),
	ModelVariant("gpu", "gemma-4-e2b-gpu", "gemma-4-E2B-it-gpu.litertlm", _("GPU (WebGPU / D3D12)"),
		"gpu", "~1.9 GB",
		_("Accelerated via WebGPU on Direct3D 12. Text-only — no vision encoder."),
		vision=False, backends=("gpu",)),
	ModelVariant("web", "gemma-4-e2b-web", "gemma-4-E2B-it-web.litertlm", _("Web (WebGPU)"),
		"gpu", "~1.9 GB",
		_("WebGPU build for browser-based runtimes. Text-only — no vision encoder."),
		vision=False, backends=("gpu",), backend_target="Web"),
	ModelVariant("intel-lnl", "gemma-4-e2b-intel-lnl", "gemma-4-E2B-it_intel_LNL.litertlm", _("Intel Lunar Lake (NPU)"),
		"npu", "~2.8 GB",
		_("Intel Lunar Lake NPU-accelerated build."), backend_target="Intel Lunar Lake", backends=("npu",),
		vision=False),
	ModelVariant("intel-ptl", "gemma-4-e2b-intel-ptl", "gemma-4-E2B-it_intel_PTL.litertlm", _("Intel Panther Lake (NPU)"),
		"npu", "~2.8 GB",
		_("Intel Panther Lake NPU-accelerated build."), backend_target="Intel Panther Lake", backends=("npu",),
		vision=False),
	ModelVariant("tensor-g5", "gemma-4-e2b-tensor-g5", "gemma-4-E2B-it_Google_Tensor_G5.litertlm", _("Google Tensor G5 (NPU)"),
		"npu", "", _("Google Tensor G5-targeted NPU build."), backend_target="Google Tensor G5", backends=("npu",)),
	ModelVariant("tensor-g6", "gemma-4-e2b-tensor-g6", "gemma-4-E2B-it_Google_Tensor_G6.litertlm", _("Google Tensor G6 (NPU)"),
		"npu", "", _("Google Tensor G6-targeted NPU build."), backend_target="Google Tensor G6", backends=("npu",)),
	ModelVariant("qualcomm-qcs8275", "gemma-4-e2b-qualcomm-qcs8275", "gemma-4-E2B-it_Qualcomm_QCS8275.litertlm", _("Qualcomm QCS8275 (NPU)"),
		"npu", "", _("Qualcomm QCS8275-targeted NPU build."), backend_target="Qualcomm QCS8275", backends=("npu",)),
)

GEMMA_4_E2B = LiteRTModelDef(
	model_id="litert-community/gemma-4-E2B-it-litert-lm",
	friendly_name="gemma-4-e2b",
	filename="gemma-4-E2B-it.litertlm",
	display_name="Gemma 4 E2B (2.6B)",
	description=_("Google Gemma 4 E2B — 2.6B parameter instruction-tuned vision-language model in LiteRT-LM format."),
	size_hint_human="~2.1 GB",
	gated=False,
	vision=True,
	thinking=True,
	priority=10,
	preferred_backend="cpu",
	mtp=True,
	variants=_GEMMA4_E2B_VARIANTS,
	backends=("cpu", "gpu"),
)

# Gemma 4 E4B variants (from: litert-community/gemma-4-E4B-it-litert-lm)
_GEMMA4_E4B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("cpu", "gemma-4-e4b-cpu", "gemma-4-E4B-it.litertlm", _("CPU (XNNPACK)"),
		"cpu", "~3.7 GB",
		_("Optimised for CPU inference via XNNPACK. Full multimodal: vision + audio + text."),
		backends=("cpu", "gpu"),
		vision=True),
	ModelVariant("gpu", "gemma-4-e4b-gpu", "gemma-4-E4B-it-gpu.litertlm", _("GPU (WebGPU / D3D12)"),
		"gpu", "~3.0 GB",
		_("Accelerated via WebGPU on Direct3D 12. Text-only — no vision encoder."),
		backends=("gpu",),
		vision=False),
	ModelVariant("web", "gemma-4-e4b-web", "gemma-4-E4B-it-web.litertlm", _("Web (WebGPU)"),
		"gpu", "~3.0 GB",
		_("WebGPU build for browser-based runtimes. Text-only — no vision encoder."),
		backends=("gpu",),
		vision=False),
)

GEMMA_4_E4B = LiteRTModelDef(
	model_id="litert-community/gemma-4-E4B-it-litert-lm",
	friendly_name="gemma-4-e4b",
	filename="gemma-4-E4B-it.litertlm",
	display_name="Gemma 4 E4B (4.7B)",
	description=_("Google Gemma 4 E4B — 4.7B parameter instruction-tuned vision-language model in LiteRT-LM format."),
	size_hint_human="~3.5 GB",
	gated=False,
	vision=True,
	thinking=True,
	priority=20,
	preferred_backend="cpu",
	variants=_GEMMA4_E4B_VARIANTS,
	backends=("cpu", "gpu"),
)

# Gemma 4 12B variants (from: litert-community/gemma-4-12B-it-litert-lm)
_GEMMA4_12B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("cpu", "gemma-4-12b-cpu", "gemma-4-12B-it.litertlm", _("CPU (XNNPACK)"),
		"cpu", "~6.5 GB",
		_("Optimised for CPU inference via XNNPACK."), backends=("cpu",)),
	ModelVariant("gpu", "gemma-4-12b-gpu", "gemma-4-12B-it-gpu.litertlm", _("GPU (WebGPU / D3D12)"),
		"gpu", "~6.0 GB",
		_("Accelerated via WebGPU on Direct3D 12."), backends=("gpu",)),
	ModelVariant("web", "gemma-4-12b-web", "gemma-4-12B-it-web.litertlm", _("Web (WebGPU)"),
		"gpu", "~6.0 GB",
		_("WebGPU build for browser-based runtimes."), backends=("gpu",)),
	ModelVariant("intel-ptl", "gemma-4-12b-intel-ptl", "gemma4-12B-it-Intel_PTL_NPU.litertlm", _("Intel Panther Lake (NPU)"),
		"npu", "", _("Intel Panther Lake-targeted NPU build."), backend_target="Intel Panther Lake", backends=("npu",)),
)

GEMMA_4_12B = LiteRTModelDef(
	model_id="litert-community/gemma-4-12B-it-litert-lm",
	friendly_name="gemma-4-12b",
	filename="gemma-4-12B-it.litertlm",
	display_name="Gemma 4 12B",
	description=_("Google Gemma 4 12B — large instruction-tuned model for desktop use, text+audio, 32K context, Apache 2.0."),
	size_hint_human="~6.6 GB",
	gated=False,
	vision=False,
	thinking=True,
	priority=50,
	preferred_backend="cpu",
	variants=_GEMMA4_12B_VARIANTS,
	backends=("cpu",),
)

# ── Community models ─────────────────────────────────────────────

# PeppX variants (from: PeppX/gemma-4-e2b-uncensored-litertlm)
_PEPPX_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("max", "peppx-uncensored-max", "gemma-4-E2B-it-Uncensored-MAX.litertlm", _("MAX (FP32)"),
		"gpu", "~2.5 GB",
		_("Full-precision uncensored fine-tune."), backends=("cpu", "gpu", "npu")),
	ModelVariant("int4", "peppx-uncensored-int4", "gemma4_uncensored_INT4_8192.litertlm", _("INT4 (8K context)"),
		"cpu", "~2.6 GB",
		_("INT4 quantized with 8192 context window.")),
)

PEPPX_UNCENSORED = LiteRTModelDef(
	model_id="PeppX/gemma-4-e2b-uncensored-litertlm",
	friendly_name="peppx-uncensored",
	filename="gemma-4-E2B-it-Uncensored-MAX.litertlm",
	display_name="Gemma 4 E2B Uncensored",
	description=_("Community uncensored fine-tune of Gemma 4 E2B — text-only (vision stripped), 2.37 GB, 32K context, Apache 2.0."),
	size_hint_human="~2.4 GB",
	gated=False,
	vision=False,
	priority=100,
	preferred_backend="gpu",
	variants=_PEPPX_VARIANTS,
)

# ── Qwen3 family (litert-community, ungated) ──────────────────────

# Qwen3 0.6B variants (from: litert-community/Qwen3-0.6B)
_QWEN3_0_6B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("base", "qwen3-0.6b-base", "Qwen3-0.6B.litertlm", _("Dynamic INT8"),
		"cpu", "~614 MB",
		_("Dynamic INT8 weights with float KV cache; 4K context."), backends=("cpu", "gpu")),
	ModelVariant("dynamic", "qwen3-0.6b-dynamic", "Qwen3-0.6B_dynamic_wi4b32_afp32.litertlm", _("Dynamic INT4 (AFP32)"),
		"cpu", "~344 MB",
		_("Dynamic weight INT4 with asymmetric FP32 activations."), backends=("cpu", "gpu")),
	ModelVariant("mediatek-mt6993", "qwen3-0.6b-mediatek-mt6993", "Qwen3-0.6B.mediatek.mt6993.litertlm", _("MediaTek MT6993 (NPU)"),
		"npu", "~992 MB", _("A16W8 artifact targeted to the MediaTek MT6993 NPU."),
		backend_target="MediaTek MT6993", backends=("npu",)),
)

QWEN3_0_6B = LiteRTModelDef(
	model_id="litert-community/Qwen3-0.6B",
	friendly_name="qwen3-0.6b",
	filename="Qwen3-0.6B.litertlm",
	display_name="Qwen3 0.6B",
	description=_("Alibaba Qwen3 0.6B — tiny efficient model, dynamic INT8, 4K context, 586 MB, Apache 2.0."),
	size_hint_human="~586 MB",
	gated=False,
	vision=False,
	thinking=True,
	priority=30,
	preferred_backend="cpu",
	variants=_QWEN3_0_6B_VARIANTS,
	backends=("cpu", "gpu"),
)

# Qwen3 1.7B variants (from: litert-community/Qwen3-1.7B)
_QWEN3_1_7B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("base", "qwen3-1.7b-base", "Qwen3_1.7B.litertlm", _("Base (FP32)"),
		"cpu", "~2.1 GB",
		_("Full-precision base model.")),
	ModelVariant("dynamic", "qwen3-1.7b-dynamic", "Qwen3-1.7B_dynamic_wi4b32_afp32.litertlm", _("Dynamic INT4 (AFP32)"),
		"cpu", "~977 MB",
		_("Dynamic weight INT4 with asymmetric FP32 activations.")),
)

QWEN3_1_7B = LiteRTModelDef(
	model_id="litert-community/Qwen3-1.7B",
	friendly_name="qwen3-1.7b",
	filename="Qwen3_1.7B.litertlm",
	display_name="Qwen3 1.7B",
	description=_("Alibaba Qwen3 1.7B — lightweight instruction model, dynamic INT8, 2.1 GB, Apache 2.0."),
	size_hint_human="~2.1 GB",
	gated=False,
	vision=False,
	thinking=True,
	priority=30,
	preferred_backend="cpu",
	variants=_QWEN3_1_7B_VARIANTS,
)

# Qwen3 4B variants (from: litert-community/Qwen3-4B)
_QWEN3_4B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("int4", "qwen3-4b-int4", "qwen3_4b_mixed_int4.litertlm", _("Mixed INT4"),
		"cpu", "~2.7 GB",
		_("Mixed INT4 quantized, balanced performance/size.")),
	ModelVariant("int8", "qwen3-4b-int8", "qwen3_4b_channelwise_int8_float32kv.litertlm", _("Channelwise INT8 (FP32 KV)"),
		"cpu", "~5.7 GB",
		_("Channelwise INT8 with FP32 KV cache for higher quality.")),
)

QWEN3_4B = LiteRTModelDef(
	model_id="litert-community/Qwen3-4B",
	friendly_name="qwen3-4b",
	filename="qwen3_4b_mixed_int4.litertlm",
	display_name="Qwen3 4B",
	description=_("Alibaba Qwen3 4B — balanced model, mixed INT4, 2.5 GB, competitive with Gemma 4 E4B, Apache 2.0."),
	size_hint_human="~2.5 GB",
	gated=False,
	vision=False,
	thinking=True,
	priority=20,
	preferred_backend="cpu",
	variants=_QWEN3_4B_VARIANTS,
)

# Qwen3 8B variants (from: litert-community/Qwen3-8B)
_QWEN3_8B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("int4", "qwen3-8b-int4", "qwen3_8b_mixed_int4.litertlm", _("Mixed INT4"),
		"cpu", "~4.9 GB",
		_("Mixed INT4 quantized, good desktop performance.")),
	ModelVariant("int8", "qwen3-8b-int8", "qwen3_8b_channelwise_int8_float32kv.litertlm", _("Channelwise INT8 (FP32 KV)"),
		"cpu", "~8.3 GB",
		_("Channelwise INT8 with FP32 KV cache for higher quality.")),
)

QWEN3_8B = LiteRTModelDef(
	model_id="litert-community/Qwen3-8B",
	friendly_name="qwen3-8b",
	filename="qwen3_8b_mixed_int4.litertlm",
	display_name="Qwen3 8B",
	description=_("Alibaba Qwen3 8B — large desktop model, mixed INT4, 4.7 GB, strong reasoning, Apache 2.0."),
	size_hint_human="~4.7 GB",
	gated=False,
	vision=False,
	thinking=True,
	priority=50,
	preferred_backend="cpu",
	variants=_QWEN3_8B_VARIANTS,
)

# Qwen3 14B variants (from: litert-community/Qwen3-14B)
_QWEN3_14B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant("int4", "qwen3-14b-int4", "qwen3_14b_mixed_int4.litertlm", _("Mixed INT4"),
		"cpu", "~8.7 GB",
		_("Mixed INT4 quantized, largest Qwen3 for desktop.")),
	ModelVariant("int8", "qwen3-14b-int8", "qwen3_14b_channelwise_int8_float32kv.litertlm", _("Channelwise INT8 (FP32 KV)"),
		"cpu", "~14.9 GB",
		_("Channelwise INT8 with FP32 KV cache for best quality.")),
)

QWEN3_14B = LiteRTModelDef(
	model_id="litert-community/Qwen3-14B",
	friendly_name="qwen3-14b",
	filename="qwen3_14b_mixed_int4.litertlm",
	display_name="Qwen3 14B",
	description=_("Alibaba Qwen3 14B — largest Qwen3 for LiteRT-LM, mixed INT4, 8.3 GB, best quality, Apache 2.0."),
	size_hint_human="~8.3 GB",
	gated=False,
	vision=False,
	thinking=True,
	priority=100,
	preferred_backend="cpu",
	variants=_QWEN3_14B_VARIANTS,
)

_QWEN4_35B_A3B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant(
		"q2",
		"qwen4-35b-a3b-q2",
		"qwen4-35b-a3b-q2.litertlm",
		_("Q2 compact (20.5 GiB)"),
		"gpu",
		"~20.5 GB",
		_("~2.4 bpw, 128K default / 1M max context; fits 16 GB RAM or 16 GB RTX GPUs. Requires LiteRT-LM 0.21.0+."),
		vision=True,
		thinking=True,
		backends=("gpu", "npu"),
	),
	ModelVariant(
		"q3",
		"qwen4-35b-a3b-q3",
		"qwen4-35b-a3b-q3.litertlm",
		_("Q3 balanced (24.9 GiB)"),
		"gpu",
		"~24.9 GB",
		_("~3.4 bpw, 256K default / 1M max context; best for 24 GB RAM or 24 GB RTX laptops. Requires LiteRT-LM 0.21.0+."),
		vision=True,
		thinking=True,
		backends=("gpu", "npu"),
	),
	ModelVariant(
		"q4",
		"qwen4-35b-a3b-q4",
		"qwen4-35b-a3b.litertlm",
		_("Q4 standard (27.4 GiB)"),
		"gpu",
		"~27.4 GB",
		_("~4.1 bpw, 256K default / 1M max context; best for 32 GB+ RAM or 24 GB RTX GPUs. Requires LiteRT-LM 0.21.0+."),
		vision=True,
		thinking=True,
		backends=("gpu", "npu"),
	),
)

QWEN4_35B_A3B = LiteRTModelDef(
	model_id="litert-community/Qwen4-35B-A3B",
	friendly_name="qwen4-35b-a3b",
	filename="qwen4-35b-a3b-q2.litertlm",
	display_name="Qwen4 35B-A3B",
	description=_("Qwen4 35B-A3B MoE — 768px vision, thinking, tool calling, 128K–1M context, Apache 2.0. Requires LiteRT-LM 0.21.0+ (GPU / NVIDIA TensorRT-RTX NPU)."),
	size_hint_human="~20.5 GB",
	gated=False,
	vision=True,
	thinking=True,
	priority=60,
	license_="apache-2.0",
	preferred_backend="gpu",
	backends=("gpu", "npu"),
	variants=_QWEN4_35B_A3B_VARIANTS,
)

# ── Vision-language community models ────────────────────────────────
# Primary artifacts and backend-specific alternatives verified against the
# Hugging Face repository listings (2026-11-25). Keep filenames exact: LiteRT-LM
# imports one .litertlm container per model registration.

def _vision_model(
	model_id: str,
	friendly_name: str,
	filename: str,
	display_name: str,
	description: str,
	size_hint_human: str,
	*,
	priority: int,
	license_: str = "apache-2.0",
	thinking: bool = False,
	cache_filename: str = "",
	variants: tuple[ModelVariant, ...] = (),
	backends: tuple[LiteRTBackend, ...] = (),
	preferred_backend: LiteRTPreferredBackend = "universal",
) -> LiteRTModelDef:
	return LiteRTModelDef(
		model_id=model_id,
		friendly_name=friendly_name,
		filename=filename,
		display_name=display_name,
		description=description,
		size_hint_human=size_hint_human,
		vision=True,
		thinking=thinking,
		priority=priority,
		license_=license_,
		cache_filename=cache_filename,
		variants=variants,
		backends=backends,
		preferred_backend=preferred_backend,
	)


_QWEN35_0_8B_VARIANTS: tuple[ModelVariant, ...] = (
	ModelVariant(
		"cpu-text-v0190",
		"qwen3-5-vl-0-8b-cpu-text-v0190",
		"Qwen3.5-0.8B_int8.litertlm",
		_("CPU text build (LiteRT-LM 0.19)"),
		"cpu",
		"",
		_("Text-only CPU build for LiteRT-LM 0.19.x."),
		vision=False,
		backends=("cpu",),
	),
	ModelVariant(
		"gpu-text-v0190",
		"qwen3-5-vl-0-8b-gpu-text-v0190",
		"Qwen3.5-0.8B_int8_gpu_composite_v0190.litertlm",
		_("GPU text build (LiteRT-LM 0.19)"),
		"gpu",
		"",
		_("GPU-optimized text-only build; requires LiteRT-LM 0.19.0 or newer."),
		vision=False,
		backends=("gpu",),
	),
)


VISION_COMMUNITY_MODELS: tuple[LiteRTModelDef, ...] = (
	_vision_model("litert-community/LFM3-VL-2B-LiteRT", "lfm3-vl-2b",
		"LFM3-VL-2B_int4.litertlm", "LFM3-VL 2B",
		_("General image understanding and visual reasoning; fixed 512×512 input, 2,048-token context."),
		"~1.93 GB", thinking=True, priority=35, license_="lfm-open-license-v1.0"),
	_vision_model("litert-community/WeVisOne-VL-4B", "wevisone-vl-4b",
		"WeVisOne-VL-4B_int4.litertlm", "WeVisOne-VL 4B",
		_("Visual question answering, grounding, object counting and localization."),
		"~3.27 GB", priority=55),
	_vision_model("litert-community/WeVisOne-VL-2B", "wevisone-vl-2b",
		"WeVisOne-VL-2B_int8.litertlm", "WeVisOne-VL 2B",
		_("Compact visual question answering, grounding, object counting and localization."),
		"~2.71 GB", priority=40),
	_vision_model("litert-community/MiniCPM-V-4.7-1B", "minicpm-v-4-7-1b",
		"MiniCPM-V-4.7-1B-VL_int8.litertlm", "MiniCPM-V 4.7 1B",
		_("Compact single-image understanding; int8 vision encoder and decoder, 4,096-token context."),
		"~2.06 GB", priority=30),
	_vision_model("litert-community/LFM2.5-VL-3B", "lfm2-5-vl-3b",
		"LFM2.5-VL-3B_int4_fixB.litertlm", "LFM2.5-VL 3B",
		_("General image question answering; use the repaired fixB artifact for the image-position adapter."),
		"~2.19 GB", priority=50, license_="lfm-open-license-v1.0"),
	_vision_model("litert-community/LFM2.5-VL-1.6B", "lfm2-5-vl-1-6b",
		"LFM2.5-VL-1.6B_int4_fixB.litertlm", "LFM2.5-VL 1.6B",
		_("Smaller general image-description model; use the repaired fixB artifact for the image-position adapter."),
		"~1.21 GB", priority=35, license_="lfm-open-license-v1.0"),
	_vision_model("litert-community/LFM2.5-VL-450M", "lfm2-5-vl-450m",
		"LFM2.5-VL-450M_int4_fixB.litertlm", "LFM2.5-VL 450M",
		_("Very small image-question model for low-memory devices; use the repaired fixB artifact."),
		"~0.38 GB", priority=25, license_="lfm-open-license-v1.0"),
	_vision_model("litert-community/North-Micro-Vision-Instruct", "north-micro-vision-2-4b",
		"North-Micro-Vision-Instruct_int4.litertlm", "North Micro Vision 2.4B",
		_("Multilingual image understanding and visual question answering; int4 build."),
		"~2.04 GB", priority=45),
	_vision_model("litert-community/Qwen2-VL-2B", "qwen2-vl-2b",
		"Qwen2-VL-2B.litertlm", "Qwen2-VL 2B",
		_("General image question answering and description with dynamic-resolution vision."),
		"~1.66 GB", priority=35),
	_vision_model("litert-community/Ovis2.5-2B", "ovis2-5-2b",
		"Ovis2.5-2B.litertlm", "Ovis 2.5 2B",
		_("General image understanding and visual question answering; 2,048-token context."),
		"~2.00 GB", priority=45),
	_vision_model("litert-community/InternVL3_5-4B", "internvl3-5-4b",
		"model.litertlm", "InternVL 3.5 4B",
		_("Higher-capacity general visual reasoning; 2,048-token context."),
		"~2.79 GB", priority=55, cache_filename="InternVL3_5-4B-model.litertlm"),
	_vision_model("litert-community/InternVL3_5-2B", "internvl3-5-2b",
		"model.litertlm", "InternVL 3.5 2B",
		_("Compact general image understanding; 2,048-token context."),
		"~1.50 GB", priority=40, cache_filename="InternVL3_5-2B-model.litertlm"),
	_vision_model("litert-community/InternVL3_5-1B", "internvl3-5-1b",
		"model.litertlm", "InternVL 3.5 1B",
		_("Lightweight general image understanding; 2,048-token context."),
		"~0.76 GB", priority=30, cache_filename="InternVL3_5-1B-model.litertlm"),
	_vision_model("litert-community/InternVL3-2B", "internvl3-2b",
		"InternVL3-2B.litertlm", "InternVL 3 2B",
		_("General image question answering with a Qwen2.5-based decoder; 2,048-token context."),
		"~1.33 GB", priority=35),
	_vision_model("litert-community/InternVL3-1B", "internvl3-1b",
		"InternVL3-1B.litertlm", "InternVL3 1B",
		_("Small, fast general image question answering; 2,048-token context."),
		"~0.69 GB", priority=25),
	_vision_model("litert-community/SmolVLM2-2.2B", "smolvlm2-2-2b",
		"SmolVLM2-2.2B.litertlm", "SmolVLM2 2.2B",
		_("General image question answering and description; single image per conversation recommended."),
		"~1.41 GB", priority=40),
	_vision_model("litert-community/SmolVLM2-500M", "smolvlm2-500m",
		"SmolVLM2-500M.litertlm", "SmolVLM2 500M",
		_("Very small general image question answering model for low-memory devices."),
		"~0.34 GB", priority=20),
	_vision_model("litert-community/LLaVA-OneVision-0.5B", "llava-onevision-0-5b",
		"LLaVA-OneVision-0.5B.litertlm", "LLaVA OneVision 0.5B",
		_("Lightweight single-image question answering; accented and non-ASCII tokenization fixed in current artifact."),
		"~0.77 GB", priority=35),
	_vision_model("litert-community/Mage-VL", "mage-vl-4-7b",
		"Mage-VL.litertlm", "Mage-VL 4.7B",
		_("General image description and visual question answering; 2,048-token context."),
		"~2.62 GB", priority=50),
	_vision_model("litert-community/Qwen3.5-0.8B", "qwen3-5-vl-0-8b",
		"Qwen3.5-0.8B-VL_int8.litertlm", "Qwen3.5 0.8B Vision",
		_("Lightweight hybrid vision-language model; text-and-image input, Apache 2.0."),
		"~1.21 GB", thinking=True, priority=25, variants=_QWEN35_0_8B_VARIANTS,
		backends=("cpu", "gpu"), preferred_backend="universal"),
	_vision_model("litert-community/Qwen3.5-2B", "qwen3-5-vl-2b",
		"Qwen3.5-2B-VL_int8.litertlm", "Qwen3.5 2B Vision",
		_("Hybrid vision-language model with a larger decoder; text-and-image input, Apache 2.0."),
		"~2.94 GB", thinking=True, priority=40),
)


# ── All known models (full catalog) ─────────────────────────────────

ALL_MODELS: tuple[LiteRTModelDef, ...] = (
	GEMMA_4_E2B,
	GEMMA_4_E4B,
	PEPPX_UNCENSORED,
	GEMMA_4_12B,
	QWEN3_0_6B,
	QWEN3_1_7B,
	QWEN3_4B,
	QWEN3_8B,
	QWEN3_14B,
	QWEN4_35B_A3B,
) + VISION_COMMUNITY_MODELS

# CPU-only models — GPU models excluded for size/compatibility.
# This is the default recommended set; call :func:`recommended_models`
# for a hardware-aware filtered list.
KNOWN_MODELS: tuple[LiteRTModelDef, ...] = (
	GEMMA_4_E2B,
	GEMMA_4_E4B,
	QWEN3_0_6B,
	QWEN3_1_7B,
	QWEN3_4B,
)


def lookup_catalog_friendly_name(name: str) -> tuple[LiteRTModelDef, ModelVariant | None] | None:
	"""Resolve only exact runtime IDs from the static catalog.

	Friendly IDs and exact repository IDs are recognized. Filename aliases are
	intentionally excluded because imported models commonly reuse them.
	"""
	lowered = str(name or "").lower().strip()
	for model in ALL_MODELS:
		if model.friendly_name.lower() == lowered or model.model_id.lower() == lowered:
			return model, None
		for variant in model.variants:
			if variant.friendly_name.lower() == lowered:
				return model, variant
	return None


def download_url(model: LiteRTModelDef, variant_filename: str | None = None) -> str:
	"""Direct download URL for a model file from Hugging Face.

	When *variant_filename* is given and differs from *model.filename*,
	returns the URL for that variant file in the same repo.
	"""
	filename = variant_filename if variant_filename else model.filename
	return f"https://huggingface.co/{model.model_id}/resolve/main/{quote(filename, safe='')}"


# ── Hardware detection ──────────────────────────────────────────────


def _detect_gpu_available() -> bool:
	"""Return ``True`` if a usable GPU is detected on this system."""
	# Try CUDA first (NVIDIA).
	try:
		import ctypes  # noqa: F811

		cuda = ctypes.cdll.LoadLibrary("cudart64_12.dll")
		result = cuda.cudaGetDeviceCount(ctypes.byref(ctypes.c_int(0)))
		if result == 0:
			return True
	except OSError:
		pass

	# Try Vulkan (works for AMD / Intel Arc / NVIDIA).
	try:
		import ctypes

		ctypes.cdll.LoadLibrary("vulkan-1.dll")
		return True
	except OSError:
		pass

	return False


# Cache hardware detection — import-time probe is cheap.
_HAS_GPU: bool | None = None


def has_gpu() -> bool:
	"""Check GPU availability (cached)."""
	global _HAS_GPU  # pylint: disable=global-statement
	if _HAS_GPU is None:
		_HAS_GPU = _detect_gpu_available()
	return _HAS_GPU


def recommended_models() -> tuple[LiteRTModelDef, ...]:
	"""Return models recommended for the current hardware.

	On GPU-capable machines this includes larger GPU-targeted models;
	on CPU-only machines it returns the conservative CPU set.
	"""
	def supports(model: LiteRTModelDef, backend: LiteRTBackend) -> bool:
		if backend in model.backends or model.preferred_backend == backend:
			return True
		return any(
			backend in variant.backends or variant.preferred_backend == backend
			for variant in model.variants
		)

	if has_gpu():
		return tuple(
			m for m in ALL_MODELS
			if (supports(m, "cpu") or supports(m, "gpu") or m.preferred_backend == "universal")
			and m.priority <= 60
		)
	return tuple(m for m in ALL_MODELS if supports(m, "cpu") or m.preferred_backend == "universal")


def catalog_backend_overrides() -> dict[str, LiteRTBackend]:
	"""Return fixed backends keyed by exact registered artifact ID.

	The primary artifact uses the model friendly name; backend variants use their
	variant friendly names. Artifacts with a single verified backend use that
	backend. Multi-backend artifacts preserve the provider-wide user preference;
	artifacts without verified backend support do not get an override.
	"""
	result: dict[str, LiteRTBackend] = {}
	for model in ALL_MODELS:
		if len(model.backends) == 1:
			result[model.friendly_name] = model.backends[0]
		for variant in model.variants:
			if len(variant.backends) == 1:
				result[variant.friendly_name] = variant.backends[0]
	return result


def effective_capabilities_for(
	model: LiteRTModelDef,
	variant: ModelVariant | None = None,
) -> tuple[str, ...]:
	"""Return the effective capabilities tuple for *model*, optionally
	overridden by *variant*.

	When *variant* is provided and has ``vision`` or ``thinking`` set to a
	non-``None`` value, the variant's flag takes precedence over the
	parent model's flag.  This is critical for GPU/text-only variants of
	vision-language models (e.g. ``gemma-4-E2B-it-gpu.litertlm`` lacks a
	vision encoder).

	Args:
	    model: The parent model definition.
	    variant: An optional specific variant to check overrides for.
	Returns:
	    A tuple of capability strings sorted alphabetically.
	"""
	# Base text capabilities — all LiteRT-LM models support these.
	caps: list[str] = ["completion", "chat", "streaming", "text_input", "text_output"]

	# Vision: variant override → model default.
	vision_flag = model.vision
	if variant is not None and variant.vision is not None:
		vision_flag = variant.vision
	if vision_flag:
		caps.extend(("vision", "image_input"))

	# Thinking: variant override → model default.  This is a capability
	# declaration; the user's enabled/disabled preference is stored separately.
	thinking_flag = model.thinking
	if variant is not None and variant.thinking is not None:
		thinking_flag = variant.thinking
	if thinking_flag:
		caps.append("thinking")

	# Multi-Token Prediction (MTP) — model-level only, no variant override.
	if model.mtp:
		caps.append("mtp")

	return tuple(sorted(caps))


def build_import_candidates(definition: LiteRTModelDef | object | None) -> list[str]:
	"""Return an ordered list of filenames to try for import.

	GPU variants come first on GPU-capable hardware, then CPU variants,
	then the primary file.  This ensures the best available variant is
	imported automatically.
	"""
	if definition is None or not hasattr(definition, "has_variants"):
		primary = getattr(definition, "filename", "") if definition is not None else ""
		return [primary] if primary else []

	primary = getattr(definition, "filename", "")
	variants: tuple[ModelVariant, ...] = getattr(definition, "variants", ())
	if not variants:
		return [primary] if primary else []

	gpu_files: list[str] = []
	cpu_files: list[str] = []

	for v in variants:
		fn = getattr(v, "filename", "")
		if not fn:
			continue
		pf: str = getattr(v, "preferred_backend", "cpu")
		if pf == "gpu":
			gpu_files.append(fn)
		elif pf == "cpu":
			cpu_files.append(fn)

	if has_gpu():
		result = gpu_files + cpu_files
	else:
		result = cpu_files + gpu_files

	if primary and primary not in result:
		result.append(primary)
	return result if result else ([primary] if primary else [])


_build_import_candidates = build_import_candidates

