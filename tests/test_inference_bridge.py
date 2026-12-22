from io import BytesIO
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
from niblit_brain import NiblitCloudBrain

import server


class FakeCloudClient:
    def __init__(self, *, stream_error=False):
        self.payloads = []
        self.stream_error = stream_error

    async def health(self):
        return {"status": "ok"}

    async def list_models(self):
        return {
            "object": "list",
            "data": [{"id": "qwen2.5-coder-3b", "object": "model"}],
        }

    async def chat_completion(self, payload):
        self.payloads.append(payload)
        return {"id": "chat-1", "model": payload["model"], "choices": []}

    async def open_chat_stream(self, payload):
        if self.stream_error:
            raise RuntimeError("cloud_unreachable: refused")
        self.payloads.append(payload)
        return BytesIO(
            b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            b"data: [DONE]\n\n"
        )

    async def iter_chat_stream(self, response):
        try:
            while line := await __import__("asyncio").to_thread(response.readline):
                yield line
        finally:
            response.close()


def test_core_model_inventory_comes_from_cloud(monkeypatch):
    client = FakeCloudClient()
    patch_cloud_client(monkeypatch, client)
    with TestClient(server.app) as api:
        response = api.get("/v1/inference/models")
    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "qwen2.5-coder-3b"


def test_core_forwards_model_and_messages(monkeypatch):
    client = FakeCloudClient()
    patch_cloud_client(monkeypatch, client)
    with TestClient(server.app) as api:
        response = api.post(
            "/v1/inference/chat",
            json={
                "model": "llama3.2-1b",
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 32,
                "temperature": 0.1,
            },
        )
    assert response.status_code == 200
    assert client.payloads[0]["model"] == "llama3.2-1b"
    assert client.payloads[0]["max_tokens"] == 32
    assert client.payloads[0]["metadata"]["source"] == "niblit-core"


def test_core_streams_cloud_sse(monkeypatch):
    client = FakeCloudClient()
    patch_cloud_client(monkeypatch, client)
    with TestClient(server.app) as api:
        response = api.post(
            "/v1/inference/chat",
            json={
                "model": "qwen2.5-coder-3b",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": True,
            },
        )
    assert response.status_code == 200
    assert "hello" in response.text
    assert "[DONE]" in response.text


def test_core_answers_ui_streaming_body_through_port_gate(monkeypatch):
    import asyncio

    class DelayedCloudClient(FakeCloudClient):
        async def open_chat_stream(self, payload):
            # The UI body waits on Cloud before the stream starts; the port
            # gate must not report a client disconnect during that wait.
            await asyncio.sleep(0.05)
            return await super().open_chat_stream(payload)

    client = DelayedCloudClient()
    patch_cloud_client(monkeypatch, client)
    with TestClient(server.app) as api:
        response = api.post(
            "/v1/inference/chat",
            json={
                "model": "qwen2.5-coder-3b",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "temperature": 0.2,
                "max_tokens": 64,
            },
        )
    assert response.status_code == 200
    assert "hello" in response.text
    assert "[DONE]" in response.text
    assert client.payloads[0]["stream"] is True


