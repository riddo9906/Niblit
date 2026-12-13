import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import server
from modules import desktop_diagnostics as diagnostics


def test_windows_tauri_origin_can_connect_to_core():
    response = TestClient(server.app).options('/api/desktop/overview', headers={
        'Origin': 'http://tauri.localhost', 'Access-Control-Request-Method': 'GET',
    })
    assert response.status_code == 200
    assert response.headers['access-control-allow-origin'] == 'http://tauri.localhost'


def test_unrelated_browser_origin_is_not_allowed():
    response = TestClient(server.app).options('/api/desktop/overview', headers={
        'Origin': 'https://unrelated.example', 'Access-Control-Request-Method': 'GET',
    })
    assert response.status_code == 400


def test_memory_view_reports_real_counts_and_queries():
    database = SimpleNamespace(data={'facts': [{'key': 'project', 'value': 'SQLite'}]}, lock=threading.RLock(), recall=Mock(return_value=[{'value': 'SQLite'}]))
    core = SimpleNamespace(db=database)
    import modules.llm_chat_memory as chat
    original = chat._instance
    try:
        chat._instance = SimpleNamespace(status=lambda: {'message_count': 2})
        result = diagnostics.desktop_snapshot(core, 'memory', query='SQLite', limit=5)
    finally:
        chat._instance = original
    assert result['memory']['counts']['facts'] == 1
    assert result['records'] == [{'value':'SQLite','summary':'SQLite','confidence':.5}]
    database.recall.assert_called_once_with(query='SQLite', limit=5)


def test_unknown_desktop_section_does_not_create_an_arbitrary_proxy():
    with pytest.raises(ValueError):
        diagnostics.desktop_snapshot(object(), 'https://example.com/private')


def test_architecture_does_not_claim_wiring_when_bridges_are_missing(monkeypatch):
    from modules import multi_repo_orchestrator
    orchestrator = Mock()
    monkeypatch.setattr(multi_repo_orchestrator, 'get_multi_repo_orchestrator', lambda: orchestrator)
    monkeypatch.setattr(diagnostics, 'service_snapshot', lambda *_args: {'available': False})
    result = diagnostics.desktop_snapshot(SimpleNamespace(db=object(), runtime_manager=None), 'architecture')
    assert result['all_checked_connections_ready'] is False
    assert result['wiring_checks']['runtime_manager_present'] is False
    assert result['wiring_checks']['module_event_bridge'] is False
    assert result['wiring_checks']['cloud_reachable'] is False


def _cloud_that_answers_after(delay_seconds):
    """A local stand-in for Cloud whose ``/health`` replies after a delay."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                time.sleep(delay_seconds)
                body = b'{"status": "ready"}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def test_cloud_health_slower_than_one_second_is_still_available(monkeypatch):
    """Cloud /health takes about 1 s, so the probe must outlast 1 s, not tie it."""
    httpd = _cloud_that_answers_after(1.5)
    monkeypatch.setenv('NIBLIT_CLOUD_SERVER_URL', f'http://127.0.0.1:{httpd.server_address[1]}')
    try:
        snapshot = diagnostics.service_snapshot('cloud')
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert diagnostics.CLOUD_HEALTH_TIMEOUT_SECONDS > 1.5
    assert snapshot == {'available': True, 'data': {'status': 'ready'}}


def test_cloud_health_that_never_answers_is_unavailable_within_the_bound(monkeypatch):
    """Headroom is bounded: a Cloud that never answers still returns, as unavailable."""
    httpd = _cloud_that_answers_after(30)
    monkeypatch.setenv('NIBLIT_CLOUD_SERVER_URL', f'http://127.0.0.1:{httpd.server_address[1]}')
    started = time.monotonic()
    try:
        snapshot = diagnostics.service_snapshot('cloud')
    finally:
        httpd.shutdown()
        httpd.server_close()
    elapsed = time.monotonic() - started
    assert snapshot['available'] is False
    assert snapshot['error'] == 'TimeoutError'
    assert elapsed < diagnostics.CLOUD_HEALTH_TIMEOUT_SECONDS + 3


def test_core_database_normalizes_a_path_object(monkeypatch, tmp_path):
    import main
    import sys
    module = sys.modules[main.NiblitCore.__module__]
    constructor = Mock(return_value=object())
    monkeypatch.setattr(module, 'KnowledgeDB', constructor)
    core = SimpleNamespace(config=SimpleNamespace(memory_path=tmp_path/'memory.json'), startup_report=Mock())
    main.NiblitCore._init_database(core)
    constructor.assert_called_once_with(str(tmp_path/'memory.json'))
    core.startup_report.add.assert_called_once_with('db', 'ready')
