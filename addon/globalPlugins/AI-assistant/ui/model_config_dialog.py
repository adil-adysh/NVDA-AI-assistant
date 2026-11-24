# -*- coding: utf-8 -*-
"""Model Configure dialog — per-model sampling parameters only.

Opened from the model manager for a **specific model** (provider and
model are passed in; the dialog never re-asks which provider or model
to configure).  Fields come from ``config.model_config.MODEL_CONFIG_FIELDS``
— the dialog is generic and data-driven, with no provider-ID branches.

The dialog answers *"how should this model generate responses?"*: each
sampling parameter (context window, temperature, top-k, top-p, max
tokens, repetition penalty) can be pinned for that model.  A checked
"Use default" box leaves a parameter unpinned, falling back to the
provider's global setting (for context/temperature/top-p/max tokens)
or off the wire entirely (for top-k/repetition penalty).  Only
parameters the user overrides are persisted; "Reset to defaults"
removes every override for the model.

Model availability, download, and active-model selection stay in the
model manager — this dialog never touches them.
"""

from __future__ import annotations

import builtins
import math
from collections.abc import Callable
from typing import cast

import wx
from gui import guiHelper
from gui.guiHelper import (
	LabeledControlHelper,
)
from logHandler import log

from ..config.model_config import (
	MODEL_CONFIG_FIELDS,
	MODEL_FIELD_BY_ID,
	ModelFieldSpec,
	ModelSamplingConfig,
	clear_model_sampling,
	effective_field_value,
	fallback_field_value,
	get_model_sampling,
	model_configure_title,
	set_model_sampling,
)
from ..config.settings import build_provider_config
from .task_runner import background_tasks


def _translate(message: str) -> str:
	return message


_ = cast(Callable[[str], str], getattr(builtins, "_", _translate))


def _base_sampling(provider_id: str) -> ModelSamplingConfig:
	"""Global fallback values for *provider_id* (from its YAML settings)."""
	config = build_provider_config(provider_id)
	return ModelSamplingConfig(
		num_ctx=config.num_ctx,
		temperature=config.generate_temperature,
		top_p=config.generate_top_p,
		max_tokens=config.generate_max_tokens,
	)


