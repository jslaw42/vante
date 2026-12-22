"""Specialist definitions: Markdown files with TOML front matter and built-ins (ADR-0024)."""

from pathlib import Path

import pytest
from fake_registry import fixture_registry

from vante.adapters.registry import bundled_registry
from vante.schema import EntityType
from vante.specialists import (
    DEFAULT_MAX_STEPS,
    SpecialistError,
    bundled_specialists,
    load_specialists,
    read_specialist_file,
)

GOOD_SPECIALIST = """\
+++
name = "infra-mapper"
description = "Maps a domain's DNS records and subdomains"
accepts = ["domain"]
adapters = ["dns", "subfinder"]
+++
You map infrastructure for the lead's subject domains.
Only run your allowlisted adapters and report what they return.
Never treat your own guesses as facts.
"""


def write_specialist(tmp_path: Path, filename: str, content: str) -> Path:
    path = tmp_path / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_builtin_infra_mapper_loads_with_expected_metadata_and_prompt() -> None:
    specialists = bundled_specialists(bundled_registry())

    mapper = specialists["infra-mapper"]
    assert mapper.name == "infra-mapper"
    assert mapper.description
    assert mapper.accepts == frozenset({EntityType.DOMAIN, EntityType.IP})
    assert mapper.adapters == ("dns", "subfinder", "crtsh", "rdap", "shodan")
    assert mapper.model is None
    assert mapper.max_steps == DEFAULT_MAX_STEPS == 20
    prompt_lower = mapper.prompt.lower()
    assert "adapter" in prompt_lower
    assert "report" in prompt_lower
    assert "fact" in prompt_lower


def test_builtin_org_profiler_uses_registry_and_search_adapters() -> None:
    profiler = bundled_specialists(bundled_registry())["org-profiler"]
    assert profiler.accepts == frozenset({EntityType.ORGANIZATION})
    assert profiler.adapters == ("gleif", "companies-house", "recherche-entreprises", "web-search")


def test_builtin_person_profiler_declares_its_rule_and_only_it_does() -> None:
    specialists = bundled_specialists(bundled_registry())

    profiler = specialists["person-profiler"]
    assert profiler.accepts == {EntityType.PERSON}
    assert profiler.adapters == ("companies-house", "recherche-entreprises")
    assert {n: (s.proposed_for, s.results_propose) for n, s in specialists.items()} == {
        name: ("any", True) for name in specialists
    } | {"person-profiler": ("seeds", False)}


def test_builtin_person_profiler_is_told_when_to_propose_a_match_and_what_to_report() -> None:
    prompt = " ".join(bundled_specialists(bundled_registry())["person-profiler"].prompt.split())

    assert "`same_as` only when more than the name supports it" in prompt
    for support in ("month of birth", "address", "known employer"):
        assert support in prompt
    assert "Cite the evidence for both sides" in prompt
    assert "has no evidence to cite" in prompt
    assert "`incomplete_subjects`" in prompt
    assert "counts matching companies, not people, and stops at 10,000" in prompt


def test_builtin_page_reader_accepts_urls_for_archive_and_live_capture() -> None:
    reader = bundled_specialists(bundled_registry())["page-reader"]
    assert reader.accepts == {EntityType.URL}
    assert reader.adapters == ("archive-page", "fetch-page")
    for instruction in ("read_artifact", "untrusted", "propose_entity", "propose_relation"):
        assert instruction in reader.prompt


def test_builtin_email_recon_takes_emails_and_proposes_candidate_usernames() -> None:
    recon = bundled_specialists(bundled_registry())["email-recon"]

    assert recon.accepts == {EntityType.EMAIL}
    assert recon.adapters == (
        "user-scanner",
        "email-domain",
        "web-search",
        "xposedornot",
        "gravatar",
    )
    for instruction in ("propose_entity", "type `username`", "local part", "untrusted"):
        assert instruction in recon.prompt


@pytest.mark.parametrize("entity_type", [EntityType.PLATFORM, EntityType.BREACH])
def test_no_builtin_specialist_accepts_platforms_or_breaches(entity_type: EntityType) -> None:
    # So they receive no leads either (ADR-0032, ADR-0037).
    specialists = bundled_specialists(bundled_registry()).values()

    assert [s.name for s in specialists if entity_type in s.accepts] == []


