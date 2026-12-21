"""Subject hosts and the scope of one adapter on one subject (ADR-0033)."""

import pytest

from vante.schema import AdapterScope, EntityType, Scope, SubjectHosts

HOSTS = SubjectHosts(domains=frozenset({"acme.com"}), ips=frozenset({"192.0.2.1", "2001:db8::1"}))


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://acme.com/team", "acme.com"),
        ("https://www.acme.com/", "acme.com"),
        ("http://a.b.acme.com:8080/x?y", "acme.com"),
        ("https://192.0.2.1/", "192.0.2.1"),
        ("https://[2001:db8::1]/", "2001:db8::1"),
    ],
)
def test_a_url_on_or_under_a_held_domain_or_on_a_held_ip_is_on_a_subject_host(
    url: str, host: str
) -> None:
    assert HOSTS.covering(url) == host


@pytest.mark.parametrize(
    "url",
    [
        "https://notacme.com/",
        "https://acme.com.evil.net/",
        "https://web.archive.org/web/2020/https://acme.com/",
        "https://192.0.2.2/",
        "https://[2001:db8::2]/",
    ],
)
def test_other_hosts_are_not_subject_hosts(url: str) -> None:
    assert HOSTS.covering(url) is None


def test_the_subject_hosts_an_adapter_receives_are_sorted_domains_then_ips() -> None:
    assert HOSTS.values() == ("acme.com", "192.0.2.1", "2001:db8::1")


def test_a_per_host_adapter_is_active_only_on_a_url_on_a_subject_host() -> None:
    def scope(entity_type: EntityType, value: str) -> Scope:
        return AdapterScope.PER_HOST.on(entity_type, value, HOSTS)

    assert scope(EntityType.URL, "https://www.acme.com/team") is Scope.ACTIVE
    assert scope(EntityType.URL, "https://news.example.org/acme") is Scope.PASSIVE
    # Only a URL names a host to fetch.
    assert scope(EntityType.DOMAIN, "acme.com") is Scope.PASSIVE


def test_passive_and_active_adapters_have_one_scope_on_every_subject() -> None:
    url = "https://acme.com/"
    assert AdapterScope.PASSIVE.on(EntityType.URL, url, HOSTS) is Scope.PASSIVE
    assert AdapterScope.ACTIVE.on(EntityType.URL, "https://x.org/", HOSTS) is Scope.ACTIVE


def test_the_widest_adapter_scope_orders_passive_per_host_active() -> None:
    assert AdapterScope.widest([]) is AdapterScope.PASSIVE
    assert AdapterScope.widest([AdapterScope.PASSIVE, AdapterScope.PER_HOST]) is (
        AdapterScope.PER_HOST
    )
    assert AdapterScope.widest([AdapterScope.ACTIVE, AdapterScope.PER_HOST]) is (
        AdapterScope.ACTIVE
    )
