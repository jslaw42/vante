"""LangGraph `checkpoints.db` checkpointer and secret-redacting serializer (ADR-0004, ADR-0005)."""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.serde.base import SerializerProtocol
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from vante.agents import RedactingSerializer, open_checkpointer
from vante.project import (
    CHECKPOINTS_NAME,
    ProjectError,
    init_project,
    new_investigation,
    project_lock,
)
from vante.redaction import Redactor, register_secret, using_redactor
from vante.schema import EntityType
from vante.store import Store


@dataclass
class _ChatState:
    messages: Annotated[list[Any], add_messages]
    notes: dict[str, Any] = field(default_factory=dict)
    raw: bytes = b""


@dataclass
class _Item:
    label: str
    payload: bytes


def _build_graph(checkpointer: Any) -> Any:
    def echo_node(state: _ChatState) -> dict[str, Any]:
        last = state.messages[-1]
        return {
            "messages": [
                AIMessage(
                    content=f"calling tool with {last.content}",
                    tool_calls=[
                        {
                            "name": "lookup",
                            "args": {"query": last.content},
                            "id": "call_1",
                        }
                    ],
                ),
                ToolMessage(content=f"result: {last.content}", tool_call_id="call_1"),
            ],
            "notes": state.notes,
            "raw": state.raw,
        }

    builder = StateGraph(_ChatState)
    builder.add_node("echo", echo_node)
    builder.add_edge(START, "echo")
    builder.add_edge("echo", END)
    return builder.compile(checkpointer=checkpointer)


def _all_checkpoint_bytes(project: Path) -> bytes:
    chunks: list[bytes] = []
    for path in sorted(project.glob(f"{CHECKPOINTS_NAME}*")):
        if path.is_file():
            chunks.append(path.read_bytes())
    return b"".join(chunks)


def _wal_size(db_path: Path) -> int:
    wal = db_path.with_name(f"{db_path.name}-wal")
    return wal.stat().st_size if wal.exists() else 0


