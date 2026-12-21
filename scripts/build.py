# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
from importlib.machinery import EXTENSION_SUFFIXES
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
HOST_DIR = ROOT_DIR / "nvda_ui_host"
HOST_DESTINATION = ROOT_DIR / "addon" / "globalPlugins" / "AI-assistant" / "ui_host" / "nvda_ui_host.exe"
MCP_MANAGER_DIR = ROOT_DIR / "mcp_client_prototype"
MCP_MANAGER_DESTINATION = ROOT_DIR / "addon" / "globalPlugins" / "AI-assistant" / "mcp_manager.exe"
ADDON_LIB_DIR = ROOT_DIR / "addon" / "globalPlugins" / "AI-assistant" / "lib"
NPM_EXECUTABLE = "npm.cmd" if os.name == "nt" else "npm"
NPM_LOCK_STAMP = HOST_DIR / "node_modules" / ".nvda-package-lock.sha256"


@dataclass(frozen=True)
class ExtensionSpec:
	name: str
	crate_dir: Path


PYO3_EXTENSIONS: tuple[ExtensionSpec, ...] = (
	ExtensionSpec("memory_engine", ROOT_DIR / "memory_engine"),
	ExtensionSpec("llm_client", ROOT_DIR / "llm_client"),
	ExtensionSpec("embedding_engine", ROOT_DIR / "embedding_engine"),
	ExtensionSpec("runtime_supervisor", ROOT_DIR / "runtime_supervisor"),
)
PYO3_EXTENSION_MAP: dict[str, ExtensionSpec] = {spec.name: spec for spec in PYO3_EXTENSIONS}
ONLY_CHOICES: tuple[str, ...] = (
	"all",
	"webui",
	"host",
	"mcp_manager",
	*(spec.name for spec in PYO3_EXTENSIONS),
	"worker_bundle",
)

# Exact artifact paths reported by `cargo build --message-format=json-render-diagnostics`.
_BUILT_ARTIFACTS: dict[tuple[str, str], Path] = {}


def project_build_command(*arguments: str) -> list[str]:
	"""Use the locked project environment regardless of SCons' interpreter."""
	uv = shutil.which("uv")
	if uv is None:
		raise RuntimeError("Install uv, run uv sync --locked, and build with uv run scons")
	return [
		uv,
		"run",
		"--locked",
		"--project",
		str(ROOT_DIR),
		"python",
		str(ROOT_DIR / "scripts" / "build.py"),
		*arguments,
	]


def reexec_in_project_environment() -> int | None:
	if Path(sys.prefix).resolve() == (ROOT_DIR / ".venv").resolve() or os.environ.get("NVDA_AI_BUILD_UV_CHILD") == "1":
		return None
	environment = os.environ.copy()
	environment["NVDA_AI_BUILD_UV_CHILD"] = "1"
	print("Selecting the pinned uv build environment.", flush=True)
	return subprocess.run(project_build_command(*sys.argv[1:]), cwd=ROOT_DIR, env=environment).returncode


def _sha256_file(path: Path) -> str:
	digest = hashlib.sha256()
	with path.open("rb") as handle:
		for chunk in iter(lambda: handle.read(65536), b""):
			digest.update(chunk)
	return digest.hexdigest()


def _cargo_build_args(*, manifest_path: Path | None = None, release: bool, json_messages: bool = False) -> list[str]:
	"""Return reproducible Cargo build arguments for every native component."""
	args = ["cargo", "build"]
	if manifest_path is not None:
		args.extend(["--manifest-path", str(manifest_path)])
	if release:
		args.append("--release")
	if json_messages:
		args.append("--message-format=json-render-diagnostics")
	# Native binaries are shipped in the addon; never silently resolve a
	# different dependency graph in CI or on a release builder.
	args.append("--locked")
	return args


def _workspace_target_dir() -> Path:
	configured = os.environ.get("CARGO_TARGET_DIR")
	if configured:
		path = Path(configured)
		return path if path.is_absolute() else (ROOT_DIR / path)
	return ROOT_DIR / "target"


def _candidate_artifact_paths(filename: str, *, release: bool, legacy_crate_dir: Path | None = None) -> list[Path]:
	profile = "release" if release else "debug"
	target_dirs = [_workspace_target_dir()]
	if legacy_crate_dir is not None:
		target_dirs.append(legacy_crate_dir / "target")
	candidates: list[Path] = []
	for target_dir in target_dirs:
		candidates.append(target_dir / profile / filename)
		if os.name == "nt":
			candidates.append(target_dir / "x86_64-pc-windows-msvc" / profile / filename)
	return candidates


