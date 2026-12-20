# vante

vante (from *advantage*) is an open-source agent harness for OSINT work. An analyst starts a project, seeds an investigation, and a lead agent hands collection work to specialists that drive OSINT tools in containers. Everything found lands in a persistent, evidence-backed knowledge base, and the analyst steers the work by approving or dismissing the leads the agents propose.

> **Status: pre-alpha.** On `main`, an analyst can chat with the lead agent in an investigation session, review the claims it proposes, merge entities, choose seeds, control which leads run and inspect token usage. The latest release, 0.1.0, predates all of that: it has projects, investigations with seeds, inspection and export, but no agents or sessions. Interactive graph exploration and reports are planned for M5.

## Install

```sh
uv tool install vante                                   # the latest release, 0.1.0
uv tool install git+https://github.com/jslaw42/vante    # main, with the session described below
```

Requires Python 3.12+ on macOS or Linux (Windows via WSL2), plus a container runtime (Docker Desktop, OrbStack, Colima or Podman) for the external tools, and an OpenAI-compatible LLM endpoint for the agents: a gateway such as OpenRouter, OpenAI, or a local server such as Ollama. On `main`, `vante setup` configures one; see the [provider guide](docs/providers.md).

## Try it

On `main`:

```sh
vante setup                                       # once: container runtime, images, an LLM provider
mkdir acme-review && cd acme-review
vante init                                        # a project: config, knowledge base, artifacts
vante inv new acme --seed domain:example.com      # an investigation with a typed seed
vante open acme                                   # chat, review claims, approve leads
```

Nothing collects until you approve a lead or set an auto-approve policy, and every investigation is limited to passive collection unless its own config permits more. The [analyst guide](docs/analyst-guide.md) walks through a session.

`vante export --format json --output acme.json` writes the knowledge base with every piece of evidence. vante records the tokens each model call reports but leaves billing and spending limits to your provider or gateway.

With 0.1.0, `vante init`, `vante inv new`, `vante ls`, `vante graph` and `vante export` work the same way; `setup` and `open` don't exist yet.

## Documentation

- [Analyst guide](docs/analyst-guide.md): a session from first claim to usage
- [Design](docs/design.md): what vante is and how it works
- [Connecting an LLM provider](docs/providers.md): OpenRouter, Vercel AI Gateway, OpenAI, Ollama, LM Studio and self-hosted endpoints
- [Architecture decisions](docs/adr/)
- [Glossary](GLOSSARY.md)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). To report a vulnerability, see [SECURITY.md](SECURITY.md).

## License

[Apache-2.0](LICENSE)
