# LangSmith tracing forced off; no vante telemetry

LangChain/LangGraph send traces off-host whenever `LANGCHAIN_*`/`LANGSMITH_*` environment variables are set, which is common on developer machines. For an OSINT tool that would leak subjects and findings. vante therefore forces tracing off unless it is enabled in vante's own config, and sends no telemetry of its own.

## Amendment (2026-12-17): forced off at process start; LLM traffic

vante turns LangSmith/LangChain tracing off when the process starts, before anything imports LangChain, and drops LangSmith's keys from its own process environment, unless `tracing.langsmith` is on in vante's config. Besides adapter runs, calls to the configured LLM provider are the only traffic that carries investigation data off the host; ADR-0025 governs them.