class ModelConfigureDialog(wx.Dialog):
	"""Generic per-model sampling configuration dialog."""

	def _sampling_fields(self):
		fields = (*MODEL_CONFIG_FIELDS, *getattr(self, "_extra_fields", ()))
		if self._provider_id == "litert-lm":
			return tuple(field for field in fields if field.id != "repeat_penalty")
		return fields

	def __init__(
		self,
		parent: wx.Window,
		provider_id: str,
		model_id: str,
		display_name: str,
		*,
		field_labels: dict[str, str] | None = None,
		extra_fields: tuple[ModelFieldSpec, ...] = (),
	) -> None:
		super().__init__(
			parent,
			title=_(model_configure_title(display_name)),
			style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
		)
		self._provider_id = provider_id
		self._model_id = model_id
		self._display_name = display_name
		self._field_labels = field_labels or {}
		self._extra_fields = extra_fields
		self._base = _base_sampling(provider_id)
		self._model_context_limit: int | None = None
		#: Per-field LabeledControlHelper keyed by spec.id.
		self._lch: dict[str, LabeledControlHelper] = {}
		self._use_default_cbs: dict[str, wx.CheckBox] = {}

		self._build_ui()
		self._populate_fields()
		if provider_id == "litert-lm":
			from ..providers.runtime.server import get_litert_supervisor

			background_tasks.submit(
				lambda _cancel: get_litert_supervisor().inspect_model_context(model_id),
				on_success=self._show_context_limit,
				is_alive=lambda: bool(self) and not self.IsBeingDeleted(),
			)

		# Keyboard routing: Enter triggers OK (save), Escape triggers Cancel.
		self.SetAffirmativeId(wx.ID_OK)
		self.SetEscapeId(wx.ID_CANCEL)
		# Intercept Enter in text fields to save the dialog (NVDA core pattern
		# from settingsDialogs._enterActivatesOk_ctrlSActivatesApply).
		self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)

		self.CentreOnScreen()
		# Ensure initial focus lands on the first enabled text field.
		self._set_initial_focus()

	# ------------------------------------------------------------------
	# UI construction
	# ------------------------------------------------------------------

	def _build_ui(self) -> None:
		main_sizer = wx.BoxSizer(wx.VERTICAL)
		s_helper = guiHelper.BoxSizerHelper(self, sizer=main_sizer)

		# TRANSLATORS: Label describing the sampling section of a model Configure dialog.
		section_label = wx.StaticText(
			self,
			label=_("Generation parameters for this model:"),
		)
		s_helper.addItem(section_label)

		# TRANSLATORS: Hint explaining the "Use default" checkboxes in a model Configure dialog.
		override_hint = wx.StaticText(
			self,
			label=_(
				'Check "Use default" to follow the provider\'s global '
				"setting for that parameter instead of overriding it here."
			),
		)
		s_helper.addItem(override_hint)
		if self._provider_id == "litert-lm":
			self._context_details = wx.StaticText(
				self, label=_("Saving a new context window restarts the running managed LiteRT-LM server."),
			)
			s_helper.addItem(self._context_details)

		for spec in self._sampling_fields():
			# Use NVDA's LabeledControlHelper so the label and text
			# control are properly associated for screen readers and
			# the label's enabled/disabled state tracks the control.
			label = self._field_labels.get(spec.id, spec.label)
			lch = LabeledControlHelper(self, label, wx.TextCtrl)
			# TRANSLATORS: Accessible name suffix for model config text fields.
			lch.control.SetName(_("{} value").format(label.rstrip(":")))

			# Each "Use default" checkbox gets a unique visible label
			# so screen readers can distinguish them instead of hearing
			# six identical "Use default checkbox" announcements.
			# NVDA core intentionally avoids && accelerators on labels
			# (they are a screen reader); keyboard access comes through
			# Tab navigation and Space to toggle.
			# TRANSLATORS: Checkbox that makes a sampling parameter follow the provider's global setting; {field} is the parameter name (e.g. "Temperature").
			cb_label = _("Use default for {field}").format(
				field=label.rstrip(":")
			)
			use_default_cb = wx.CheckBox(self, label=cb_label)
			use_default_cb.Bind(
				wx.EVT_CHECKBOX,
				lambda event, field_id=spec.id: self._on_toggle_use_default(field_id),
			)

			# Layout: [Label: TextCtrl] [Use default checkbox].
			row_sizer = wx.BoxSizer(wx.HORIZONTAL)
			row_sizer.Add(lch.sizer, proportion=1, flag=wx.ALIGN_CENTER_VERTICAL)
			row_sizer.Add(use_default_cb, flag=wx.ALIGN_CENTER_VERTICAL | wx.LEFT, border=12)
			s_helper.addItem(row_sizer, flag=wx.EXPAND)

			self._use_default_cbs[spec.id] = use_default_cb
			self._lch[spec.id] = lch

		# TRANSLATORS: Note shown in the model Configure dialog explaining the pinned-only fields.
		hint_label = wx.StaticText(
			self,
			label=_(
				"Top-k and repetition penalty apply to local backends "
				"(Ollama, LiteRT-LM); cloud providers may ignore them."
			),
		)
		s_helper.addItem(hint_label)

		# ── Reset / Save / Cancel ─────────────────────────────────
		button_sizer = guiHelper.ButtonHelper(wx.HORIZONTAL)
		# TRANSLATORS: Button that clears a model's pinned sampling settings.
		button_sizer.addButton(self, wx.ID_RESET, label="")
		button_sizer.addButton(self, wx.ID_OK, label="")
		button_sizer.addButton(self, wx.ID_CANCEL, label="")
		self.Bind(wx.EVT_BUTTON, self._on_reset, id=wx.ID_RESET)
		self.Bind(wx.EVT_BUTTON, self._on_save, id=wx.ID_OK)
		self.Bind(wx.EVT_BUTTON, self._on_cancel, id=wx.ID_CANCEL)
		s_helper.addDialogDismissButtons(button_sizer, separated=True)

		self.SetSizer(main_sizer)
		main_sizer.Fit(self)
		self.SetMinSize(self.scaleSize((500, -1)))

	def scaleSize(self, size: tuple[int, int]) -> wx.Size:
		return wx.Size(*size)

	def _set_initial_focus(self) -> None:
		"""Place keyboard focus on the first enabled text field.

		Called after CentreOnScreen so the dialog is visible before
		focus is assigned.  Falls back to the OK button when every
		field is disabled.
		"""
		for spec in self._sampling_fields():
			lch = self._lch.get(spec.id)
			if lch is not None and lch.control.IsEnabled():
				lch.control.SetFocus()
				return
		# All fields disabled: focus the OK button.
		ok_button = self.FindWindowById(wx.ID_OK)
		if ok_button is not None:
			ok_button.SetFocus()

	def _on_char_hook(self, evt: wx.KeyEvent) -> None:
		"""Intercept Enter in text fields to trigger OK (save).

		Matches the pattern used in NVDA core
		(SettingsDialog._enterActivatesOk_ctrlSActivatesApply).
		Without this, Enter inside a wx.TextCtrl would be swallowed by
		the control's own handling and never reach the dialog's default
		button.
		"""
		if evt.KeyCode in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			focused = self.FindFocus()
			if isinstance(focused, wx.TextCtrl):
				self.ProcessEvent(
					wx.CommandEvent(wx.wxEVT_COMMAND_BUTTON_CLICKED, wx.ID_OK)
				)
				return
		evt.Skip()

	def _populate_fields(self) -> None:
		"""Fill each field, reflecting the model's pinned state.

		Pinned parameters show their value with the "Use default" box
		unchecked and the box editable.  Unpinned parameters show the
		fallback value with the box checked and the box disabled.
		The LabeledControlHelper syncs the label enabled/disabled state
		automatically when the control is enabled/disabled.
		"""
		explicit = get_model_sampling(self._provider_id, self._model_id)
		for spec in self._sampling_fields():
			lch = self._lch.get(spec.id)
			use_default_cb = self._use_default_cbs.get(spec.id)
			if lch is None or use_default_cb is None:
				continue
			pinned = getattr(explicit, spec.id) is not None
			use_default_cb.Value = not pinned
			ctrl = lch.control
			if pinned:
				ctrl.Enable()
				ctrl.SetValue(
					_format_value(
						spec,
						effective_field_value(
							self._provider_id,
							self._model_id,
							self._base,
							spec.id,
						),
					)
				)
			else:
				ctrl.Disable()
				ctrl.SetValue(
					_format_value(
						spec,
						fallback_field_value(
							self._base,
							spec.id,
							MODEL_FIELD_BY_ID.get(spec.id),
						),
					)
				)

	def _on_toggle_use_default(self, field_id: str) -> None:
		"""Enable/disable the value box when the "Use default" box toggles.

		The LabeledControlHelper automatically syncs the label's enabled
		state with the control, so the label greys out when the field is
		disabled.
		"""
		lch = self._lch.get(field_id)
		use_default_cb = self._use_default_cbs.get(field_id)
		if lch is None or use_default_cb is None:
			return
		spec = MODEL_FIELD_BY_ID.get(field_id)
		if spec is None:
			return
		ctrl = lch.control
		if use_default_cb.Value:
			ctrl.Disable()
			ctrl.SetValue(
				_format_value(
					spec,
					fallback_field_value(self._base, field_id, spec),
				)
			)
		else:
			ctrl.Enable()
			ctrl.SetValue(
				_format_value(
					spec,
					effective_field_value(
						self._provider_id,
						self._model_id,
						self._base,
						field_id,
					),
				)
			)

	# ------------------------------------------------------------------
	# Field access
	# ------------------------------------------------------------------

	def _read_spec_value(self, spec: ModelFieldSpec) -> int | float | None:
		lch = self._lch.get(spec.id)
		if lch is None:
			return None
		raw = lch.control.GetValue().strip()
		if not raw:
			return None
		try:
			if spec.kind == "int":
				return int(raw)
			value = float(raw)
		except ValueError:
			return None
		if not math.isfinite(value):
			# NaN/Infinity must never be pinned — the generic validation
			# error in _draft_config reports this accessibly.
			return None
		return value

	def _show_context_limit(self, limit: int | None) -> None:
		self._model_context_limit = limit
		if limit is None:
			return
		configured = get_model_sampling(self._provider_id, self._model_id).num_ctx or self._base.num_ctx
		message = _("This model supports up to {limit} tokens.").format(limit=limit)
		if configured is not None and configured > limit:
			message += " " + _("The saved context window is capped at {limit} tokens.").format(limit=limit)
		self._context_details.SetLabel(message)
		self.Layout()

	def _draft_config(self) -> ModelSamplingConfig | None:
		"""Validate every overridden field and build the config to save.

		Fields whose "Use default" box is checked are left unpinned
		(``None``).  Returns ``None`` (after showing an accessible error)
		when any overridden field is empty or invalid.
		"""
		values: dict[str, int | float] = {}
		for spec in self._sampling_fields():
			use_default_cb = self._use_default_cbs.get(spec.id)
			if use_default_cb is not None and use_default_cb.Value:
				continue
			value = self._read_spec_value(spec)
			if value is None:
				wx.MessageBox(
					# TRANSLATORS: Error when a sampling field is empty or invalid; {label} is the field label.
					_("{} must be a valid number.").format(spec.label.rstrip(":")),
					_("Error"),
					wx.ICON_ERROR,
				)
				return None
			if spec.minimum is not None and value < spec.minimum:
				wx.MessageBox(
					# TRANSLATORS: Error when a sampling field is below its minimum; {label} is the field label and {minimum} the minimum value.
					_("{} must be at least {}.").format(spec.label.rstrip(":"), spec.minimum),
					_("Error"),
					wx.ICON_ERROR,
				)
				return None
			limit = getattr(self, "_model_context_limit", None)
			if spec.id == "num_ctx" and limit is not None and value > limit:
				saved = get_model_sampling(self._provider_id, self._model_id).num_ctx
				if value != saved:
					wx.MessageBox(
						_("This model supports up to {limit} tokens. Enter {limit} or fewer.").format(limit=limit),
						_("Context window too large"), wx.OK | wx.ICON_ERROR, parent=self,
					)
					return None
			values[spec.id] = value
		return ModelSamplingConfig(**values)

	# ------------------------------------------------------------------
	# Event handlers
	# ------------------------------------------------------------------

	def _on_reset(self, _event: wx.CommandEvent) -> None:
		try:
			# Broad catch is deliberate: a store failure is logged and the
			# dialog stays usable with its current values.
			# pylint: disable=broad-exception-caught
			clear_model_sampling(self._provider_id, self._model_id)
		except Exception as exc:
			log.error(
				"Failed to clear model settings for %s/%s: %s",
				self._provider_id,
				self._model_id,
				exc,
			)
		self._populate_fields()

	def _on_save(self, _event: wx.CommandEvent) -> None:
		config = self._draft_config()
		if config is None:
			return
		try:
			# Broad catch is deliberate: a persistence failure is reported
			# to the user and the dialog stays open for correction.
			# pylint: disable=broad-exception-caught
			set_model_sampling(self._provider_id, self._model_id, config)
		except Exception as exc:
			log.error(
				"Failed to save model settings for %s/%s: %s",
				self._provider_id,
				self._model_id,
				exc,
			)
			wx.MessageBox(
				# TRANSLATORS: Error shown when saving model configuration fails; {error} is the reason.
				_("Failed to save model settings: {}").format(exc),
				_("Error"),
				wx.ICON_ERROR,
			)
			return
		self.EndModal(wx.ID_OK)

	def _on_cancel(self, _event: wx.CommandEvent) -> None:
		self.EndModal(wx.ID_CANCEL)


def _format_value(spec: ModelFieldSpec, value: int | float) -> str:
	"""Format *value* for display in a field of kind *spec.kind*."""
	if spec.kind == "int":
		return str(int(value))
	if isinstance(value, float) and value.is_integer():
		return str(int(value))
	return str(value)


def open_model_configure(
	parent: wx.Window,
	provider_id: str,
	model_id: str,
	display_name: str,
	*,
	field_labels: dict[str, str] | None = None,
	extra_fields: tuple[ModelFieldSpec, ...] = (),
) -> None:
	"""Open the Configure dialog for *model_id* under *provider_id*.

	Modal: returns when the dialog is closed.
	"""
	dlg = ModelConfigureDialog(
		parent,
		provider_id,
		model_id,
		display_name,
		**({"field_labels": field_labels} if field_labels else {}),
		**({"extra_fields": extra_fields} if extra_fields else {}),
	)
	try:
		dlg.ShowModal()
	finally:
		dlg.Destroy()


__all__ = ["ModelConfigureDialog", "open_model_configure"]
