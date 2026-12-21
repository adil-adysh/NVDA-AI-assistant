"""Share the add-on gettext translator without importing NVDA in runtime modules."""
from __future__ import annotations

import builtins
from collections.abc import Callable


_addon_translator: Callable[[str], str] | None = None


def register_translator(translator: Callable[[str], str] | None) -> None:
	"""Register the gettext function installed by NVDA for this add-on."""
	global _addon_translator
	_addon_translator = translator


def _(message: str) -> str:
	translator = _addon_translator or getattr(builtins, "_", None)
	return translator(message) if callable(translator) else message
