"""Tests for the optional extras that pyproject.toml declares."""

import tomllib
from pathlib import Path

from django.test import SimpleTestCase

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
AGENT_PACKAGES = ["langchain", "langgraph", "langchain-ollama", "langchain-openai", "langchain-anthropic"]
"""The LangChain packages that the planner agent needs, as the ai-models agents extra names them."""


class ExtrasTestCase(SimpleTestCase):
    """Read the extras and the optional dependencies of pyproject.toml."""

    @classmethod
    def setUpClass(cls):
        """Read pyproject.toml one time."""
        super().setUpClass()
        poetry = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["poetry"]
        cls.extras = poetry["extras"]
        cls.dependencies = poetry["dependencies"]

    def test_extras_hold_the_right_packages(self):
        self.assertEqual(self.extras["ai-models"], ["nautobot-ai-models"])
        self.assertEqual(self.extras["ai-agents"], ["nautobot-ai-models", *AGENT_PACKAGES])
        self.assertEqual(self.extras["golden-config"], ["nautobot-golden-config"])
        self.assertEqual(
            sorted(self.extras["all"]), sorted(["nautobot-ai-models", "nautobot-golden-config", *AGENT_PACKAGES])
        )

    def test_agent_packages_are_optional_with_the_ranges_of_the_ai_models_agents_extra(self):
        expected = {
            "langchain": ">=1.3.0,<2.0.0",
            "langgraph": ">=1.2.0,<2.0.0",
            "langchain-ollama": ">=1.1.0,<2.0.0",
            "langchain-openai": ">=1.0.0,<2.0.0",
            "langchain-anthropic": ">=1.0.0,<2.0.0",
        }
        for package, version in expected.items():
            with self.subTest(package=package):
                self.assertEqual(self.dependencies[package], {"version": version, "optional": True})
