# -*- coding: utf-8 -*-
from __future__ import annotations

import addonHandler
from ..core.translation import register_translator

# NVDA installs the add-on's gettext functions in the calling module, not in builtins.
addonHandler.initTranslation()
register_translator(globals().get("_"))

from .application import AIAssistantApplication
from .controller import GlobalPlugin
from .types import PluginServices

__all__ = [
	"AIAssistantApplication",
	"GlobalPlugin",
	"PluginServices",
]
