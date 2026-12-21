# Build customizations
# Change this file instead of sconstruct or manifest files, whenever possible.

from site_scons.site_tools.NVDATool.typings import AddonInfo, BrailleTables, SymbolDictionaries

# Since some strings in `addon_info` are translatable,
# we need to include them in the .po files.
# Gettext recognizes only strings given as parameters to the `_` function.
# To avoid initializing translations in this module we simply import a "fake" `_` function
# which returns whatever is given to it as an argument.
from site_scons.site_tools.NVDATool.utils import _


# Add-on information variables
addon_info = AddonInfo(
	# add-on Name/identifier, internal for NVDA
	addon_name="AIAssistant",
	# Add-on summary/title, usually the user visible name of the add-on
	# Translators: Summary/title for this add-on
	# to be shown on installation and add-on information found in add-on store
	addon_summary=_("AI assistant"),
	# Add-on description
	# Translators: Long description to be shown for this add-on on add-on information found in add-on store
	addon_description=_(
		"""
NVDA AI Assistant adds AI-powered summaries, chat, screenshot understanding, and contextual interaction directly into NVDA.

Features include:

* page and document summaries
* image and screenshot description
* persistent chat conversations
* page content and screenshot attachment
* runtime provider and model switching
* support for Ollama, OpenAI-compatible APIs, Gemini, LiteRT-LM, and advanced HF-only llama.cpp presets
* provider enable/disable and per-model sampling settings

The add-on includes a WebView-based chat interface with streaming responses, conversation history, and contextual workflows designed for NVDA users.
	"""
	),
	# version
	addon_version="0.16.0",
	# Brief changelog for this version
	# Translators: what's new content for this add-on version to be shown in the add-on store
	addon_changelog=_(
		"""
	What's new since 0.13.1

	Added
	• press NVDA+Shift+A, then O for a page outline or G to correct spelling and grammar in the focused edit box
	• connect external MCP servers under Settings > MCP Servers and Tools (including NVDA MCP Bridge), search and preview tools, bulk-approve read-only tools, and limit tool calls per response
	• ask questions about the current page in chat with optional local embedding models (Manage Embedding Models) and automatic keyword fallback
	• copy chat responses as plain text or Markdown with the buttons or Alt+T and Alt+K
	• LiteRT-LM catalog now includes 21 vision-language models plus Qwen4 35B-A3B (Q2/Q3/Q4, vision, thinking, GPU/NPU), per-model backend overrides, inline download progress, and single-file Hugging Face imports
	• llama.cpp server support (advanced) with portable Hugging Face-only presets, read-only cache picker, speculative draft models, runtime options, and router-mode switching without restarting
	• assistant-layer phase announcements (loading, readiness, fetching), keypress feedback, Escape-to-cancel, clearer invalid-key hints, live llama.cpp state tags in M, and passive local server status in R

	Changed
	• upgraded LiteRT-LM runtime to 0.21.0; upgrade notice shows installed vs available versions, Settings explains GPU/NPU backends, and model details list verified supported backends
	• open Manage AI Providers from Settings or Tools > AI Assistant, combine Enabled state and Model status filters, and use separate Enable and Disable buttons
	• choose whether the active local server starts with NVDA or on first request, whether one-shot results are displayed or spoken, and control chat announcements and progress messages separately
	• Escape hides chat while requests continue; Stop response keeps partial answers; drafts and attachments stay preserved; think mode appears only for models that support it
	• llama.cpp preset manager translates runtime status, shows server running/loaded counts, and opens faster offline

	Fixed
	• llama.cpp reports failed model loads immediately, applies executable changes on the next start, and preserves model files and external servers when removing presets
	• LiteRT-LM applies saved settings with clean restarts, honors artifact context limits, and retries cleanup past locked or read-only files
	• preserved chat focus/caret and view titles, stripped thinking traces from proofreading, improved page chat passage ranking, labeled MCP search/filter controls, avoided duplicate readiness announcements, and improved UI host recovery
		"""
	),
	# Author(s)
	addon_author="adil shaikh <ah.shaikh97@gmail.com>",
	# URL for the add-on documentation support
	addon_url="https://github.com/adil-adysh/NVDA-AI-assistant",
	# URL for the add-on repository where the source code can be found
	addon_sourceURL="https://github.com/adil-adysh/NVDA-AI-assistant",
	# Documentation file name
	addon_docFileName="readme.html",
	# Minimum NVDA version supported (e.g. "2019.3.0", minor version is optional)
	addon_minimumNVDAVersion=2026.1,
	# Last NVDA version supported/tested (e.g. "2024.4.0", ideally more recent than minimum version)
	addon_lastTestedNVDAVersion=2026.1,
	# Add-on update channel (default is None, denoting stable releases,
	# and for development releases, use "dev".)
	# Do not change unless you know what you are doing!
	addon_updateChannel=None,
	# Add-on license such as GPL 2
	addon_license=None,
	# URL for the license document the ad-on is licensed under
	addon_licenseURL=None,
)

# Define the python files that are the sources of your add-on.
# These same files are also scanned for gettext message extraction.
pythonSources: list[str] = ["addon/globalPlugins/AI-assistant/**/*.py"]

# Files that contain strings for translation. Usually your python sources
i18nSources: list[str] = pythonSources + ["buildVars.py"]

# Files that will be ignored when building the nvda-addon file
# Paths are relative to the addon directory, not to the root directory of your addon sources.
# You can either list every file (using ""/") as a path separator,
# or use glob expressions.
excludedFiles: list[str] = [
	# Defence in depth: the bundle writer also rejects test artifacts
	# unconditionally, so these remain excluded if another packager consumes
	# this project configuration.
	# Paths are relative to the addon/ directory.
	"**/tests/**",
	"**/test/**",
	"**/fixtures/**",
	"**/.pytest_cache/**",
	"globalPlugins/AI-assistant/**/test_*.py",
	"globalPlugins/AI-assistant/**/*_test.py",
	"**/conftest.py",
	"**/pytest.ini",
	"**/__pycache__/**",
	"**/*.py[co]",
]

# Base language for the NVDA add-on
# If your add-on is written in a language other than english, modify this variable.
# For example, set baseLanguage to "es" if your add-on is primarily written in spanish.
# You must also edit .gitignore file to specify base language files to be ignored.
baseLanguage: str = "en"

# Markdown extensions for add-on documentation
# Most add-ons do not require additional Markdown extensions.
# If you need to add support for markup such as tables, fill out the below list.
# Extensions string must be of the form "markdown.extensions.extensionName"
# e.g. "markdown.extensions.tables" to add tables.
markdownExtensions: list[str] = []

# Custom braille translation tables
# If your add-on includes custom braille tables (most will not), fill out this dictionary.
# Each key is a dictionary named according to braille table file name,
# with keys inside recording the following attributes:
# displayName (name of the table shown to users and translatable),
# contracted (contracted (True) or uncontracted (False) braille code),
# output (shown in output table list),
# input (shown in input table list).
brailleTables: BrailleTables = {}

# Custom speech symbol dictionaries
# Symbol dictionary files reside in the locale folder, e.g. `locale\en`, and are named `symbols-<name>.dic`.
# If your add-on includes custom speech symbol dictionaries (most will not), fill out this dictionary.
# Each key is the name of the dictionary,
# with keys inside recording the following attributes:
# displayName (name of the speech dictionary shown to users and translatable),
# mandatory (True when always enabled, False when not.
symbolDictionaries: SymbolDictionaries = {}
