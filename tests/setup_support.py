"""What `vante setup` shows when all is well, and a keyring it refuses."""

from typing import override

from keyring.backend import KeyringBackend

CONNECTED = (
    "✓ gateway https://gateway.example/v1/models answered HTTP 200: the endpoint is reachable "
    "over HTTP; that doesn't show that a model is available or supports tool calling"
)


MODELS = "✓ models lead gateway:big-model, specialist gateway:big-model, report gateway:big-model"


class FileKeyring(KeyringBackend):
    """A plaintext file keyring, like `keyrings.alt`'s, which keyring ranks below 1."""

    priority = 0.5

    def __init__(self) -> None:
        self.passwords: dict[tuple[str, str], str] = {}

    @override
    def get_password(self, service: str, username: str) -> str | None:
        return self.passwords.get((service, username))

    @override
    def set_password(self, service: str, username: str, password: str) -> None:
        self.passwords[(service, username)] = password

    @override
    def delete_password(self, service: str, username: str) -> None:
        self.passwords.pop((service, username), None)
