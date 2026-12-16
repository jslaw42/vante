# Distribute via PyPI and a Homebrew virtualenv formula, not a frozen binary

vante is published to PyPI (`uv tool install vante`) and as a Homebrew formula with a bundled virtualenv. A frozen single binary (PyInstaller or Nuitka) was deferred: macOS signing and notarization, onefile start-up cost and dynamic-import breakage aren't worth it for v1. It stays possible because v1 loads no plugin code on the host side (see ADR-0002).

## Amendment (2026-12-16): Homebrew follows later

vante ships on PyPI from its first release. The Homebrew formula comes later, once the dependency set settles and before 1.0. A virtualenv formula lists every Python dependency as a resource, and during `0.x` the LangChain/LangGraph dependency tree changes with almost every release. The decision itself is unchanged.
