"""Two loopback providers, and sessions that may ask to approve one (ADR-0028).

The tests that use it run with the `provider_environment` and `acme` fixtures.
"""

import asyncio
import io
from pathlib import Path

from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint
from fake_registry import fixture_registry
from fake_terminal import Answer, Script
from rich.console import Console

from vante.agents import Surroundings
from vante.session import SessionHost, run_session

HOME = "http://localhost:8001/v1"
OTHER = "http://localhost:8002/v1"
GLOBAL_CONFIG = f"""\
[providers.home]
base_url = "{HOME}"
auth = false

[providers.other]
base_url = "{OTHER}"
auth = false

[models]
lead = "home:small"
"""


def override_models(directory: Path, **models: str) -> None:
    config = directory / "vante.toml"
    lines = "".join(f'{role} = "{model}"\n' for role, model in models.items())
    config.write_text(config.read_text() + f"\n[models]\n{lines}")


def reached(endpoint: FakeEndpoint) -> set[str]:
    """The base URLs that received a chat completion."""
    return {f"{r.url.scheme}://{r.url.host}:{r.url.port}/v1" for r in endpoint.chat_requests()}


def questions(out: str) -> int:
    """How many provider questions a session asked."""
    return out.count("would use a provider this project hasn't approved")


async def session(
    project: Path,
    lines: str,
    answer: str = "n",
    after: str = "/quit\n",
    *,
    quit_after_lead: bool = False,
    after_reply: str | None = None,
    pipe: Script | None = None,
) -> str:
    """Run a session that types `lines`, answers the first provider question with `answer` and
    then types `after` (or quits once a lead finishes, or once `after_reply` is shown); returns
    the console output. Pass `pipe` to type at other moments too."""
    buf = io.StringIO()
    console = Console(file=buf, width=200, no_color=True)
    pipe = pipe or Script()
    output = Answer(pipe.send_text, f"{answer}\n{after if after_reply is None else ''}", "[y/N]")
    pipe.send_text(lines)

    async def quit_after_reply(reply: str) -> None:
        while reply not in buf.getvalue():
            await asyncio.sleep(0.01)
        pipe.send_text(after)

    waiting = None if after_reply is None else asyncio.create_task(quit_after_reply(after_reply))

    async def quit_on_finish(*_: object) -> None:
        pipe.send_text("/quit\n")

    await asyncio.wait_for(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(
                driver=pipe.drive(output, console),
                on_lead_finished=quit_on_finish if quit_after_lead else None,
            ),
        ),
        timeout=10,
    )
    if waiting is not None:
        waiting.cancel()
    return buf.getvalue()
