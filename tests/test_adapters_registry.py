"""The adapter registry: native and container adapters by name, before anything runs."""

from datetime import timedelta
from pathlib import Path

import pytest
from fake_registry import KNOWN_ADAPTERS, fixture_registry
from fake_registry import REGISTRY_FIXTURES as FIXTURES

from vante.adapters.base import AdapterManifest, AdapterScope, Resources
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import ManifestError
from vante.adapters.registry import (
    AdapterKind,
    Registry,
    UnknownAdapterError,
    bundled_registry,
    load_registry,
)
from vante.schema import EntityType

SUBFINDER_IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-subfinder",
    tag="2.6.7-0123456789ab",
    digest="sha256:" + "ab" * 32,
)


def test_a_pinned_container_adapter_has_a_full_manifest_with_the_version_from_its_tag() -> None:
    adapter = fixture_registry().get("subfinder")

    assert adapter.kind is AdapterKind.CONTAINER
    assert adapter.manifest == AdapterManifest(
        name="subfinder",
        version="2.6.7",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN, EntityType.IP}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=timedelta(seconds=300),
        proxy=True,
        required_keys=frozenset(),
        image=SUBFINDER_IMAGE,
        resources=Resources(memory=512 * 2**20, cpus=1.5, pids=128, tmpfs_size=64 * 2**20),
    )


def test_the_registry_lists_native_and_container_adapters_each_with_its_kind() -> None:
    listed = [(adapter.name, adapter.kind) for adapter in fixture_registry()]

    assert listed == [
        ("companies-house", AdapterKind.NATIVE),
        ("crtsh", AdapterKind.NATIVE),
        ("dns", AdapterKind.NATIVE),
        ("email-domain", AdapterKind.NATIVE),
        ("gleif", AdapterKind.NATIVE),
        ("gravatar", AdapterKind.NATIVE),
        ("holehe", AdapterKind.CONTAINER),
        ("maigret", AdapterKind.CONTAINER),
        ("rdap", AdapterKind.NATIVE),
        ("recherche-entreprises", AdapterKind.NATIVE),
        ("shodan", AdapterKind.NATIVE),
        ("subfinder", AdapterKind.CONTAINER),
        ("web-search", AdapterKind.NATIVE),
        ("xposedornot", AdapterKind.NATIVE),
    ]


def test_the_bundled_registry_lists_email_domain_as_a_native_adapter_without_network() -> None:
    adapter = bundled_registry().get("email-domain")

    assert adapter.kind is AdapterKind.NATIVE
    assert adapter.runnable
    assert not adapter.network
    assert bundled_registry().get("dns").network


def test_the_registry_names_the_keys_its_native_and_container_adapters_need() -> None:
    assert fixture_registry().required_keys == {"companies_house", "hibp"}


def test_container_adapters_use_the_network() -> None:
    assert fixture_registry().get("holehe").network


def test_a_container_adapter_without_a_pin_is_known_but_not_runnable() -> None:
    adapter = fixture_registry().get("holehe")

    assert adapter.kind is AdapterKind.CONTAINER
    assert not adapter.runnable


def test_pinned_container_adapters_and_native_adapters_are_runnable() -> None:
    registry = fixture_registry()

    assert registry.get("subfinder").runnable
    assert registry.get("dns").runnable


def test_looking_up_an_unknown_name_lists_the_known_ones() -> None:
    with pytest.raises(UnknownAdapterError) as caught:
        fixture_registry().get("whois")

    assert str(caught.value) == (f"no adapter named 'whois'; known adapters: {KNOWN_ADAPTERS}")


def test_a_pinned_image_without_a_manifest_is_not_an_adapter() -> None:
    with pytest.raises(UnknownAdapterError):
        fixture_registry().get("egress-forwarder")


def test_the_registry_keeps_the_egress_forwarders_pin_apart_from_the_adapters() -> None:
    assert "egress-forwarder" not in fixture_registry().adapters
    assert fixture_registry().egress_forwarder == PinnedImage(
        repository="ghcr.io/jslaw42/vante-adapter-egress-forwarder",
        tag="1.0.0-aaaaaaaaaaaa",
        digest="sha256:" + "11" * 32,
    )


def test_the_registry_knows_every_pinned_image_adapter_or_not() -> None:
    images = fixture_registry().images

    assert sorted(images) == ["egress-forwarder", "maigret", "subfinder"]
    assert images["subfinder"] == SUBFINDER_IMAGE
    assert images["egress-forwarder"] == fixture_registry().egress_forwarder


