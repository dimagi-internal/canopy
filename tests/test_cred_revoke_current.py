"""`canopy cred revoke-current`: ends the one canopy token this session holds, and no other."""
import json

import pytest
from click.testing import CliRunner

from orchestrator import canopy_web
from orchestrator.cli import main

TURN = "turn 599fad3b on box (turn-scoped)"


class Web:
    """canopy-web's tokens: who sent which is known only from the client it names on a request, as there."""

    def __init__(self):
        self.tokens = {"cpat_turn": (1, TURN), "cpat_stored": (2, "hal agent"), "cpat_other": (3, TURN)}
        self.used, self.dead, self.deletes = {}, set(), []
        self.stamps = True

    def __call__(self, method, url, headers, body):
        raw = headers["Authorization"].removeprefix("Bearer ")
        if raw not in self.tokens or self.tokens[raw][0] in self.dead:
            return 401, '{"detail": "Unauthorized"}'
        if self.stamps:
            self.used[self.tokens[raw][0]] = headers.get("User-Agent")
        path = url.split("example.test", 1)[1]
        if (method, path) == ("GET", "/api/tokens/"):
            return 200, json.dumps([{"id": i, "label": label, "last_used_client": self.used.get(i), "revoked_at": None}
                                    for i, label in self.tokens.values()])
        if method == "DELETE" and path.startswith("/api/tokens/"):
            self.deletes.append(int(path.strip("/").split("/")[-1]))
            self.dead.add(self.deletes[-1])
            return 204, ""
        assert (method, path) == ("GET", "/api/me/")
        return 200, "{}"


@pytest.fixture
def web(monkeypatch):
    fake = Web()
    monkeypatch.setattr(canopy_web, "urllib_transport", fake)
    monkeypatch.setattr(canopy_web, "resolve_base_url", lambda base=None: "https://example.test")
    monkeypatch.setattr(canopy_web, "resolve_token", lambda token=None, **kw: "cpat_stored")
    monkeypatch.setenv("CANOPY_WEB_PAT", "cpat_turn")
    return fake


def revoke():
    r = CliRunner().invoke(main, ["cred", "revoke-current"])
    assert "cpat_" not in r.output
    return r.exit_code, r.output


def test_it_ends_exactly_the_token_this_session_holds_and_says_its_kind(web):
    code, out = revoke()
    assert code == 0 and web.deletes == [1]
    assert "turn's own login" in out and "401" in out
    assert "another login" in out         # its commands act with the stored one, which is not touched


def test_with_none_in_the_environment_it_is_the_one_the_commands_act_with(web, monkeypatch):
    monkeypatch.delenv("CANOPY_WEB_PAT")
    code, out = revoke()
    assert code == 0 and web.deletes == [2] and "stored" in out and "another login" not in out


def test_a_token_it_cannot_single_out_is_never_guessed(web):
    web.stamps = False
    code, out = revoke()
    assert code != 0 and web.deletes == [] and "nothing was revoked" in out


def test_a_token_that_is_dead_already_is_said_to_be(web):
    web.dead.add(1)
    code, out = revoke()
    assert code == 0 and web.deletes == [] and "already" in out


@pytest.mark.parametrize("held", ["cct_x", "cact_x", "crt_x"])
def test_a_token_of_another_kind_is_named_and_left(web, monkeypatch, held):
    monkeypatch.setenv("CANOPY_WEB_PAT", held)
    monkeypatch.setattr(canopy_web, "urllib_transport", lambda *a: pytest.fail("asked canopy-web"))
    r = CliRunner().invoke(main, ["cred", "revoke-current"])
    assert r.exit_code != 0 and "nothing was revoked" in r.output and held not in r.output


def test_a_borrowed_operator_token_is_not_the_sessions_own(web, monkeypatch):
    def refuse(token=None, **kw):
        raise canopy_web.AgentIdentityError("CANOPY_WEB_PAT holds the operator's workbench-token")
    monkeypatch.setattr(canopy_web, "resolve_token", refuse)
    monkeypatch.setattr(canopy_web, "_operator_token", lambda: "cpat_turn")
    code, out = revoke()
    assert code != 0 and web.deletes == [] and "nothing was revoked" in out


def test_a_revocation_canopy_web_did_not_do_is_a_failure(web, monkeypatch):
    real = web.__call__
    monkeypatch.setattr(canopy_web, "urllib_transport",
                        lambda m, *a: (403, '{"detail": "no"}') if m == "DELETE" else real(m, *a))
    code, out = revoke()
    assert code != 0 and "still works" in out