def _run_cargo_build(
	*,
	args: list[str],
	cwd: Path,
	env: dict[str, str],
	artifact_name: str,
	artifact_kind: str,
	release: bool,
) -> Path | None:
	"""Run Cargo and return the exact compiled artifact path from JSON output."""
	profile = "release" if release else "debug"
	expected_ext = ".exe" if artifact_kind == "bin" and os.name == "nt" else _cdylib_suffix() if artifact_kind == "cdylib" else ""
	process = subprocess.Popen(
		args,
		cwd=cwd,
		env=env,
		stdout=subprocess.PIPE,
		text=True,
		encoding="utf-8",
		errors="replace",
	)
	matched: Path | None = None
	assert process.stdout is not None
	for line in process.stdout:
		line = line.strip()
		if not line.startswith("{"):
			continue
		try:
			message = json.loads(line)
		except json.JSONDecodeError:
			continue
		if message.get("reason") != "compiler-artifact":
			continue
		target = message.get("target") or {}
		kinds = target.get("kind") or []
		if target.get("name") != artifact_name or artifact_kind not in kinds:
			continue
		for raw_path in message.get("filenames") or []:
			path = Path(raw_path)
			if path.is_file() and (not expected_ext or path.suffix.casefold() == expected_ext.casefold()):
				matched = path
	returncode = process.wait()
	if returncode != 0:
		raise subprocess.CalledProcessError(returncode, args)
	if matched is not None:
		_BUILT_ARTIFACTS[(artifact_name, profile)] = matched
	return matched


def _resolve_artifact(
	*,
	artifact_name: str,
	filename: str,
	release: bool,
	legacy_crate_dir: Path | None = None,
) -> Path:
	profile = "release" if release else "debug"
	built = _BUILT_ARTIFACTS.get((artifact_name, profile))
	if built is not None and built.is_file():
		return built
	for candidate in _candidate_artifact_paths(filename, release=release, legacy_crate_dir=legacy_crate_dir):
		if candidate.is_file():
			return candidate
	raise FileNotFoundError(
		f"Built artifact {filename!r} for profile {profile!r} not found under {_workspace_target_dir()}."
	)


def _cdylib_filename(name: str) -> str:
	if os.name == "nt":
		return f"{name}.dll"
	if sys.platform == "darwin":
		return f"lib{name}.dylib"
	return f"lib{name}.so"


def _cdylib_suffix() -> str:
	if os.name == "nt":
		return ".dll"
	if sys.platform == "darwin":
		return ".dylib"
	return ".so"


def build_webui() -> None:
	package_json = HOST_DIR / "package.json"
	if not package_json.exists():
		return

	node_modules = HOST_DIR / "node_modules"
	lockfile = HOST_DIR / "package-lock.json"
	lock_hash = _sha256_file(lockfile) if lockfile.is_file() else None
	stamped_hash = NPM_LOCK_STAMP.read_text(encoding="utf-8").strip() if NPM_LOCK_STAMP.is_file() else None
	if not node_modules.exists() or (lock_hash is not None and stamped_hash != lock_hash):
		print("Installing NVDA UI host WebView dependencies: npm ci")
		subprocess.run([NPM_EXECUTABLE, "ci"], cwd=HOST_DIR, check=True)
		if lock_hash is not None and node_modules.is_dir():
			NPM_LOCK_STAMP.write_text(lock_hash + "\n", encoding="utf-8")

	print("Building NVDA UI host WebView assets: npm run build:webui")
	subprocess.run([NPM_EXECUTABLE, "run", "build:webui"], cwd=HOST_DIR, check=True)


def _filter_host_rustflags(environment: dict[str, str]) -> dict[str, str]:
	filtered_environment = environment.copy()
	rustflags = filtered_environment.get("RUSTFLAGS", "")
	if rustflags:
		filtered_tokens: list[str] = []
		tokens = rustflags.split()
		i = 0
		while i < len(tokens):
			token = tokens[i]
			if token == "-C" and i + 1 < len(tokens):
				next_token = tokens[i + 1]
				if next_token == "lto" or next_token.startswith("lto="):
					i += 2
					continue
				if next_token.startswith("embed-bitcode="):
					i += 2
					continue
				filtered_tokens.extend([token, next_token])
				i += 2
				continue
			if token.startswith("-Clto") or token.startswith("-Cembed-bitcode"):
				i += 1
				continue
			filtered_tokens.append(token)
			i += 1
		filtered_environment["RUSTFLAGS"] = " ".join(filtered_tokens)
	return filtered_environment