def test_core_returns_structured_error_before_stream(monkeypatch):
    client = FakeCloudClient(stream_error=True)
    patch_cloud_client(monkeypatch, client)
    with TestClient(server.app) as api:
        response = api.post(
            "/v1/inference/chat",
            json={
                "messages": [{"role": "user", "content": "hello"}],
                "stream": True,
            },
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "cloud_unreachable"

def test_cloud_brain_sync_chat_uses_shared_core_inference_admission(monkeypatch):
    from contextlib import contextmanager
    from niblit_brain import NiblitCloudBrain
    import modules.task_admission as admission

    owners=[]
    @contextmanager
    def admitted(owner):
        owners.append(owner)
        yield

    monkeypatch.setattr(admission,'admitted',admitted)
    brain=NiblitCloudBrain(base_url='http://127.0.0.1:8791',timeout=3)
    brain._request_json=lambda path,payload=None:{'path':path,'payload':payload}
    payload={'model':'qwen2.5-coder-3b','messages':[{'role':'user','content':'hello'}]}
    result=brain.chat_completion_sync(payload)
    assert result=={'path':'/v1/chat/completions','payload':payload}
    assert owners==['core_inference']


def test_cloud_brain_model_catalog_uses_authoritative_detail_endpoint():
    from niblit_brain import NiblitCloudBrain

    brain=NiblitCloudBrain(base_url='http://127.0.0.1:8791',timeout=3)
    brain._request_json=lambda path,payload=None:{'default':'qwen2.5-coder-3b'} if path=='/v1/models/detail' else {}
    assert brain.model_catalog_sync()['default']=='qwen2.5-coder-3b'


def test_cloud_brain_json_transport_disables_environment_proxies_and_redirects(monkeypatch):
    import httpx
    from niblit_brain import NiblitCloudBrain

    observed={}
    class Response:
        status_code=200
        text='{"data":[]}'
        def json(self):
            return {'data':[]}

    class Client:
        def __init__(self, **kwargs):
            observed['options']=kwargs
        def __enter__(self):
            return self
        def __exit__(self,*_args):
            return False
        def request(self,method,url,headers=None,json=None):
            observed.update(method=method,url=url,headers=headers,json=json)
            return Response()

    monkeypatch.setattr(httpx,'Client',Client)
    monkeypatch.setenv('HTTP_PROXY','http://127.0.0.1:9')
    monkeypatch.setenv('NO_PROXY','')
    brain=NiblitCloudBrain(base_url='http://127.0.0.1:8791',api_key='test-only')
    assert brain._request_json('/v1/models')=={'data':[]}
    assert observed['options']['trust_env'] is False
    assert observed['options']['follow_redirects'] is False
    assert observed['headers']['X-API-Key']=='test-only'


def test_cloud_brain_refuses_redirect_before_following_it(monkeypatch):
    import httpx
    from niblit_brain import NiblitCloudBrain

    observed=[]
    class Response:
        status_code=302
        text='redirect'
    class Client:
        def __init__(self, **_kwargs): pass
        def __enter__(self): return self
        def __exit__(self,*_args): return False
        def request(self,method,url,headers=None,json=None):
            observed.append((method,url,headers,json))
            return Response()

    monkeypatch.setattr(httpx,'Client',Client)
    brain=NiblitCloudBrain(base_url='http://127.0.0.1:8791',api_key='test-only')
    import pytest
    with pytest.raises(RuntimeError,match='cloud_redirect_refused'):
        brain._request_json('/v1/models')
    assert len(observed)==1

def patch_cloud_client(monkeypatch, client):
    monkeypatch.setitem(
        sys.modules,
        "niblit_brain",
        SimpleNamespace(
            NiblitCloudBrain=NiblitCloudBrain,
            get_niblit_cloud_brain=lambda: client,
        ),
    )
    import modules.local_large_inference as large_inference
    monkeypatch.setattr(large_inference, "selected_cloud_brain", lambda _model: client)

    async def no_additional_models():
        return []

    monkeypatch.setattr(large_inference, "additional_local_models", no_additional_models)




def test_cloud_stream_refuses_redirect_without_using_environment_proxy(monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    import pytest
    from niblit_brain import NiblitCloudBrain

    reached={'first':0,'second':0}
    class SecondHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length=int(self.headers.get('Content-Length','0'))
            if length:self.rfile.read(length)
            reached['second']+=1
            body=b'data: [DONE]\\n\\n'
            self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def log_message(self,*_args): pass
    second=HTTPServer(('127.0.0.1',0),SecondHandler)
    class FirstHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length=int(self.headers.get('Content-Length','0'))
            if length:self.rfile.read(length)
            reached['first']+=1
            self.send_response(302)
            self.send_header('Location',f'http://127.0.0.1:{second.server_port}/redirected')
            self.send_header('Content-Length','0')
            self.send_header('Connection','close')
            self.end_headers()
        def log_message(self,*_args): pass
    first=HTTPServer(('127.0.0.1',0),FirstHandler)
    threads=[Thread(target=server.serve_forever,daemon=True) for server in (first,second)]
    for thread in threads:thread.start()
    try:
        monkeypatch.setenv('HTTP_PROXY','http://127.0.0.1:9')
        monkeypatch.setenv('NO_PROXY','')
        brain=NiblitCloudBrain(base_url=f'http://127.0.0.1:{first.server_port}',
                              api_key='test-only',timeout=3)
        with pytest.raises(RuntimeError,match='cloud_http_302'):
            brain._open_stream({'model':'qwen2.5-coder-3b','messages':[]})
        assert reached=={'first':1,'second':0}
    finally:
        first.shutdown();second.shutdown()
        first.server_close();second.server_close()
        for thread in threads:thread.join(timeout=2)


def test_cloud_brain_model_identity_path_is_encoded_and_digest_is_opt_in():
    from niblit_brain import NiblitCloudBrain

    brain=NiblitCloudBrain(base_url='http://127.0.0.1:8791',timeout=3)
    seen=[]
    brain._request_json=lambda path,payload=None:seen.append(path) or {'artifact':{'sha256':'abc'}}
    result=brain.model_identity_sync('qwen2.5-coder-3b',include_weights_digest=True)
    assert result['artifact']['sha256']=='abc'
    assert seen==['/v1/models/qwen2.5-coder-3b/identity?include_weights_digest=true']


def test_cloud_brain_adds_narrow_core_service_token_only_when_configured(monkeypatch):
    from niblit_brain import NiblitCloudBrain

    monkeypatch.setenv('NIBLIT_CORE_SERVICE_TOKEN','test-core-token-value')
    brain=NiblitCloudBrain(base_url='http://127.0.0.1:8791')
    headers=brain._headers()
    assert headers['X-Niblit-Service-Token']=='test-core-token-value'
    monkeypatch.delenv('NIBLIT_CORE_SERVICE_TOKEN',raising=False)
    headers_without=brain._headers()
    assert 'X-Niblit-Service-Token' not in headers_without
