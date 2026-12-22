"""Two loopback providers, and sessions that may ask to approve one (ADR-0028).

The tests that use it run with the `provider_environment` and `acme` fixtures.
"""

import asyncio
import io
from collections.abc import Callable
from pathlib import Path
from typing import override

from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint
from fake_registry import fixture_registry
from fake_terminal import PanelOutput, Script
from rich.console import Console

from vante.session import run_session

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


class Answer(PanelOutput):
    """Answers the first provider question once it has been drawn, as the analyst would, then
    types `after`. `typeahead` arrives while the question is still being drawn."""

    def __init__(
        self, send: Callable[[str], None], answer: str, after: str, typeahead: str = ""
    ) -> None:
        self.send = send
        self.answer = answer
        self.after = after
        self.typeahead = typeahead
        self.text = ""
        self.answered = False

    @override
    def write(self, data: str) -> None:
        self.text += data
        if not self.answered and "[y/N]" in self.text:
            self.answered = True
            if self.typeahead:
                self.send(self.typeahead)
            self.after_paint = lambda: self.send(f"{self.answer}\n{self.after}")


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
    typeahead: str = "",
) -> str:
    """Run a session that types `lines`, answers the first provider question with `answer` and
    then types `after` (or quits once a lead finishes, or once `after_reply` is shown); returns
    the console output."""
    buf = io.StringIO()
    console = Console(file=buf, width=200, no_color=True)
    pipe = Script()
    output = Answer(pipe.send_text, answer, after if after_reply is None else "", typeahead)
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
            registry=fixture_registry(),
            containers=FakeContainerCli(),
            driver=pipe.drive(output, console),
            on_lead_finished=quit_on_finish if quit_after_lead else None,
        ),
        timeout=10,
    )
    if waiting is not None:
        waiting.cancel()
    return buf.getvalue()