GOOD_MANIFEST = (FIXTURES / "adapters" / "subfinder" / "manifest.toml").read_text()


def registry_with_manifest(tmp_path: Path, name: str, content: str) -> Registry:
    manifest = tmp_path / "adapters" / name / "manifest.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(content)
    return load_registry(adapters_dir=tmp_path / "adapters", lock=FIXTURES / "images.lock")


def refused_manifest(tmp_path: Path, content: str, name: str = "subfinder") -> str:
    """Load a registry whose one container adapter has `content` as its manifest; the error."""
    with pytest.raises(ManifestError) as caught:
        registry_with_manifest(tmp_path, name, content)
    message = str(caught.value)
    assert message.startswith(f"{tmp_path / 'adapters' / name / 'manifest.toml'}:\n  - ")
    return message


def test_a_manifest_with_an_unknown_key_is_refused_naming_the_file_and_the_key(
    tmp_path: Path,
) -> None:
    message = refused_manifest(tmp_path, 'version = "1.0"\n' + GOOD_MANIFEST)

    assert message.endswith("\n  - version: unknown key")


def test_an_unknown_key_in_resources_is_named_with_its_table(tmp_path: Path) -> None:
    message = refused_manifest(tmp_path, GOOD_MANIFEST + "swap = '1g'\n")

    assert message.endswith("\n  - resources.swap: unknown key")


def test_a_manifest_with_an_unknown_entity_type_is_refused_naming_the_key(
    tmp_path: Path,
) -> None:
    content = GOOD_MANIFEST.replace('produces = ["domain", "ip"]', 'produces = ["domain", "host"]')

    message = refused_manifest(tmp_path, content)

    assert "\n  - produces[1]: 'host' isn't one of " in message


def test_a_manifest_missing_a_key_is_refused_naming_the_key(tmp_path: Path) -> None:
    content = GOOD_MANIFEST.replace("proxy = true\n", "")

    message = refused_manifest(tmp_path, content)

    assert message.endswith("\n  - proxy: missing key")


@pytest.mark.parametrize(
    ("old", "new", "key"),
    [
        ("timeout = 300", 'timeout = "300"', "timeout"),
        ("timeout = 300", "timeout = 0", "timeout"),
        ("timeout = 300", "timeout = 1000000000000000", "timeout"),
        ("batch = true", 'batch = "yes"', "batch"),
        ('scope = "passive"', 'scope = "loud"', "scope"),
        ('accepts = ["domain"]', "accepts = []", "accepts"),
        ('memory = "512m"', 'memory = "512MB"', "resources.memory"),
        ("cpus = 1.5", "cpus = 0", "resources.cpus"),
        ("cpus = 1.5", "cpus = inf", "resources.cpus"),
        ('memory = "512m"', 'memory = "0m"', "resources.memory"),
        ('tmpfs_size = "64m"', 'tmpfs_size = "64b"', "resources.tmpfs_size"),
        ("pids = 128", "pids = 12.5", "resources.pids"),
        ("required_keys = []", 'required_keys = ["Shodan Key"]', "required_keys[0]"),
        # `VANTE_KEYS__FOO__BAR` would be read as a nested key, so it could never be set.
        ("required_keys = []", 'required_keys = ["foo__bar"]', "required_keys[0]"),
        (
            "required_keys = []",
            'required_keys = []\nhardening_exceptions = ["privileged"]',
            "hardening_exceptions",
        ),
        ("required_keys = []", 'required_keys = []\nterms = ""', "terms"),
        ("required_keys = []", 'required_keys = []\nterms = " "', "terms"),
        # `vante tools info` shows the terms on one line.
        ("required_keys = []", 'required_keys = []\nterms = "Credit it.\\nPay."', "terms"),
        ("required_keys = []", 'required_keys = []\nterms = "Credit it.\\rPay."', "terms"),
        ("required_keys = []", 'required_keys = []\nterms = "\\u001b[2JPay."', "terms"),
        (
            "required_keys = []",
            'required_keys = []\nsnapshot_attributes = [" "]',
            "snapshot_attributes[0]",
        ),
    ],
)
def test_a_manifest_with_an_invalid_value_is_refused_naming_the_key(
    tmp_path: Path, old: str, new: str, key: str
) -> None:
    message = refused_manifest(tmp_path, GOOD_MANIFEST.replace(old, new))

    assert f"\n  - {key}: " in message


