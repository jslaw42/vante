# vante

vante (from *advantage*) is an open-source agent harness for OSINT work. An analyst starts a project, seeds an investigation, and a lead agent hands collection work to specialists that drive OSINT tools in containers. Everything found lands in a persistent, evidence-backed knowledge base, and the analyst steers the work by approving or dismissing the leads the agents propose.

> **Status: pre-alpha.** The design is settled; the implementation has only just started. Nothing here is usable yet.

## Install

```sh
uv tool install vante
```

Requires Python 3.12+ on macOS or Linux (Windows via WSL2), plus a container runtime (Docker Desktop, OrbStack, Colima or Podman) for the external tools.

## Documentation

- [Design](docs/design.md): what vante is and how it works
- [Architecture decisions](docs/adr/)
- [Glossary](GLOSSARY.md)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). To report a vulnerability, see [SECURITY.md](SECURITY.md).

## License

[Apache-2.0](LICENSE)
