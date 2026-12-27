from dataclasses import replace
import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from walk_bridge.server import create_app


def key():
    return str(uuid.uuid4())


def test_desktop_identity_and_history(isolated_config, monkeypatch):
    app = create_app(replace(isolated_config, mobile_only=True), mobile_password="test")
    codex = app.state.router.direct.app_server
    tid = key()
    seen = []
    turns = [dict(id="1", status="completed", items=[
        dict(type="userMessage", content=[dict(type="text", text="hello")]),
        dict(type="agentMessage", phase="commentary", text="working"),
        dict(type="agentMessage", phase="final_answer", text="answer")])]
    monkeypatch.setattr(codex, "list_desktop_threads", lambda: [
        dict(id=tid, name="Test", cwd=str(isolated_config.default_cwd))])
    monkeypatch.setattr(codex, "get_history", lambda t: turns)
    writer = app.state.router.direct._controller_for("walk-app-server", tid)
    assert writer is not codex

    def submit(t, text, **kw):
        seen.append((t,text))
        turns.append(dict(id="2", items=[dict(type="agentMessage",text="again")]))
        return SimpleNamespace(external_session_id=t, status="completed")
    monkeypatch.setattr(writer,"submit_turn",submit)
    with TestClient(app) as c:
        path = "/api/desktop/codex"
        assert c.get(path).status_code == 401
        c.auth = ("walk","test")
        assert c.get(path).json()[0]["id"] == tid
        assert "cwd" not in c.get(path).json()[0]
        assert c.get(path+"/"+key()).status_code == 404
        sid = c.get(path+"/"+tid).json()["session"]
        assert c.get(path+"/"+tid).json()["session"] == sid
        assert len(c.get("/api/mobile/history/"+sid).json()["messages"]) == 2
        msg = c.get("/api/wrist").json()[0]
        assert c.get("/api/wrist/"+msg["id"]).json()["body"] == "answer"
        req = dict(provider="codex",thread=tid,prompt="continue",request_id=key())
        assert c.post("/api/desktop/turn",json=req).json()["thread"] == tid
        assert c.post("/api/desktop/turn",json=req).status_code == 409
        assert seen == [(tid,"continue")]
        assert c.get("/api/wrist").json()[0]["body"] == "again"
        assert c.post("/api/desktop/turn",json=dict(req,thread="",project="..")).status_code == 400


@pytest.mark.parametrize("provider", ["claude", "antigravity-desktop"])
def test_provider_resume_without_copy(isolated_config,monkeypatch,provider):
    cfg = replace(isolated_config, mobile_only=True)
    app = create_app(cfg,mobile_password="test")
    tid = key()
    if provider == "claude":
        p = cfg.claude_projects_dir / "demo" / (tid+".jsonl")
        event = dict(sessionId=tid, cwd=str(cfg.default_cwd), type="user", message=dict(content="test"))
        monkeypatch.setattr(app.state.router.adapters["claude"],"_find_cli",lambda:"claude")
    else:
        p = cfg.antigravity_brain_dir / tid / ".system_generated/logs/transcript.jsonl"
        event = dict(type="USER_INPUT",source="USER_EXPLICIT",status="DONE",content="test")
        monkeypatch.setattr("walk_bridge.desktop.agentapi",lambda:["agentapi"])
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(event)+"\n")
    calls=[]
    def run(args,cwd):
        calls.append(args)
        return dict(session_id=tid)
    monkeypatch.setattr("walk_bridge.desktop.run_cli",run)
    with TestClient(app) as c:
        c.auth=("walk","test")
        assert c.get("/api/desktop/"+provider).json()[0]["id"] == tid
        req=dict(provider=provider,thread=tid,prompt="hello",request_id=key())
        assert c.post("/api/desktop/turn",json=req).json()["thread"] == tid
        assert tid in calls[0]
        assert ("--resume" if provider=="claude" else "--as-user") in calls[0]
        assert "new-conversation" not in calls[0]


def test_new_project_dispatched_in_exact_directory(isolated_config,monkeypatch):
    app = create_app(replace(isolated_config, mobile_only=True), mobile_password="test")
    codex = app.state.router.direct.app_server
    tid = key()
    project = isolated_config.default_cwd
    seen = []
    def create(cwd, model=None):
        seen.append(cwd)
        return SimpleNamespace(external_session_id=tid)
    monkeypatch.setattr(app.state.router.direct, "_controller_for", lambda *args: codex)
    monkeypatch.setattr(codex,"create_session",create)
    monkeypatch.setattr(codex,"submit_turn",lambda *args, **kwargs:
        SimpleNamespace(external_session_id=tid,status="completed"))
    monkeypatch.setattr(codex,"list_desktop_threads",lambda:[dict(id=tid,cwd=str(project))])
    monkeypatch.setattr(codex,"get_history",lambda t:[])
    with TestClient(app) as c:
        c.auth=("walk","test")
        result=c.post("/api/desktop/turn",json=dict(provider="codex",project=project.name,
                                                     prompt="start",request_id=key()))
        assert result.json()["thread"] == tid
        assert seen == [str(project.resolve())]


def test_project_recency_uses_nested_edits_and_ignores_generated_files(isolated_config):
    import os
    root = isolated_config.workspaces_root
    for path, stamp in [("demo-project/src/a.py", 100), ("other-app/src/deep/b.py", 200),
                        ("demo-project/node_modules/dependency/file", 300), (".hidden/x", 400)]:
        f = root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()
        os.utime(f, (stamp, stamp))
    app = create_app(replace(isolated_config, mobile_only=True), mobile_password="test")
    with TestClient(app) as c:
        assert c.get("/api/mobile/projects").status_code == 401
        c.auth = ("walk", "test")
        assert c.get("/api/mobile/projects").json()["workspaces"] == ["other-app", "demo-project"]
        assert c.get("/api/state").json()["last_project"] == ""
        app.state.router.store.db.create_session(provider="codex", external_session_id=key(),
            source="bridge", project="demo-project", cwd=str(root/"demo-project"), title="demo",
            control_method="walk-app-server")
        assert c.get("/api/state").json()["last_project"] == "demo-project"