def _filtered_rust_environment() -> dict[str, str]:
	return _filter_host_rustflags(os.environ)


def _pyo3_rust_environment() -> dict[str, str]:
	env = _filtered_rust_environment()
	env.setdefault("PYO3_PYTHON", sys.executable)
	# PyO3 0.23.x caps at Python 3.13; allow forward compat via stable ABI.
	env["PYO3_USE_ABI3_FORWARD_COMPATIBILITY"] = "1"
	return env


def build_host(*, release: bool = True) -> None:
	args = _cargo_build_args(
		manifest_path=HOST_DIR / "Cargo.toml",
		release=release,
		json_messages=True,
	)
	print("Building NVDA UI host:", " ".join(args))
	_run_cargo_build(
		args=args,
		cwd=HOST_DIR,
		env=_filtered_rust_environment(),
		artifact_name="nvda_ui_host",
		artifact_kind="bin",
		release=release,
	)


def install_host_binary(*, release: bool = True, allow_existing_install: bool = False) -> None:
	try:
		target_exe = _resolve_artifact(
			artifact_name="nvda_ui_host",
			filename="nvda_ui_host.exe" if os.name == "nt" else "nvda_ui_host",
			release=release,
			legacy_crate_dir=HOST_DIR,
		)
	except FileNotFoundError:
		if allow_existing_install and HOST_DESTINATION.exists():
			print(f"Using existing installed host binary at {HOST_DESTINATION}")
			return
		raise

	HOST_DESTINATION.parent.mkdir(parents=True, exist_ok=True)
	shutil.copy2(target_exe, HOST_DESTINATION)
	print(f"Copied host binary to {HOST_DESTINATION}")


def install_host_assets() -> None:
	source_assets = HOST_DIR / "assets"
	if not source_assets.exists():
		raise FileNotFoundError(
			f"Host asset directory not found: {source_assets}. "
			"Create the assets and rebuild the host."
		)

	destination_assets = HOST_DESTINATION.parent / "assets"
	if destination_assets.exists():
		shutil.rmtree(destination_assets)
	shutil.copytree(source_assets, destination_assets)
	print(f"Copied host assets to {destination_assets}")


def build_mcp_manager(*, release: bool = True) -> None:
	args = _cargo_build_args(
		manifest_path=MCP_MANAGER_DIR / "Cargo.toml",
		release=release,
		json_messages=True,
	)
	args.extend(("--bin", "mcp_manager"))
	print("Building Rust MCP manager:", " ".join(args))
	_run_cargo_build(
		args=args,
		cwd=ROOT_DIR,
		env=_filtered_rust_environment(),
		artifact_name="mcp_manager",
		artifact_kind="bin",
		release=release,
	)


def install_mcp_manager(*, release: bool, allow_existing_install: bool = False) -> None:
	try:
		built = _resolve_artifact(
			artifact_name="mcp_manager",
			filename="mcp_manager.exe" if os.name == "nt" else "mcp_manager",
			release=release,
			legacy_crate_dir=MCP_MANAGER_DIR,
		)
	except FileNotFoundError:
		if allow_existing_install and MCP_MANAGER_DESTINATION.is_file():
			print(f"Using existing MCP manager at {MCP_MANAGER_DESTINATION}")
			return
		raise
	MCP_MANAGER_DESTINATION.parent.mkdir(parents=True, exist_ok=True)
	shutil.copy2(built, MCP_MANAGER_DESTINATION)
	print(f"Copied Rust MCP manager to {MCP_MANAGER_DESTINATION}")


def _find_existing_extension(name: str) -> Path | None:
	for suffix in EXTENSION_SUFFIXES:
		matches = list(ADDON_LIB_DIR.glob(f"{name}*{suffix}"))
		if matches:
			return matches[0]
	return None


def build_pyo3_extension(spec: ExtensionSpec, *, release: bool = True) -> None:
	args = _cargo_build_args(
		manifest_path=spec.crate_dir / "Cargo.toml",
		release=release,
		json_messages=True,
	)
	print(f"Building {spec.name}:", " ".join(args))
	_run_cargo_build(
		args=args,
		cwd=ROOT_DIR,
		env=_pyo3_rust_environment(),
		artifact_name=spec.name,
		artifact_kind="cdylib",
		release=release,
	)


