# LiteRT artifact backend refactor plan

## Goal

Route each catalog artifact to its declared LiteRT-LM backend while keeping the provider-wide backend as a fallback for imported or unspecified models. Display backend and hardware details for the exact artifact row.

## Verified runtime contract

The packaged LiteRT-LM version is 0.19.1. Its tagged `python/litert_lm_cli/config.py` defines a `backend` field on `ModelConfig`, stores configs by ID in `AppConfig.models`, and merges the matching model config over `default`. The official CLI configuration guide confirms `serve` resolves model-specific config using the OpenAI request's model ID.

HF file listings confirm backend-specific artifacts are separate `.litertlm` files. The E2B `NPU_Uncompiled` file is excluded because it is not a compiled model artifact ready for runtime import.

## Decisions

- Treat metadata on `LiteRTModelDef` as describing its primary artifact, not the family aggregate.
- Rename `platform_hint` to `preferred_backend`; retain a typed CPU/GPU/NPU/universal value and keep `backend_target` for device/SoC names.
- Build `models.<friendly_name>.backend` overrides only for artifacts with one verified backend; preserve the global backend choice for artifacts supporting multiple backends or lacking explicit backend verification.
- Preserve `default.backend` as the global fallback and stop changing it when a catalog model is activated.
- Render supported backends, preferred backend, and hardware target independently in the model description.
- Keep the existing model IDs, HF filenames, and user-facing row structure.

## Implementation and verification

1. Add failing tests for per-model backend config generation, catalog backend mapping, and activation leaving the global backend unchanged.
2. Implement the catalog metadata and runtime-config wiring in `litert_models.py`, `runtime/server.py`, `plugin/factory.py`, and `litert_manager.py`.
3. Run the focused provider tests, Ruff on changed files, and `git diff --check`; inspect the final diff for unrelated edits.
