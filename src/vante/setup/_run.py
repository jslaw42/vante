"""One run of setup: the container runtime, the images, then the LLM."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from vante.adapters.registry import Registry
from vante.container_runner import ContainerCli
from vante.doctor import check_runtime, ignored_variables
from vante.setup._global_config import GlobalConfig
from vante.setup._images import pull_missing_images, skip_images
from vante.setup._llm import LlmStep
from vante.setup._prompter import Prompter


@dataclass(frozen=True, kw_only=True)
class SetupOptions:
    """What the analyst chose for one run of setup."""

    minimal: bool = False
    """Skip the images."""
    test_llm: bool = False
    """Check the connection to each provider in use without asking. Otherwise setup offers the
    check only after the analyst entered something, and never sends anything unless they say
    yes."""


def run_setup(
    prompter: Prompter,
    *,
    registry: Registry,
    containers: ContainerCli,
    global_config: GlobalConfig,
    options: SetupOptions,
) -> bool:
    """Take this machine to ready under the `global_config`, and say whether it is.

    A new provider and the lead model are written to the global config's file.
    """
    config = global_config.config
    runtime = asyncio.run(check_runtime(containers, Path(config.container.cli).name))
    prompter.report("Container runtime", runtime.checks)
    if options.minimal:
        skip_images(prompter)
        images = True
    else:
        images = pull_missing_images(prompter, registry, containers, config, runtime)
    prompter.report("LLM provider", ignored_variables())
    llm = LlmStep(prompter, global_config.path).run(config, test_llm=options.test_llm)
    return runtime.usable and images and llm