def install_pyo3_extension(spec: ExtensionSpec, *, release: bool, allow_existing_install: bool = False) -> None:
	try:
		built_extension = _resolve_artifact(
			artifact_name=spec.name,
			filename=_cdylib_filename(spec.name),
			release=release,
			legacy_crate_dir=spec.crate_dir,
		)
	except FileNotFoundError:
		if allow_existing_install:
			existing_extension = _find_existing_extension(spec.name)
			if existing_extension is not None:
				print(f"Using existing installed {spec.name} extension at {existing_extension}")
				return
		raise

	ADDON_LIB_DIR.mkdir(parents=True, exist_ok=True)
	for suffix in EXTENSION_SUFFIXES:
		for stale_extension in ADDON_LIB_DIR.glob(f"{spec.name}*{suffix}"):
			stale_extension.unlink(missing_ok=True)

	destination_name = f"{spec.name}.pyd" if os.name == "nt" else built_extension.name.removeprefix("lib")
	destination_path = ADDON_LIB_DIR / destination_name
	shutil.copy2(built_extension, destination_path)
	print(f"Copied {spec.name} extension to {destination_path}")


def build_memory_engine(*, release: bool = True) -> None:
	build_pyo3_extension(PYO3_EXTENSION_MAP["memory_engine"], release=release)


def install_memory_engine_extension(*, release: bool, allow_existing_install: bool = False) -> None:
	install_pyo3_extension(PYO3_EXTENSION_MAP["memory_engine"], release=release, allow_existing_install=allow_existing_install)


def build_embedding_engine(*, release: bool = True) -> None:
	build_pyo3_extension(PYO3_EXTENSION_MAP["embedding_engine"], release=release)


def install_embedding_engine_extension(*, release: bool, allow_existing_install: bool = False) -> None:
	install_pyo3_extension(PYO3_EXTENSION_MAP["embedding_engine"], release=release, allow_existing_install=allow_existing_install)


def build_llm_client(*, release: bool = True) -> None:
	build_pyo3_extension(PYO3_EXTENSION_MAP["llm_client"], release=release)


def install_llm_client_extension(*, release: bool, allow_existing_install: bool = False) -> None:
	install_pyo3_extension(PYO3_EXTENSION_MAP["llm_client"], release=release, allow_existing_install=allow_existing_install)


def build_runtime_supervisor(*, release: bool = True) -> None:
	build_pyo3_extension(PYO3_EXTENSION_MAP["runtime_supervisor"], release=release)


def install_runtime_supervisor_extension(*, release: bool, allow_existing_install: bool = False) -> None:
	install_pyo3_extension(PYO3_EXTENSION_MAP["runtime_supervisor"], release=release, allow_existing_install=allow_existing_install)


def main() -> int:
	parser = argparse.ArgumentParser(description="Build and install Rust artifacts for the NVDA AI Assistant add-on.")
	parser.add_argument("--debug", action="store_true", help="Build Rust artifacts using debug mode.")
	parser.add_argument("--install-only", action="store_true", help="Copy existing built artifacts without rebuilding them.")
	parser.add_argument(
		"--only",
		choices=ONLY_CHOICES,
		default="all",
		help="Build and install only the selected component.",
	)
	args = parser.parse_args()
	release = not args.debug
	only = args.only

	try:
		reexecuted = reexec_in_project_environment()
		if reexecuted is not None:
			return reexecuted
		from build_worker_bundle import build_worker_bundle, validate_build_environment

		needs_python_env = only in {"all", "worker_bundle", *PYO3_EXTENSION_MAP}
		if needs_python_env and not args.install_only:
			validate_build_environment()

		if only in {"all", "webui"}:
			build_webui()

		if not args.install_only:
			if only in {"all", "host"}:
				build_host(release=release)
			if only in {"all", "mcp_manager"}:
				build_mcp_manager(release=release)
			for spec in PYO3_EXTENSIONS:
				if only in {"all", spec.name}:
					build_pyo3_extension(spec, release=release)

		if only in {"all", "host"}:
			install_host_binary(release=release, allow_existing_install=args.install_only)
			install_host_assets()
		if only in {"all", "mcp_manager"}:
			install_mcp_manager(release=release, allow_existing_install=args.install_only)
		for spec in PYO3_EXTENSIONS:
			if only in {"all", spec.name}:
				install_pyo3_extension(spec, release=release, allow_existing_install=args.install_only)
		if only in {"all", "worker_bundle"}:
			build_worker_bundle(allow_existing=args.install_only)
	except Exception as error:
		print(f"Rust artifact build failed: {error}")
		return 1

	return 0


if __name__ == "__main__":
	raise SystemExit(main())
