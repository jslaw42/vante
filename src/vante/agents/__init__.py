"""Agents on LangGraph and LangChain: the one package besides `vante.llm` and `vante.telemetry`
that may import them (ADR-0005)."""

from vante.agents.langchain_tools import langchain_tools

__all__ = ["langchain_tools"]
