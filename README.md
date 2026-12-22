# vante

vante (from *advantage*) is an open-source agent harness for OSINT work. An analyst starts a project, seeds an investigation, and a lead agent hands collection work to specialists that drive OSINT tools in containers. Everything found lands in a persistent, evidence-backed knowledge base, and the analyst steers the work by approving or dismissing the leads the agents propose.

> **Pre-alpha.** On `main`, you can chat with the lead agent, review claims, merge entities, choose seeds, approve leads and inspect token and adapter usage. Specialists follow an email address to its accounts, Gravatar profile, breaches, usernames, domain, infrastructure with open ports, web pages and the company behind it. Companies come from the worldwide LEI records of GLEIF, and with their officers from the UK and French registers. Planned next: a specialist that searches those two registers for the companies a person runs ([M6](docs/m6.md)). M7 brings interactive graph exploration and reports.

## Install

The examples below use `main`. See [Which version](docs/analyst-guide.md#which-version) for release differences. Choose one installation.

**Development version**

```sh
uv tool install git+https://github.com/jslaw42/vante
```

**Published release**

```sh
uv tool install vante
```

Requires Python 3.12+ on macOS or Linux (Windows via WSL2), plus a container runtime (Docker Desktop, OrbStack, Colima or Podman) for the external tools, and an OpenAI-compatible LLM endpoint for the agents: a gateway such as OpenRouter, OpenAI, or a local server such as Ollama. On `main`, `vante setup` configures one; see the [provider guide](docs/providers.md).

## Try it

```sh
vante setup                                       # once: container runtime, images, an LLM provider
mkdir acme-review && cd acme-review
vante init                                        # a project: config, knowledge base, artifacts
vante inv new acme --seed email:jane@example.com  # an investigation with a typed seed
vante open acme                                   # chat, review claims, approve leads
```

By default, proposed leads wait for your approval and investigations permit only passive collection. The [analyst guide](docs/analyst-guide.md) walks through a session.

Two sources need one more step. Web search queries your own [SearXNG](https://docs.searxng.org/) instance with its JSON format enabled, and the UK company register needs a free [Companies House](https://developer.company-information.service.gov.uk/) API key. The search URL goes in the global config, `~/.config/vante/config.toml`, as `[search] url`. Store the key in the OS keychain or set `VANTE_KEYS__COMPANIES_HOUSE`. The other sources work without them. See [Sources and keys](docs/analyst-guide.md#sources-and-keys).

Some sources restrict use. Commercial use of Shodan or XposedOrNot data needs a paid licence, and XposedOrNot requires credit. Both run by default, and following a source's [terms of use](docs/analyst-guide.md#terms-of-use) is your responsibility.

`vante export --format json --output acme.json` writes the knowledge base with every piece of evidence. vante records the tokens each model call reports but leaves billing and spending limits to your provider or gateway.

## Documentation

- [Analyst guide](docs/analyst-guide.md): sources and keys, a session from first claim to usage, and following an email across domains
- [Design](docs/design.md): what vante is and how it works
- [Connecting an LLM provider](docs/providers.md): OpenRouter, Vercel AI Gateway, OpenAI, Ollama, LM Studio and self-hosted endpoints
- [Architecture decisions](docs/adr/)
- [Glossary](GLOSSARY.md)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). To report a vulnerability, see [SECURITY.md](SECURITY.md).

## License

[Apache-2.0](LICENSE)