def test_optional_model_and_max_steps_load_when_specified(tmp_path: Path) -> None:
    content = """\
+++
name = "infra-mapper"
description = "Maps a domain's infrastructure"
accepts = ["domain"]
adapters = ["dns"]
model = "anthropic:claude-sonnet-5-5"
max_steps = 12
+++
Map infrastructure and report findings.
"""
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    specialist = read_specialist_file(path, fixture_registry())

    assert specialist.model == "anthropic:claude-sonnet-5-5"
    assert specialist.max_steps == 12
    assert specialist.prompt == "Map infrastructure and report findings."


def test_a_specialist_may_list_an_unpinned_adapter_from_the_registry(tmp_path: Path) -> None:
    content = """\
+++
name = "email-recon"
description = "Checks email accounts"
accepts = ["email"]
adapters = ["holehe"]
+++
Run holehe on the lead's subject email addresses and report what it finds.
"""
    path = write_specialist(tmp_path, "email-recon.md", content)

    specialist = read_specialist_file(path, fixture_registry())

    assert specialist.name == "email-recon"
    assert specialist.accepts == frozenset({EntityType.EMAIL})
    assert specialist.adapters == ("holehe",)


def test_unknown_front_matter_key_is_refused_naming_the_file_and_key(tmp_path: Path) -> None:
    content = GOOD_SPECIALIST.replace("max_steps = 20\n", "").replace(
        'adapters = ["dns", "subfinder"]\n',
        'adapters = ["dns", "subfinder"]\npriority = 1\n',
    )
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    message = str(caught.value)
    assert str(path) in message
    assert "priority: unknown key" in message


def test_unknown_entity_type_is_refused_naming_the_file_and_key(tmp_path: Path) -> None:
    content = GOOD_SPECIALIST.replace('accepts = ["domain"]', 'accepts = ["domain", "host"]')
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    message = str(caught.value)
    assert str(path) in message
    assert "accepts[1]" in message
    assert "'host'" in message


@pytest.mark.parametrize("adapter", ["censys", "egress-forwarder"])
def test_unknown_adapter_is_refused_naming_the_file_and_key(tmp_path: Path, adapter: str) -> None:
    content = GOOD_SPECIALIST.replace(
        'adapters = ["dns", "subfinder"]', f'adapters = ["dns", "{adapter}"]'
    )
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    message = str(caught.value)
    assert str(path) in message
    assert "adapters[1]" in message
    assert adapter in message


def test_accepts_type_not_taken_by_any_allowlisted_adapter_is_refused_naming_file_and_type(
    tmp_path: Path,
) -> None:
    content = GOOD_SPECIALIST.replace('accepts = ["domain"]', 'accepts = ["domain", "ip"]')
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    message = str(caught.value)
    assert str(path) in message
    assert "accepts" in message
    assert "ip" in message


@pytest.mark.parametrize("missing", ["name", "description", "accepts", "adapters"])
def test_missing_required_key_is_refused_naming_the_file_and_key(
    tmp_path: Path, missing: str
) -> None:
    lines = [
        line for line in GOOD_SPECIALIST.splitlines(keepends=True) if not line.startswith(missing)
    ]
    path = write_specialist(tmp_path, "infra-mapper.md", "".join(lines))

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    message = str(caught.value)
    assert str(path) in message
    assert f"{missing}: missing key" in message


@pytest.mark.parametrize(
    ("old", "new", "key"),
    [
        ('name = "infra-mapper"', 'name = "Infra_Mapper"', "name"),
        (
            'description = "Maps a domain\'s DNS records and subdomains"',
            'description = "   "',
            "description",
        ),
        ('accepts = ["domain"]', "accepts = []", "accepts"),
        ('adapters = ["dns", "subfinder"]', "adapters = []", "adapters"),
        ('adapters = ["dns", "subfinder"]', 'adapters = ["dns"]\nmodel = "gpt-5"', "model"),
        ('adapters = ["dns", "subfinder"]', 'adapters = ["dns"]\nmax_steps = 0', "max_steps"),
        ("adapters =", 'proposed_for = "entities"\nadapters =', "proposed_for"),
        ("adapters =", 'results_propose = "no"\nadapters =', "results_propose"),
        ('adapters = ["dns", "subfinder"]', 'adapters = ["dns"]\nmax_steps = true', "max_steps"),
        ('adapters = ["dns", "subfinder"]', 'adapters = ["dns"]\nmax_steps = "20"', "max_steps"),
    ],
)
def test_invalid_front_matter_values_are_refused_naming_file_and_key(
    tmp_path: Path, old: str, new: str, key: str
) -> None:
    path = write_specialist(tmp_path, "infra-mapper.md", GOOD_SPECIALIST.replace(old, new))

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    message = str(caught.value)
    assert str(path) in message
    assert f"\n  - {key}: " in message


