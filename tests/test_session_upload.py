"""Unit tests for orchestrator.session_upload — the packageable transcript uploader.

No network: the canopy_web Transport is injected, and turn_synthesis timing is
stubbed so the tests don't depend on transcript-parsing internals.
"""
import json

import pytest

from orchestrator import session_upload
from orchestrator.canopy_web import CanopyError


def _recorder(status=201, body=None):
    calls = []
    payload = json.dumps(body if body is not None else {"slug": "sess-slug", "share_token": "tok123"})

    def transport(method, url, headers, data):
        calls.append({"method": method, "url": url, "headers": headers, "data": data})
        return status, payload

    return transport, calls


def test_upload_full_posts_multipart_and_returns_link(tmp_path, monkeypatch):
    monkeypatch.setattr(session_upload.turn_synthesis, "timespan", lambda p: (None, None))
    monkeypatch.setattr(session_upload.turn_synthesis, "active_seconds", lambda p: 0)
    src = tmp_path / "abc-session-id.jsonl"
    src.write_bytes(b'{"type":"user"}\n{"type":"assistant"}\n')

    transport, calls = _recorder()
    result = session_upload.upload_transcript(
        src, title="My turn", full=True,
        base_url="https://x.test", token="t", transport=transport,
    )

    assert result["slug"] == "sess-slug"
    assert result["share_token"] == "tok123"
    # cli_session_id derives from the filename stem on the full path
    assert result["cli_session_id"] == "abc-session-id"
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://x.test/api/sessions/upload"
    assert call["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert call["headers"]["Authorization"] == "Bearer t"
    # the raw bytes ride in the multipart body, and the title field is present
    assert b'{"type":"user"}' in call["data"]
    assert b'name="title"' in call["data"]


def test_upload_reduced_uses_turn_synthesis(tmp_path, monkeypatch):
    monkeypatch.setattr(session_upload.turn_synthesis, "timespan", lambda p: (None, None))
    monkeypatch.setattr(session_upload.turn_synthesis, "active_seconds", lambda p: 0)
    monkeypatch.setattr(session_upload.turn_synthesis, "synthesize",
                        lambda p: ("real-session-id", ["turn"]))
    monkeypatch.setattr(session_upload.turn_synthesis, "to_share_jsonl",
                        lambda sid, turns: (b'{"reduced":true}\n', 1))
    src = tmp_path / "whatever.jsonl"
    src.write_bytes(b'{"lots":"of noise"}\n')

    transport, calls = _recorder()
    result = session_upload.upload_transcript(
        src, title="Reduced turn",
        base_url="https://x.test", token="t", transport=transport,
    )
    # cli_session_id comes from synthesize(), NOT the filename, on the reduced path
    assert result["cli_session_id"] == "real-session-id"
    assert b'{"reduced":true}' in calls[0]["data"]
    assert b'{"lots":"of noise"}' not in calls[0]["data"]  # raw noise never uploaded


def test_upload_raises_on_non_2xx(tmp_path, monkeypatch):
    monkeypatch.setattr(session_upload.turn_synthesis, "timespan", lambda p: (None, None))
    monkeypatch.setattr(session_upload.turn_synthesis, "active_seconds", lambda p: 0)
    src = tmp_path / "x.jsonl"
    src.write_bytes(b"{}\n")
    transport, _ = _recorder(status=403, body={"detail": "nope"})
    with pytest.raises(CanopyError):
        session_upload.upload_transcript(src, title="t", full=True,
                                         base_url="https://x.test", token="t", transport=transport)


def _stub_timing(monkeypatch):
    monkeypatch.setattr(session_upload.turn_synthesis, "timespan", lambda p: (None, None))
    monkeypatch.setattr(session_upload.turn_synthesis, "active_seconds", lambda p: 0)


def test_upload_pins_workspace_from_env(tmp_path, monkeypatch):
    """canopy#1307: CANOPY_WEB_WORKSPACE routes the upload to the tenant path."""
    _stub_timing(monkeypatch)
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "connect")
    src = tmp_path / "s.jsonl"
    src.write_bytes(b'{"type":"user"}\n')
    transport, calls = _recorder()
    session_upload.upload_transcript(src, title="t", full=True, base_url="https://x.test",
                                     token="t", transport=transport)
    assert calls[0]["url"] == "https://x.test/api/w/connect/sessions/upload"


def test_upload_explicit_workspace_beats_env(tmp_path, monkeypatch):
    _stub_timing(monkeypatch)
    monkeypatch.setenv("CANOPY_WEB_WORKSPACE", "dimagi")
    src = tmp_path / "s.jsonl"
    src.write_bytes(b'{"type":"user"}\n')
    transport, calls = _recorder()
    session_upload.upload_transcript(src, title="t", full=True, base_url="https://x.test",
                                     token="t", transport=transport, workspace="connect")
    assert calls[0]["url"] == "https://x.test/api/w/connect/sessions/upload"


def test_upload_without_workspace_stays_flat(tmp_path, monkeypatch):
    _stub_timing(monkeypatch)
    monkeypatch.delenv("CANOPY_WEB_WORKSPACE", raising=False)
    src = tmp_path / "s.jsonl"
    src.write_bytes(b'{"type":"user"}\n')
    transport, calls = _recorder()
    session_upload.upload_transcript(src, title="t", full=True, base_url="https://x.test",
                                     token="t", transport=transport)
    assert calls[0]["url"] == "https://x.test/api/sessions/upload"


def test_workspace_required_error_names_the_fix(tmp_path, monkeypatch):
    _stub_timing(monkeypatch)
    monkeypatch.delenv("CANOPY_WEB_WORKSPACE", raising=False)
    src = tmp_path / "s.jsonl"
    src.write_bytes(b'{"type":"user"}\n')
    from orchestrator.canopy_web import WORKSPACE_REQUIRED_TYPE
    transport, _calls = _recorder(status=422, body={"type": WORKSPACE_REQUIRED_TYPE,
                                                     "title": "No workspace"})
    with pytest.raises(CanopyError, match="--workspace"):
        session_upload.upload_transcript(src, title="t", full=True, base_url="https://x.test",
                                         token="t", transport=transport)


def test_agent_turn_passes_workspace_to_upload(tmp_path, monkeypatch):
    """`canopy agent turn --upload --workspace connect` reaches the uploader."""
    from click.testing import CliRunner
    from orchestrator import agent_cli

    seen = {}

    def fake_upload(path, **kw):
        seen.update(kw)
        return {"slug": "s", "share_token": "k", "cli_session_id": "sid"}

    class FakeClient:
        def post_turn(self, **kw):
            return {"ok": True}

    monkeypatch.setattr(session_upload, "upload_transcript", fake_upload)
    monkeypatch.setattr(agent_cli, "_client", lambda slug: FakeClient())
    src = tmp_path / "s.jsonl"
    src.write_bytes(b"{}\n")
    res = CliRunner().invoke(agent_cli.agent, ["turn", "--slug", "ace", "--title", "t", "--upload",
                                               "--transcript", str(src), "--workspace", "connect"])
    assert res.exit_code == 0, res.output
    assert seen["workspace"] == "connect"
