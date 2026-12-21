# -*- coding: utf-8 -*-
"""Authoritative Entrypoint for Out-of-Process AI Assistant Worker.

Runs out-of-process, enclosed in a Windows Job Object.
Accepts commands via Named Pipe and streams events asynchronously.
Enforces Invariants A16, A17, A18.
"""

from __future__ import annotations

import argparse
import gettext
import logging
import os
from pathlib import Path
import sys

from .server import WorkerServer

if __package__ == "worker":
	from core.translation import register_translator
else:
	from ..core.translation import register_translator


def setup_worker_logging(log_file: str | None, log_level: str) -> None:
	"""Configure worker process logging handlers."""
	level = getattr(logging, log_level.upper(), logging.INFO)
	handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
	if log_file:
		handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

	logging.basicConfig(
		level=level,
		format="%(asctime)s [%(levelname)s] (worker:%(process)d) %(name)s: %(message)s",
		handlers=handlers,
	)


def main() -> int:
	"""Parse CLI arguments and run WorkerServer."""
	parser = argparse.ArgumentParser(
		description="NVDA AI Assistant Background Worker"
	)
	parser.add_argument("--cmd-pipe", default=r"\\.\pipe\nvda_ai_worker_cmd")
	parser.add_argument("--evt-pipe", default=r"\\.\pipe\nvda_ai_worker_evt")
	parser.add_argument("--parent-pid", type=int, default=0)
	parser.add_argument("--generation", type=int, default=1)
	parser.add_argument("--log-file", default=None)
	parser.add_argument("--log-level", default="INFO")
	parser.add_argument("--instance-id", default=None)
	parser.add_argument("--ui-language", default="en")
	args = parser.parse_args()
	if args.generation < 1:
		parser.error("--generation must be positive")

	# The worker has no NVDA process; use the same catalog and UI language.
	locale_dir = Path(__file__).resolve().parents[3] / "locale"
	translations = gettext.translation("nvda", localedir=locale_dir, languages=[args.ui_language], fallback=True)
	register_translator(translations.gettext)

	# Scope pipe names if instance-id is provided (for test concurrency)
	cmd_pipe = (
		f"{args.cmd_pipe}_{args.instance_id}"
		if args.instance_id
		else args.cmd_pipe
	)
	evt_pipe = (
		f"{args.evt_pipe}_{args.instance_id}"
		if args.instance_id
		else args.evt_pipe
	)

	setup_worker_logging(args.log_file, args.log_level)
	logger = logging.getLogger("worker.main")
	logger.info(
		"Starting AI Assistant Worker (PID=%d, Parent PID=%d, cmd=%s, evt=%s)",
		os.getpid(),
		args.parent_pid,
		cmd_pipe,
		evt_pipe,
	)

	server = WorkerServer(
		cmd_pipe_name=cmd_pipe,
		evt_pipe_name=evt_pipe,
		parent_pid=args.parent_pid,
	)
	server.active_generation = args.generation

	try:
		server.serve_forever()
	except KeyboardInterrupt:
		logger.info("Worker received SIGINT; shutting down")
	except Exception as error:
		logger.exception("Worker server fatal error: %s", error)
		return 1
	finally:
		server.shutdown()

	logger.info("Worker process exited cleanly")
	return 0


if __name__ == "__main__":
	sys.exit(main())