@pytest.mark.parametrize(
    "content",
    [
        "No front matter at all.\n",
        '+++\nname = "infra-mapper"\n',
        "---\nname: infra-mapper\n---\nPrompt.\n",
        "+++\nname = [\n+++\nPrompt.\n",
    ],
)
def test_malformed_front_matter_is_refused_naming_the_file(tmp_path: Path, content: str) -> None:
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    assert str(path) in str(caught.value)


def test_empty_prompt_body_is_refused_naming_the_file(tmp_path: Path) -> None:
    content = """\
+++
name = "infra-mapper"
description = "Maps domains"
accepts = ["domain"]
adapters = ["dns"]
+++

"""
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    message = str(caught.value)
    assert str(path) in message
    assert "prompt" in message


def test_non_utf8_specialist_file_is_refused_naming_the_file(tmp_path: Path) -> None:
    path = tmp_path / "infra-mapper.md"
    path.write_bytes(b'+++\nname = "\xff"\n+++\nPrompt.\n')

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    assert str(path) in str(caught.value)


def test_load_specialists_refuses_filename_that_disagrees_with_name(tmp_path: Path) -> None:
    path = write_specialist(tmp_path, "wrong-name.md", GOOD_SPECIALIST)

    with pytest.raises(SpecialistError) as caught:
        load_specialists(tmp_path, fixture_registry())

    message = str(caught.value)
    assert str(path) in message
    assert "name" in message


def test_unknown_adapter_and_uncovered_accepts_type_are_reported_together(tmp_path: Path) -> None:
    content = GOOD_SPECIALIST.replace('accepts = ["domain"]', 'accepts = ["domain", "ip"]').replace(
        'adapters = ["dns", "subfinder"]', 'adapters = ["dns", "censys"]'
    )
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    lines = str(caught.value).splitlines()
    assert lines[0] == f"{path}:"
    assert lines[1].startswith("  - adapters[1]: unknown adapter 'censys'; known adapters: ")
    assert lines[2:] == [
        "  - accepts[1]: entity type 'ip' is not accepted by any allowlisted adapter (dns)"
    ]


def test_front_matter_registry_and_prompt_errors_are_reported_together(tmp_path: Path) -> None:
    content = """\
+++
name = "infra-mapper"
description = "Maps domains"
accepts = ["domain"]
adapters = ["dns", "censys"]
max_steps = 0
priority = 1
+++

"""
    path = write_specialist(tmp_path, "infra-mapper.md", content)

    with pytest.raises(SpecialistError) as caught:
        read_specialist_file(path, fixture_registry())

    message = str(caught.value)
    assert message.startswith(f"{path}:\n")
    assert "  - max_steps: " in message
    assert "  - priority: unknown key" in message
    assert "  - adapters[1]: unknown adapter 'censys'" in message
    assert "  - prompt: must not be empty" in message


def test_load_specialists_reports_every_invalid_file(tmp_path: Path) -> None:
    unknown_key = write_specialist(
        tmp_path,
        "a-mapper.md",
        GOOD_SPECIALIST.replace('name = "infra-mapper"', 'name = "a-mapper"\npriority = 1'),
    )
    wrong_name = write_specialist(tmp_path, "b-mapper.md", GOOD_SPECIALIST)
    write_specialist(
        tmp_path,
        "infra-mapper.md",
        GOOD_SPECIALIST,
    )

    with pytest.raises(SpecialistError) as caught:
        load_specialists(tmp_path, fixture_registry())

    message = str(caught.value)
    assert f"{unknown_key}:\n  - priority: unknown key" in message
    assert f"{wrong_name}:\n  - name: 'infra-mapper' does not match filename 'b-mapper'" in message
