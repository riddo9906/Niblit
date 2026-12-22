"""Durable admission audit for owner niblit_chat through the memory desk API."""
from fastapi.testclient import TestClient

from modules.memory_laboratory import web
from modules.memory_laboratory.runtime import MemoryRuntime
from test_memory_laboratory_gateway import Backend, gateway


def test_niblit_chat_acquire_and_finish_leave_durable_audit_rows(tmp_path):
    g = gateway(tmp_path, Backend())
    private = tmp_path / "runtime/client-portal"
    private.mkdir(parents=True)
    (private / "gguf-api-key").write_text("test-local-tutor-key-not-a-real-secret-12345")
    app = web.create_app(g, root=tmp_path, port=8772, runtime=MemoryRuntime(g))
    client = TestClient(app)
    headers = {"authorization": "Bearer test-local-tutor-key-not-a-real-secret-12345"}
    request_id = "a" * 32

    response = client.post(
        "/api/local-tutor/task/acquire",
        json={"owner": "niblit_chat", "request_id": request_id},
        headers=headers,
    )
    assert response.status_code == 200
    token = response.json()["token"]
    assert client.post(
        "/api/local-tutor/task/finish",
        json={"token": token, "uncertain": False},
        headers=headers,
    ).status_code == 200

    # The single-flight row is gone, but the audit rows stay after finish.
    with g.db() as db:
        assert db.execute("SELECT COUNT(*) FROM task_admission").fetchone()[0] == 0
        rows = db.execute(
            "SELECT request_id, owner, decision, reason FROM task_admission_audit ORDER BY id"
        ).fetchall()
    assert [(r["request_id"], r["owner"], r["decision"]) for r in rows] == [
        (request_id, "niblit_chat", "acquired"),
        (request_id, "niblit_chat", "finished"),
    ]
    assert all(r["reason"] for r in rows)


def test_other_owners_do_not_write_chat_audit_rows(tmp_path):
    g = gateway(tmp_path, Backend())
    authority = __import__("modules.task_admission", fromlist=["TaskAuthority"]).TaskAuthority(g)
    lease = authority.acquire("core_inference")
    authority.finish(lease["token"])
    with g.db() as db:
        assert db.execute("SELECT COUNT(*) FROM task_admission_audit").fetchone()[0] == 0
