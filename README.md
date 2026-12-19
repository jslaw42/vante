# vante

vante (from *advantage*) is an open-source agent harness for OSINT work. An analyst starts a project, seeds an investigation, and a lead agent hands collection work to specialists that drive OSINT tools in containers. Everything found lands in a persistent, evidence-backed knowledge base, and the analyst steers the work by approving or dismissing the leads the agents propose.

> **Status: pre-alpha.** The design is settled; the implementation has only just started. So far only the domain core works: projects, investigations with seeds, and export. No agents yet.

## Install

```sh
uv tool install vante
```

Requires Python 3.12+ on macOS or Linux (Windows via WSL2), plus a container runtime (Docker Desktop, OrbStack, Colima or Podman) for the external tools, and an OpenAI-compatible LLM endpoint for the agents: a gateway such as OpenRouter, OpenAI, or a local server such as Ollama. `vante setup` configures one; see the [provider guide](docs/providers.md).

## Try it

```sh
mkdir acme-case && cd acme-case
vante init                                        # a project: config, knowledge base, artifacts
vante inv new acme --seed domain:example.com      # an investigation with a typed seed
vante export --format json --output acme.json     # the knowledge base, with every piece of evidence
```

The export lists every entity and relation with the evidence it rests on. `vante dev run <adapter> <entity-id>` runs a built-in adapter by hand; it is a development command and will go away.

## Documentation

- [Design](docs/design.md): what vante is and how it works
- [Connecting an LLM provider](docs/providers.md): OpenRouter, Vercel AI Gateway, OpenAI, Ollama, LM Studio and self-hosted endpoints
- [Architecture decisions](docs/adr/)
- [Glossary](GLOSSARY.md)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). To report a vulnerability, see [SECURITY.md](SECURITY.md).

## License

[Apache-2.0](LICENSE)
