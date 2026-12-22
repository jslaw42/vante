"""The base class of vante's errors that are meant for the analyst."""


class VanteError(Exception):
    """Something the analyst can understand and act on, with a message written for them.

    `vante.cli` shows the message of any error derived from it and exits with status 1. Other
    errors, apart from the operating system's, count as bugs in vante and keep their
    traceback. So an error for another reader doesn't derive from it, such as `AgentToolError`
    for an agent, `SourceError` for an adapter or `InvalidIdentifierError` for the code that
    validates a value.
    """
