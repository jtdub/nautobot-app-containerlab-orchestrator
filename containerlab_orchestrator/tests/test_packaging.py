"""Tests for the optional extras that pyproject.toml declares."""

import tomllib
from pathlib import Path

from django.test import SimpleTestCase

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
AGENT_PACKAGE_RANGES = {
    "langchain": ">=1.3.0,<2.0.0",
    "langgraph": ">=1.2.0,<2.0.0",
    "langchain-ollama": ">=1.1.0,<2.0.0",
    "langchain-openai": ">=1.0.0,<2.0.0",
    "langchain-anthropic": ">=1.0.0,<2.0.0",
}
"""The LangChain packages that the planner agent needs, with the ranges of the ai-models agents extra."""


class ExtrasTestCase(SimpleTestCase):
    """Read the extras and the optional dependencies of pyproject.toml."""

    def test_extras_hold_the_right_packages(self):
        poetry = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["poetry"]
        extras, agent_packages = poetry["extras"], list(AGENT_PACKAGE_RANGES)
        self.assertEqual(extras["ai-models"], ["nautobot-ai-models"])
        self.assertEqual(extras["ai-agents"], ["nautobot-ai-models", *agent_packages])
        self.assertEqual(extras["golden-config"], ["nautobot-golden-config"])
        self.assertEqual(
            sorted(extras["all"]), sorted(["nautobot-ai-models", "nautobot-golden-config", *agent_packages])
        )
        for package, version in AGENT_PACKAGE_RANGES.items():
            with self.subTest(package=package):
                self.assertEqual(poetry["dependencies"][package], {"version": version, "optional": True})
