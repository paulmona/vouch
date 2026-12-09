"""The API approvals guide says only what the broker does: its example grant is one the broker accepts."""
import re
from pathlib import Path

from credbroker import client, grants, proxy

GUIDE = (Path(__file__).parents[2] / "docs" / "api-approvals.md").read_text()


def test_the_guides_grant_is_one_the_broker_accepts():
    (toml,) = re.findall(r"```toml\n(\[apis\.radarr\].*?)```", GUIDE, re.S)
    (g,) = grants.parse(toml, lambda host: None)
    assert (g.name, g.upstream, g.header, g.agents, g.allow_plain_http) == (
        "radarr", "http://192.168.0.20:7878", "X-Api-Key: {secret}", ("research",), True)
    (rule,) = g.rules
    assert (rule.name, rule.longest) == ("read", "always")
    # Read only, as the guide says: the list is allowed, and no write is.
    assert grants.find_rule(g, "GET", "/api/v3/movie") is rule
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        assert grants.find_rule(g, method, "/api/v3/movie") is None


def test_the_guides_refusals_are_the_proxys():
    source = Path(proxy.__file__).read_text()
    table = GUIDE.split("| Status | `error` | Meaning |")[1].split("\n\n")[0]
    listed = re.findall(r"\| (\d{3}) \| (.*?) \|", table)
    assert len(listed) == 6
    for status, codes in listed:
        for code in re.findall(r"`([a-z_]+)`", codes):
            assert re.search(rf'{status}, "{code}"', source), (status, code)


def test_the_guides_commands_are_ones_that_exist():
    assert "credbroker revoke <agent> --api <name> <rule>" in GUIDE
    assert client.parse(["revoke", "research", "--api", "radarr", "read"]) == ("revoke", {"agent": "research", "api": "radarr", "rule": "read"})
    assert "/run/credbroker/api.sock" in GUIDE and "sudo browser/setup research::9322" in GUIDE
