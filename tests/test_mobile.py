from dataclasses import replace
import threading

from fastapi.testclient import TestClient
from walk_bridge.server import create_app


def test_mobile_pairing_and_pinned_watch_reply(isolated_config, monkeypatch):
    cfg = replace(isolated_config, mobile_only=True)
    app = create_app(cfg, mobile_password="local-test-only", pairing_key="one-time")
    router = app.state.router
    db = router.store.db
    a, b = [db.create_session(provider="codex", source="bridge", title=name,
                              external_session_id=name, control_method="walk-app-server")
            for name in ("A", "B")]
    message = db.append_message(session_id=a["id"], role="assistant", markdown_text="Z"*3100)
    sent = []
    finished = threading.Event()
    def submit(sid, text, **kwargs):
        sent.append((sid, text, kwargs["request_id"]))
        finished.set()
    monkeypatch.setattr(router.direct, "submit_turn", submit)
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/api/wrist").status_code == 401
        assert client.get("/api/mobile/inbox").status_code == 401
        assert client.post("/pair", headers={"X-Walk-Pair":"bad"}).status_code == 403
        assert client.post("/pair", headers={"X-Walk-Pair":"one-time"}).status_code == 204
        assert client.post("/pair", headers={"X-Walk-Pair":"one-time"}).status_code == 403
        assert client.get("/api/state").json()["active_session"] is None
        assert client.post("/api/direct/sessions",json={"cwd":"../"}).status_code == 400
        assert client.post("/api/sessions/new",json={}).status_code == 403
        assert client.post("/api/sessions/select",json={"session_id":b["id"]}).is_success
        assert client.get("/api/mobile/inbox").json()["answers"][0]["body"] == "Z"*3100
        assert client.get("/api/mobile/history/"+a["id"]).json()["messages"][0]["id"] == message["id"]
        assert client.get("/api/wrist").json()[0]["session"] == a["id"]
        read = "/api/wrist/"+message["id"]
        assert client.get(read).json()["next"] == 3000
        assert client.get(read+"?offset=3000").json()["body"] == "Z"*100
        reply=dict(message_id=message["id"],session_id=b["id"],text="hello",request_id="test")
        assert client.post("/api/wrist",json=reply).status_code == 409
        reply["session_id"]=a["id"]
        assert client.post("/api/wrist",json=reply).status_code == 202
        assert finished.wait(2)
        assert sent == [(a["id"],"hello","test")]
        assert router.store.active_session_id == b["id"]


def test_mobile_inbox_includes_antigravity_desktop_and_external_id(isolated_config):
    cfg = replace(isolated_config, mobile_only=True)
    app = create_app(cfg, mobile_password="local-test-only", pairing_key="one-time")
    db = app.state.router.store.db
    agy = db.create_session(
        provider="antigravity-desktop",
        source="discovered",
        title="Audit Repo",
        project="tracker",
        external_session_id="11111111-1111-4111-8111-111111111111",
    )
    msg = db.append_message(session_id=agy["id"], role="assistant", markdown_text="Antigravity reply")
    with TestClient(app, base_url="https://testserver") as client:
        client.auth = ("walk", "local-test-only")
        inbox = client.get("/api/mobile/inbox").json()["answers"]
        assert len(inbox) == 1
        assert inbox[0]["id"] == msg["id"]
        assert inbox[0]["provider"] == "antigravity-desktop"
        assert inbox[0]["external_session_id"] == "11111111-1111-4111-8111-111111111111"
        wrist = client.get("/api/wrist").json()
        assert len(wrist) == 1
        assert wrist[0]["session"] == agy["id"]
        assert client.get("/api/wrist/" + msg["id"]).json()["body"] == "Antigravity reply"