async def test_open_checkpointer_creates_checkpoints_db_and_persists_state(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    assert not (project / CHECKPOINTS_NAME).exists()

    config: Any = {"configurable": {"thread_id": "lead-acme"}}
    async with open_checkpointer(project) as checkpointer:
        assert (project / CHECKPOINTS_NAME).is_file()
        graph = _build_graph(checkpointer)
        await graph.ainvoke(
            {
                "messages": [HumanMessage(content="investigate example.com")],
                "notes": {"target": "example.com"},
                "raw": b"plain bytes",
            },
            config=config,
        )

    # Reopen in a fresh checkpointer and verify state persisted.
    async with open_checkpointer(project) as checkpointer:
        graph = _build_graph(checkpointer)
        state = await graph.aget_state(config)
        assert [type(m) for m in state.values["messages"]] == [
            HumanMessage,
            AIMessage,
            ToolMessage,
        ]
        assert state.values["messages"][0].content == "investigate example.com"
        assert state.values["notes"] == {"target": "example.com"}
        assert state.values["raw"] == b"plain bytes"


async def test_deleting_checkpoints_db_loses_no_findings_and_recreates_cleanly(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "acme", ["domain:example.com"])

    config: Any = {"configurable": {"thread_id": "lead-acme"}}
    async with open_checkpointer(project) as checkpointer:
        graph = _build_graph(checkpointer)
        await graph.ainvoke(
            {"messages": [HumanMessage(content="hello")], "notes": {}, "raw": b""},
            config=config,
        )

    # Delete checkpoints.db (and any WAL/SHM siblings).
    for path in project.glob(f"{CHECKPOINTS_NAME}*"):
        path.unlink()
    assert not (project / CHECKPOINTS_NAME).exists()

    # Findings in vante.db are completely untouched.
    async with await Store.open(project) as store:
        [entity] = await store.find_entities(EntityType.DOMAIN, "example.com")
        assert entity.normalized_key == "example.com"

    # Opening the checkpointer again recreates checkpoints.db cleanly as an empty store.
    async with open_checkpointer(project) as checkpointer:
        assert (project / CHECKPOINTS_NAME).is_file()
        assert await checkpointer.aget_tuple(config) is None
        graph = _build_graph(checkpointer)
        await graph.ainvoke(
            {"messages": [HumanMessage(content="fresh conversation")], "notes": {}, "raw": b""},
            config=config,
        )
        state = await graph.aget_state(config)
        assert state.values["messages"][0].content == "fresh conversation"


async def test_project_lock_truncates_wal_of_both_vante_db_and_langgraph_checkpoints_db(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "case")
    async with open_checkpointer(project):
        pass

    vante_db = project / "vante.db"
    checkpoints_db = project / CHECKPOINTS_NAME
    idle_vante = sqlite3.connect(vante_db, isolation_level=None)
    idle_cp = sqlite3.connect(checkpoints_db, isolation_level=None)
    try:
        idle_vante.execute("SELECT count(*) FROM investigations").fetchall()
        idle_cp.execute("SELECT count(*) FROM checkpoints").fetchall()

        async with project_lock(project):
            await new_investigation(project, "acme", ["domain:example.com"])
            async with open_checkpointer(project) as checkpointer:
                graph = _build_graph(checkpointer)
                await graph.ainvoke(
                    {"messages": [HumanMessage(content="wal test")], "notes": {}, "raw": b"abc"},
                    config={"configurable": {"thread_id": "lead-acme"}},
                )
            assert _wal_size(vante_db) > 0
            assert _wal_size(checkpoints_db) > 0

        assert _wal_size(vante_db) == 0
        assert _wal_size(checkpoints_db) == 0
    finally:
        idle_vante.close()
        idle_cp.close()


async def test_checkpoints_redact_configured_secrets_on_disk_and_round_trip(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "case")
    api_key = "sk-ant-secret+value/987654321"
    encoded_key = quote(api_key, safe="")
    shodan_key = "shodan-live-key-abcdef01"
    redactor = Redactor(
        {
            "providers.anthropic.api_key": api_key,
            "keys.shodan": shodan_key,
        }
    )

    config: Any = {
        "configurable": {"thread_id": "lead-acme", "extra_hint": f"using {shodan_key}"},
        "metadata": {"note": f"meta secret {api_key}"},
    }
    async with open_checkpointer(project, redactor=redactor) as checkpointer:
        graph = _build_graph(checkpointer)
        await graph.ainvoke(
            {
                "messages": [
                    HumanMessage(content=f"token={api_key} url=https://api.test/?k={encoded_key}")
                ],
                "notes": {
                    f"key_{shodan_key}": [f"nested {api_key}", {"deep": shodan_key}],
                },
                "raw": f"binary payload {shodan_key}".encode(),
            },
            config=config,
        )

    # Raw bytes across checkpoints.db* on disk must hold ZERO secret bytes (plain or encoded).
    disk_bytes = _all_checkpoint_bytes(project)
    assert disk_bytes
    assert api_key.encode("utf-8") not in disk_bytes
    assert encoded_key.encode("utf-8") not in disk_bytes
    assert shodan_key.encode("utf-8") not in disk_bytes

    # Deserializing back produces valid LangChain messages and structures with placeholders.
    async with open_checkpointer(project, redactor=redactor) as checkpointer:
        graph = _build_graph(checkpointer)
        state = await graph.aget_state({"configurable": {"thread_id": "lead-acme"}})
        human, ai, tool = state.values["messages"]
        assert isinstance(human, HumanMessage)
        assert isinstance(ai, AIMessage)
        assert isinstance(tool, ToolMessage)
        assert human.content == (
            "token=[REDACTED:providers.anthropic.api_key] "
            "url=https://api.test/?k=[REDACTED:providers.anthropic.api_key]"
        )
        assert ai.tool_calls[0]["args"]["query"] == human.content
        assert tool.content == f"result: {human.content}"
        assert state.values["notes"] == {
            "key_[REDACTED:keys.shodan]": [
                "nested [REDACTED:providers.anthropic.api_key]",
                {"deep": "[REDACTED:keys.shodan]"},
            ]
        }
        assert state.values["raw"] == b"binary payload [REDACTED:keys.shodan]"

        stored = await checkpointer.aget_tuple({"configurable": {"thread_id": "lead-acme"}})
        assert stored is not None
        meta: dict[str, Any] = dict(stored.metadata)
        assert meta["note"] == "meta secret [REDACTED:providers.anthropic.api_key]"
        assert meta["extra_hint"] == "using [REDACTED:keys.shodan]"


async def test_open_checkpointer_follows_process_redactor_by_default(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    key_value = "keychain-secret-token-42"
    with using_redactor(Redactor()):
        async with open_checkpointer(project) as checkpointer:
            # Register key after opening checkpointer, mirroring lazy keychain/config sync.
            register_secret("keys.hibp", key_value)
            graph = _build_graph(checkpointer)
            await graph.ainvoke(
                {"messages": [HumanMessage(content=f"hibp={key_value}")], "notes": {}, "raw": b""},
                config={"configurable": {"thread_id": "lead-acme"}},
            )
            state = await graph.aget_state({"configurable": {"thread_id": "lead-acme"}})
            assert state.values["messages"][0].content == "hibp=[REDACTED:keys.hibp]"

        assert key_value.encode("utf-8") not in _all_checkpoint_bytes(project)


def test_redacting_serializer_implements_protocol_and_handles_basic_encodings() -> None:
    key_value = "super-secret-value-999"
    redactor = Redactor({"keys.example": key_value})
    serde = RedactingSerializer(redactor=redactor)
    assert isinstance(serde, SerializerProtocol)

    assert serde.loads_typed(serde.dumps_typed(None)) is None

    b_type, b_data = serde.dumps_typed(f"raw {key_value}".encode())
    assert b_type == "bytes"
    assert key_value.encode() not in b_data
    assert serde.loads_typed((b_type, b_data)) == b"raw [REDACTED:keys.example]"

    ba_type, ba_data = serde.dumps_typed(bytearray(f"buf {key_value}".encode()))
    assert ba_type == "bytearray"
    assert key_value.encode() not in ba_data
    assert serde.loads_typed((ba_type, ba_data)) == bytearray(b"buf [REDACTED:keys.example]")


async def test_open_checkpointer_refuses_missing_project_directory(tmp_path: Path) -> None:
    with pytest.raises(ProjectError, match="not a project directory"):
        async with open_checkpointer(tmp_path / "missing"):
            pass


def test_redacting_serializer_redacts_json_tuple_keys_dataclasses_and_refuses_unknown() -> None:
    import json

    key_value = "nested-secret-token-777"
    redactor = Redactor({"keys.nested": key_value})
    serde = RedactingSerializer(redactor=redactor).with_msgpack_allowlist(
        [(_Item.__module__, _Item.__name__)]
    )

    # Tuple dict keys and dataclasses survive msgpack redaction cleanly.
    packed_type, packed_bytes = serde.dumps_typed(
        {
            ("key", key_value): _Item(
                label=f"lbl {key_value}", payload=f"bin {key_value}".encode()
            ),
            "tags": {f"tag-{key_value}"},
        }
    )
    assert packed_type == "msgpack"
    assert key_value.encode() not in packed_bytes
    restored = serde.loads_typed((packed_type, packed_bytes))
    assert restored[("key", "[REDACTED:keys.nested]")] == _Item(
        label="lbl [REDACTED:keys.nested]",
        payload=b"bin [REDACTED:keys.nested]",
    )
    assert restored["tags"] == {"tag-[REDACTED:keys.nested]"}

    # JSON inner serializer is redacted and round-trips cleanly.
    class _JsonSerde:
        def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
            return "json", json.dumps(obj).encode("utf-8")

        def loads_typed(self, data: tuple[str, bytes]) -> Any:
            return json.loads(data[1].decode("utf-8"))

    json_serde = RedactingSerializer(_JsonSerde(), redactor=redactor)
    j_type, j_data = json_serde.dumps_typed({f"k-{key_value}": [f"v-{key_value}"]})
    assert j_type == "json"
    assert key_value.encode() not in j_data
    assert json_serde.loads_typed((j_type, j_data)) == {
        "k-[REDACTED:keys.nested]": ["v-[REDACTED:keys.nested]"]
    }

    # Unsupported encodings fail closed rather than storing unredacted bytes.
    class _PickleSerde:
        def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
            return "pickle", b"not-redacted"

        def loads_typed(self, data: tuple[str, bytes]) -> Any:
            return data[1]

    with pytest.raises(TypeError, match="cannot safely redact"):
        RedactingSerializer(_PickleSerde(), redactor=redactor).dumps_typed({"x": key_value})


async def test_checkpointer_with_allowlist_preserves_redaction(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    key_value = "allowlist-secret-value-88"
    redactor = Redactor({"keys.allow": key_value})
    async with open_checkpointer(project, redactor=redactor) as checkpointer:
        cloned = checkpointer.with_allowlist([("builtins", "str")])
        assert isinstance(cloned.serde, RedactingSerializer)
        graph = _build_graph(cloned)
        await graph.ainvoke(
            {"messages": [HumanMessage(content=f"val={key_value}")], "notes": {}, "raw": b""},
            config={"configurable": {"thread_id": "lead-allow"}},
        )
        state = await graph.aget_state({"configurable": {"thread_id": "lead-allow"}})
        assert state.values["messages"][0].content == "val=[REDACTED:keys.allow]"

    assert key_value.encode("utf-8") not in _all_checkpoint_bytes(project)


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        pytest.param(
            b"\xc7w\x02\x93\xb1vante.agents.lead\xaa_LeadState\x86\xa8messages\x90\xa4mode"
            b"\xa6report\xafdecision_cursor\x07\xafgenerated_brief\xa1b\xabcorrections\x01"
            b"\xaftool_call_error\xa1t",
            {
                "messages": [],
                "mode": "report",
                "decision_cursor": 7,
                "generated_brief": "b",
                "corrections": 1,
                "tool_call_error": "t",
            },
            id="lead-agent",
        ),
        pytest.param(
            b"\xc7y\x02\x93\xb7vante.agents.specialist\xb0_SpecialistState\x86\xa8messages\x90"
            b"\xa5steps\x03\xa6report\xa1r\xb3step_limit_exceeded\xc3\xabcorrections\x01"
            b"\xaftool_call_error\xa1t",
            {
                "messages": [],
                "steps": 3,
                "report": "r",
                "step_limit_exceeded": True,
                "corrections": 1,
                "tool_call_error": "t",
            },
            id="specialist",
        ),
    ],
)
def test_agent_state_stored_by_version_0_3_still_loads(
    stored: bytes, expected: dict[str, Any]
) -> None:
    """The bytes hold the state class's module, name and fields, so moving any breaks threads."""
    state = RedactingSerializer().loads_typed(("msgpack", stored))

    assert vars(state) == expected