@pytest.mark.parametrize(("memory", "size"), [('"1.5g"', 3 * 2**29), ('"512M"', 512 * 2**20)])
def test_manifest_sizes_are_read_as_bytes_like_config_limits(
    tmp_path: Path, memory: str, size: int
) -> None:
    content = GOOD_MANIFEST.replace('memory = "512m"', f"memory = {memory}")

    manifest = registry_with_manifest(tmp_path, "subfinder", content).get("subfinder").manifest

    assert manifest is not None
    assert manifest.resources is not None
    assert manifest.resources.memory == size


def test_a_container_manifest_can_state_the_sources_terms(tmp_path: Path) -> None:
    content = GOOD_MANIFEST.replace(
        "[resources]", 'terms = "No commercial use without a paid licence."\n\n[resources]'
    )

    adapter = registry_with_manifest(tmp_path, "subfinder", content).get("subfinder")

    assert adapter.manifest is not None
    assert adapter.manifest.terms == "No commercial use without a paid licence."


def test_the_terms_vantes_adapters_state_are_one_line_of_text() -> None:
    # A native adapter's manifest is code, so nothing checks it when the registry loads.
    for adapter in bundled_registry():
        if adapter.manifest is not None and (terms := adapter.manifest.terms) is not None:
            assert terms.strip(), adapter.name
            assert terms.isprintable(), adapter.name


def test_a_manifest_that_isnt_toml_is_refused_naming_the_file(tmp_path: Path) -> None:
    message = refused_manifest(tmp_path, "accepts = [")

    assert "not valid TOML" in message


def test_an_adapter_directory_with_an_invalid_name_is_refused(tmp_path: Path) -> None:
    message = refused_manifest(tmp_path, GOOD_MANIFEST, name="Sub_Finder")

    assert "'Sub_Finder' isn't a valid adapter name" in message


def test_a_container_adapter_cant_take_a_native_adapters_name(tmp_path: Path) -> None:
    message = refused_manifest(tmp_path, GOOD_MANIFEST, name="dns")

    assert "a native adapter is already called 'dns'" in message


def test_an_explicitly_empty_list_of_hardening_exceptions_is_allowed(tmp_path: Path) -> None:
    registry = registry_with_manifest(
        tmp_path,
        "subfinder",
        GOOD_MANIFEST.replace("[resources]", "hardening_exceptions = []\n\n[resources]"),
    )

    assert registry.get("subfinder").runnable


def test_a_manifest_that_isnt_utf_8_is_refused_naming_the_file(tmp_path: Path) -> None:
    manifest = tmp_path / "adapters" / "subfinder" / "manifest.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b'accepts = ["\xff"]\n')

    with pytest.raises(ManifestError, match="not valid TOML"):
        load_registry(adapters_dir=tmp_path / "adapters", lock=FIXTURES / "images.lock")


def test_a_manifest_names_its_snapshot_attributes_and_the_registry_their_owner(
    tmp_path: Path,
) -> None:
    content = GOOD_MANIFEST.replace(
        "required_keys = []", 'required_keys = []\nsnapshot_attributes = ["ports"]'
    )

    registry = registry_with_manifest(tmp_path, "subfinder", content)

    manifest = registry.get("subfinder").manifest
    assert manifest is not None
    assert manifest.snapshot_attributes == {"ports"}
    owners = registry.snapshot_owners(other_than="dns")
    assert {key for key, owner in owners.items() if owner == "subfinder"} == {
        (EntityType.DOMAIN, "ports"),
        (EntityType.IP, "ports"),
    }
    assert "subfinder" not in registry.snapshot_owners(other_than="subfinder").values()


def test_two_adapters_cant_name_the_same_snapshot_attribute_on_one_entity_type(
    tmp_path: Path,
) -> None:
    content = GOOD_MANIFEST.replace(
        "required_keys = []", 'required_keys = []\nsnapshot_attributes = ["ports"]'
    )
    people = content.replace('produces = ["domain", "ip"]', 'produces = ["person"]')
    registry_with_manifest(tmp_path, "subfinder", content)
    registry_with_manifest(tmp_path, "maigret", people)

    with pytest.raises(ManifestError) as caught:
        registry_with_manifest(tmp_path, "holehe", content)

    assert "holehe and subfinder adapters both name 'ports'" in str(caught.value)
