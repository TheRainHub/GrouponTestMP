"""Restock desk core: text hygiene, deterministic money model, free-text signal detector.

Everything in this package is stdlib-only so it runs on any Python 3.10+ with no installs.
Nothing here touches the network except `src.llm` when it is explicitly invoked in LLM mode.
"""

__version__ = "0.1.0"
