"""Chat memory keeps a durable source field; old databases migrate in place."""
import sqlite3

from modules.llm_chat_memory import LLMChatMemory


def _old_database(path):
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE chat_history (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            role       TEXT    NOT NULL,
            content    TEXT    NOT NULL,
            ts         REAL    NOT NULL,
            session_id TEXT    DEFAULT '',
            model      TEXT    NOT NULL DEFAULT ''
        )"""
    )
    conn.execute(
        "INSERT INTO chat_history(role,content,ts,session_id,model) VALUES(?,?,?,?,?)",
        ("user", "old question", 1.0, "s-old", ""),
    )
    conn.execute(
        "INSERT INTO chat_history(role,content,ts,session_id,model) VALUES(?,?,?,?,?)",
        ("assistant", "old answer", 2.0, "s-old", "old-model"),
    )
    conn.commit()
    conn.close()


def test_old_database_migrates_and_keeps_existing_rows(tmp_path):
    path = str(tmp_path / "chat.sqlite")
    _old_database(path)
    memory = LLMChatMemory(path)
    with memory._connect() as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(chat_history)")]
        rows = conn.execute(
            "SELECT role, content, model, source FROM chat_history ORDER BY id"
        ).fetchall()
    assert "source" in columns
    assert [tuple(row) for row in rows] == [
        ("user", "old question", "", ""),
        ("assistant", "old answer", "old-model", ""),
    ]
    assert memory.message_count() == 2


def test_add_exchange_stores_source_and_later_read_returns_it(tmp_path):
    memory = LLMChatMemory(str(tmp_path / "chat.sqlite"))
    assert memory.add_exchange(
        "new question", "new answer", model="qwen2.5-coder-3b", source="cloud_managed_gguf"
    )
    records = memory.load_records()
    assert [(r["role"], r["model"], r["source"]) for r in records] == [
        ("user", "", ""),
        ("assistant", "qwen2.5-coder-3b", "cloud_managed_gguf"),
    ]
    # The model context view keeps its existing role/content contract.
    assert memory.load_messages() == [
        {"role": "user", "content": "new question"},
        {"role": "assistant", "content": "new answer"},
    ]
