"""The Claude models and thinking levels a job's agent can run with: the one list that the web UI, `job run`,
trio-test-ci and the workflows (ci/workflows.py) offer. Full model IDs, never aliases (`sonnet`, `opus`): an alias means
whatever the Claude Code version on that machine says it means.

IDs: https://platform.claude.com/docs/en/about-claude/models/overview (and .../model-deprecations for what is still
served); effort levels: .../build-with-claude/effort. Every model here takes every level here. Checked 2026-12-29.
Adding one: add it here, run `python3 ci/workflows.py`, then copy the list into e2e.yml and webui.html
(tests/test_workflows.py fails until they match). The 5.6 models need Claude Code 2.1.354 or later, on the runners too.
"""
from __future__ import annotations

# the default first
MODELS = ("claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2", "claude-haiku-5-5",
          "claude-sonnet-5-5", "claude-opus-5-5", "claude-sonnet-5")
DEFAULT_MODEL = MODELS[0]
# the small classifier calls (harness/watchscope.py, scenarioscope.py); TH_SCOPE_MODEL overrides it
SCOPE_MODEL = "claude-haiku-5-5"
EFFORTS = ("medium", "high", "xhigh")   # claude --effort; "default" or blank: no flag, Claude Code's own
