# LiteRT-LM artifact metadata and context-limit feedback

LiteRT-LM 0.19.1 rejects `describe --json`. Its installed `describe.py` reads `litert_lm.ModelInfo` and formats the result for humans. A probe using the bundled Python emitted JSON for the installed LFM3 artifact with `max_context_tokens: 2048`, `dynamic_context: false`, and text and vision modalities. Use the same API in a small add-on-owned probe. Parsing the pinned CLI report is a fallback option if the API cannot be used in a future bundle.

## 1. Inspect the exact artifact

- Add a LiteRT worker job and typed result for local artifact inspection. Launch the bundled runtime Python in a bounded, cancellable subprocess from the existing worker CLI execution boundary. Pass the resolved artifact path as a separate argument. The probe imports `ModelInfo`, verifies it describes an LLM, and emits a versioned JSON object with a positive context limit or null, dynamic-context state, and declared input modalities. Keep diagnostics on stderr. It does not start an inference engine or contact Hugging Face.
- Schedule inspection after verified catalog download and after local and Hugging Face import. Inspect already registered files on demand, including before the active model's first managed launch. Reuse the worker job lane, cancellation, and generation fences. Keep file and IPC work off the NVDA event thread.
- Cache successful results by artifact identity alongside the pinned runtime and result schema versions. Reuse the existing download digest when available. For other local files use the resolved path, size, and high-resolution modification time. Revalidate before publishing results. Registration IDs map to the inspected artifact and do not serve as cache keys. Replacement and deletion invalidate the mapping. Missing, cancelled, malformed, or unsupported metadata stays unknown and can be retried.

## 2. Apply one effective context limit

- Add a shared Python resolver for desired context and verified artifact metadata. Preserve the user's requested setting and derive the effective value separately. For a verified fixed-context model use the smaller of the requested value and its artifact limit. Keep declared dynamic context distinct and verify its semantics through the bundled runtime before treating its reported value as a hard ceiling.
- Use the resolver when building the LiteRT server's per-model `max_num_tokens`, even when the model inherits the global setting. Include the effective value in the existing startup identity. If startup imports a cached model, use the known artifact metadata before generating config for inference.
- Expose the verified limit through LiteRT `ProviderModelInfo.context_window` for fixed models. Reuse prompt budgeting in one-shot use cases and chat. In the shared context resolver, compare the model capacity against the explicit pin or global setting so a lower global value still applies. Reserve output and formatting overhead within the effective window.
- Show the verified cap and effective value in Model Configure. Reject new fixed-model overrides above the cap with an accessible, model-specific explanation. An existing oversized value or a high global default can remain saved, and runtime uses the effective cap. Metadata-unknown selections remain usable.

## 3. Explain oversized input

- Recognize the specific LiteRT-LM context-overflow error in both streaming and non-streaming paths in the adapter. Pass a typed error with model name, input count, limit, and original cause to the error presenter. Use the same user-facing explanation for preflight budget failures and preserve the distinction between an estimate and the server's token count.
- For page summary, offer a shorter selection or a model with a larger context. Use chat-appropriate guidance for conversation overflow. Keep the original error in diagnostics. Fail an oversized whole-page summary explicitly so a partial result cannot be mistaken for coverage of the full page.

## Verification

- Worker tests cover the JSON contract, fixed and dynamic metadata, missing or malformed fields, cancellation, and a model replaced while inspection is in flight.
- Model and UI tests cover a 32,768 request capped by a 2,048 artifact, a lower explicit or global value, unknown metadata, and replacement under the same registration ID. Confirm both generated JSON and prompt budgeting use the effective value.
- Request tests cover streaming and non-streaming server rejection and a preflight rejection that never sends inference. Verify message counts and guidance, and that unrelated errors retain existing presentation.
- Packaged-worker smoke tests use the installed fixed-context LFM3 artifact to assert probe output and generated config. A short inference should pass and an oversized summary should produce the actionable message. Run Ruff and the Python suite. No host protocol change is required for the existing native Model Configure dialog.
