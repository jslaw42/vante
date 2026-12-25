"""What an RDAP server answers for a domain or an IP address (RFC 9083), as vante reads it."""

import ipaddress
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

type Network = ipaddress.IPv4Network | ipaddress.IPv6Network

_UNCHANGING_EVENTS = frozenset({"last update of rdap database"})
"""Events that say when the answer was made, not anything about the registration: they would
change the attributes on every run."""

_PLACEHOLDERS = (
    "redacted",
    "not disclosed",
    "data protected",
    "statutory masking",
    "withheld for privacy",
    "privacy service",
    "non-public data",
    "please query the rdap service",
)
"""Text a registry or registrar writes in place of a redacted value, matched case-insensitively
anywhere in it. Such a value is treated as redacted even without a `redacted` entry."""

_REGISTRANT_FIELDS = {
    "registrant name": "fn",
    "registrant organization": "org",
    "registrant email": "email",
    "registrant phone": "tel",
}
"""RFC 9537 redaction names, as ICANN's RDAP Response Profile uses them, by the vCard property
they redact on the registrant."""


class _Event(BaseModel):
    action: str = Field(alias="eventAction")
    date: str = Field(alias="eventDate")


class _PublicId(BaseModel):
    type: str
    identifier: str


class AnswerEntity(BaseModel):
    handle: str | None = None
    roles: list[str] = []
    vcard: list[JsonValue] = Field(default_factory=list, alias="vcardArray")
    public_ids: list[_PublicId] = Field(default_factory=list, alias="publicIds")

    def properties(self, name: str) -> list[tuple[dict[str, JsonValue], JsonValue]]:
        """The parameters and value of each `name` property of the entity's vCard (RFC 7095)."""
        found: list[tuple[dict[str, JsonValue], JsonValue]] = []
        if len(self.vcard) < 2 or not isinstance(self.vcard[1], list):
            return found
        for item in self.vcard[1]:
            if (
                isinstance(item, list)
                and len(item) >= 4
                and item[0] == name
                and isinstance(item[1], dict)
            ):
                found.append((item[1], item[3]))
        return found

    def text(self, name: str) -> str | None:
        """The first `name` property's text, or its first component for a structured value;
        `None` when it is absent, empty or a redaction placeholder."""
        for _, value in self.properties(name):
            if isinstance(value, list):
                value = next((part for part in value if isinstance(part, str) and part), None)
            if isinstance(value, str) and not is_placeholder(value):
                return value.strip()
        return None


class _Redaction(BaseModel):
    name: dict[str, JsonValue] = {}

    pre_path: str = Field("", alias="prePath")
    post_path: str = Field("", alias="postPath")

    def names(self) -> set[str]:
        """The redacted field's names, as `type` or `description` give them, in lower case."""
        return {
            value.strip().lower()
            for key in ("type", "description")
            if isinstance(value := self.name.get(key), str)
        }


class _Nameserver(BaseModel):
    ldh_name: str | None = Field(None, alias="ldhName")


class DomainAnswer(BaseModel):
    ldh_name: str = Field(alias="ldhName")
    object_class: Literal["domain"] = Field(alias="objectClassName")
    status: list[str] = []
    events: list[_Event] = []
    nameservers: list[_Nameserver] = []
    entities: list[AnswerEntity] = []
    redacted: list[_Redaction] = []

    def with_role(self, role: str) -> list[AnswerEntity]:
        return [entity for entity in self.entities if role in entity.roles]

    def redacted_fields(self) -> set[str]:
        """The registrant's vCard properties the answer says it redacted."""
        fields = set()
        for redaction in self.redacted:
            names = redaction.names()
            fields.update(field for name, field in _REGISTRANT_FIELDS.items() if name in names)
            for path in (redaction.pre_path, redaction.post_path):
                path = path.lower().replace('"', "'")
                if "registrant" in path or any("registrant" in name for name in names):
                    fields.update(
                        field for field in _REGISTRANT_FIELDS.values() if f"'{field}'" in path
                    )
        return fields


class _Cidr(BaseModel):
    v4prefix: str | None = None
    v6prefix: str | None = None
    length: int


class NetworkAnswer(BaseModel):
    object_class: Literal["ip network"] = Field(alias="objectClassName")
    handle: str | None = None
    name: str | None = None
    type: str | None = None
    country: str | None = None
    parent_handle: str | None = Field(None, alias="parentHandle")
    start_address: str = Field(alias="startAddress")
    end_address: str = Field(alias="endAddress")
    status: list[str] = []
    events: list[_Event] = []
    entities: list[AnswerEntity] = []
    cidrs0: list[_Cidr] = Field(default_factory=list, alias="cidr0_cidrs")

    def cidrs(self) -> list[Network]:
        """The allocation's CIDR blocks: as the cidr0 extension lists them, or else the
        fewest that cover its address range. Raises `ValueError` for an invalid one."""
        start = ipaddress.ip_address(self.start_address)
        end = ipaddress.ip_address(self.end_address)
        if start.version != end.version:
            raise ValueError("an address range across IP versions")
        if not self.cidrs0:
            return list(ipaddress.summarize_address_range(start, end))
        blocks = [
            ipaddress.ip_network(f"{cidr.v4prefix or cidr.v6prefix}/{cidr.length}")
            for cidr in self.cidrs0
        ]
        # The extension must cover the declared range exactly, with no gaps or overlaps.
        cursor = int(start)
        for block in sorted(blocks, key=lambda block: int(block.network_address)):
            if block.version != start.version or int(block.network_address) != cursor:
                raise ValueError("inconsistent allocation CIDRs")
            cursor += block.num_addresses
        if cursor != int(end) + 1:
            raise ValueError("inconsistent allocation end")
        return blocks

    def attributes(self) -> dict[str, JsonValue]:
        attributes: dict[str, JsonValue] = {
            "handle": self.handle,
            "name": self.name,
            "type": self.type,
            "country": self.country,
            "parent_handle": self.parent_handle,
            "start_address": self.start_address,
            "end_address": self.end_address,
        }
        attributes.update(registration_attributes(self.status, self.events))
        return {key: value for key, value in attributes.items() if value is not None}


def is_placeholder(value: str) -> bool:
    """Whether `value` is empty or stands in for a redacted one."""
    text = value.strip().lower()
    return not text or any(marker in text for marker in _PLACEHOLDERS)


def registration_attributes(status: list[str], events: list[_Event]) -> dict[str, JsonValue]:
    """The status and events of a registration as attributes."""
    attributes: dict[str, JsonValue] = {}
    if status:
        attributes["registration_status"] = list(status)
    dated: dict[str, list[JsonValue]] = {}
    for event in events:
        if event.action.lower() not in _UNCHANGING_EVENTS:
            dated.setdefault(event.action, []).append(event.date)
    if dated:
        attributes["registration_events"] = dict(dated)
    return attributes
