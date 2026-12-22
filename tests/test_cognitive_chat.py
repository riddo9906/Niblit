import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from modules.cognitive_chat import admission, evidence_reply, execute_readonly, inference_snapshot, native_model_profile


@pytest.mark.parametrize('text,intent', [
    ('Which model generated this response?', 'identity'),
    ('so not qwen?', 'identity'),
    ('no local ai model active?', 'identity'),
    ('you are not really what you say you are', 'identity_challenge'),
    ('Perform a complete self-assessment. Do not execute real trades.', 'diagnostic'),
    ('Explain how you would perform a self-assessment', 'retrieval'),
    ('Read file modules/cognitive_chat.py', 'file'),
    ('Research canonical memory durability', 'research'),
    ('Execute powershell to delete a database', 'authorization_required'),
    ('Activate funded trading', 'authorization_required'),
    ('hello', 'conversation'),
    ('Learn name, version from file sample.json for subject demo.package', 'learning'),
    ('Learn from this document and explain what you discovered.', 'learning_clarification'),
    ('Use learned facts for demo.package to build a name@version label.', 'learned_recall'),
])
def test_admission_does_not_confuse_discussion_with_execution(text, intent):
    assert admission(text)[0] == intent


def test_research_evidence_reply_quotes_real_hits_with_provider():
    receipt = {'id': 'r1', 'tool': 'web_search', 'status': 'success',
               'result': '{"query": "eskom", "count": 1, "results": [{"title": "A", '
                         '"url": "https://news.example/a", "provider": "tavily", '
                         '"snippet": "recent item"}]}'}
    reply = evidence_reply('research', {}, [receipt])
    assert 'A — https://news.example/a (provider: tavily)' in reply
    assert 'recent item' in reply


def test_research_evidence_reply_reports_quota_plainly():
    receipt = {'id': 'r2', 'tool': 'web_search', 'status': 'success',
               'result': '{"query": "eskom", "count": 0, "results": [], '
                         '"error": "search failed: web search unavailable: tavily: monthly quota reached (1000/1000)"}'}
    reply = evidence_reply('research', {}, [receipt])
    assert 'no results' in reply.lower()
    assert 'monthly quota reached' in reply


def test_research_evidence_reply_keeps_plain_failure_text():
    receipt = {'id': 'r3', 'tool': 'web_search', 'status': 'error',
               'error': 'search failed: web search unavailable: tavily: monthly quota reached (1000/1000)'}
    reply = evidence_reply('research', {}, [receipt])
    assert 'monthly quota reached' in reply


def test_unknown_identity_never_invents_native_generation():
    facts = {'available_models': [], 'provider':'UNKNOWN', 'endpoint':'UNKNOWN', 'observed_at':'now'}
    reply = evidence_reply('identity_challenge', facts, [])
    assert 'UNKNOWN' in reply and 'no generative model' in reply
    assert "can't assist" not in reply


def test_learning_plan_has_explicit_bounded_permissions():
    intent,plan=admission('Learn name, version from file sample.json for subject demo.package')
    assert intent=='learning'
    name,args=plan[0]
    assert name=='run_learning' and args['subject']=='demo.package'
    assert args['sources']==[{'kind':'workspace_json','path':'sample.json','fields':['name','version']}]
    assert args['max_research_calls']==1 and args['max_accepted_records']==2


def test_explicit_cors_origin_takes_precedence_without_wildcard(monkeypatch):
    import server
    monkeypatch.setattr(server,'_origins','http://localhost:5173')
    monkeypatch.delenv('NIBLIT_CORS_PERMISSIVE',raising=False)
    monkeypatch.setenv('NIBLIT_UI_ORIGINS','http://127.0.0.1:5183')
    assert server._resolve_cors_origins()==['http://127.0.0.1:5183']


def test_dispatch_uses_existing_governance_and_records_real_failure(monkeypatch):
    import modules.core_tool_runtime as runtime
    loop = Mock()
    loop.invoke.return_value = {'status':'success', 'result':{'error':'unavailable'}, 'duration_ms':1}
    monkeypatch.setattr(runtime, 'get_governed_tool_loop', lambda getter: loop)
    result = execute_readonly(object(), [('knowledge_stats', {})])
    loop.invoke.assert_called_once_with('knowledge_stats', {})
    assert result[0]['status'] == 'error' and result[0]['id']
    assert execute_readonly(object(), [('shell', {'command':'anything'})])[0]['status'] == 'rejected'
    assert loop.invoke.call_count == 1


def test_web_search_admission_plan_includes_required_objective():
    intent, plan = admission('Search the web for recent Eskom load shedding news')
    assert intent == 'research' and plan[0][0] == 'web_search'
    assert plan[0][1]['query'].startswith('recent Eskom')
    assert 'objective' in plan[0][1] and plan[0][1]['objective']
    assert 'official' in plan[0][1]['objective'].lower()


def test_web_search_request_routes_to_chat_web_search_tool(monkeypatch):
    import server
    from types import SimpleNamespace

    monkeypatch.setattr(server, 'get_core', lambda: SimpleNamespace(command_registry=None))
    called = {}

    def fake_assistant(core, text, attachment_ids=None, principal_context=None):
        called['text'] = text
        return {'reply': 'handled by chat web_search tool'}

    monkeypatch.setattr(server, '_niblit_assistant_chat', fake_assistant)
    body = server.ChatBody(text='Search the web for one recent news item about Eskom load shedding',
                           model='niblit', use_model=True)
    out = server._chat_sync(body)
    assert out == {'reply': 'handled by chat web_search tool'}
    assert called['text'].startswith('Search the web for')


def test_chat_endpoint_self_assessment_executes_and_persists(monkeypatch):
    import server
    from modules import cognitive_chat, llm_chat_memory
    from fastapi.testclient import TestClient
    facts = {'controller':'Niblit Core','available_models':['qwen2.5-coder-3b'],
             'provider':'niblit-cloud-managed-gguf','endpoint':'managed_cloud_runtime',
             'default_model':'qwen2.5-coder-3b','selected_model':'qwen2.5-coder-3b',
             'status':'observed','observed_at':'now'}
    monkeypatch.setattr(cognitive_chat, 'inference_snapshot', lambda: facts)
    core = SimpleNamespace(command_registry=None)
    monkeypatch.setattr(server, 'get_core', lambda: core)
    loop = Mock()
    loop.invoke.return_value = {'status':'success','result':{'status':'observed'},'duration_ms':1}
    import modules.core_tool_runtime as runtime
    monkeypatch.setattr(runtime, 'get_governed_tool_loop', lambda getter: loop)
    memory = Mock()
    memory.add_exchange.return_value = True
    monkeypatch.setattr(llm_chat_memory,'get_llm_chat_memory',lambda: memory)
    generation = Mock(side_effect=AssertionError('No model needed for diagnostic receipts'))
    monkeypatch.setattr(server, '_niblit_local_completion', generation)
    client = TestClient(server.app)
    result = client.post('/chat',json={'model':'niblit','text':'Perform a safe read-only self-assessment'}).json()
    assert len(result['cognitive']['tools_executed']) == 2
    assert result['persistence']['conversation_saved']
    assert 'Completed' in result['reply']
    assert loop.invoke.call_count == 2
    result = client.post('/chat',json={'model':'niblit','text':'Which model generated this response?'}).json()
    assert 'qwen2.5-coder-3b' in result['reply']
    assert result['niblit_model']['generation_performed'] is False
    assert loop.invoke.call_count == 2
    generation.assert_not_called()


def test_record_id_requires_exact_evidence_and_keeps_scope():
    from modules.memory_laboratory.context import augment_messages
    identifier = '264bd319-1b80-4b37-8c87-d01766391cf5'
    class Gateway:
        def retrieve(self, query, **kwargs):
            assert kwargs['namespace']=='test' and kwargs['principal']=='operator'
            return {'issues':[], 'results':[{'id':'wrong','content':'A stopped trading session',
                    'citation':'old.txt','verification':'verified','confidence':1}]}
    _, report = augment_messages([{'role':'user','content':f'Explain outcome {identifier}'}],
                                gateway=Gateway(),scope=('test','operator'))
    assert not report['citations']
    assert report['issues'] == ['requested_record_not_found_in_retrieved_evidence']


def test_record_id_retains_related_chunks_only():
    from modules.memory_laboratory.context import augment_messages
    identifier = '264bd319-1b80-4b37-8c87-d01766391cf5'
    class Gateway:
        def retrieve(self, query, **kwargs):
            return {'issues':[], 'results':[
                {'id':str(i),'content':text,'citation':source,'verification':'unverified','confidence':.5}
                for i,(text,source) in enumerate([(identifier,'episode#offset=0'),
                    ('Substantive finding','episode#offset=1000'),('Unrelated','other')])]}
    _, report = augment_messages([{'role':'user','content':identifier}],gateway=Gateway(),scope=('t','p'))
    assert report['citations'] == ['episode#offset=0','episode#offset=1000']


def test_gateway_exact_identifier_outranks_semantic_neighbours(tmp_path):
    from test_memory_laboratory_gateway import Backend, gateway, ingest
    backend = Backend()
    g = gateway(tmp_path, backend)
    for i in range(15):
        g.ingest([(f'Canonical memory research neighbour {i}', f'decoy{i}')],
                 source=f'decoy{i}', namespace='test', principal='operator')
    identifier = '264bd319-1b80-4b37-8c87-d01766391cf5'
    g.ingest([(f'Outcome: {identifier}', 'episode#offset=8000')], source='episode',
             namespace='test', principal='operator')
    result = g.retrieve(identifier, namespace='test', principal='operator', limit=4)
    assert identifier in result['results'][0]['content']
    # A foreign namespace cannot gain an exact-match shortcut.
    assert not g.retrieve(identifier, namespace='foreign', principal='operator')['results']


def test_gateway_identifier_split_across_contiguous_chunks(tmp_path):
    from test_memory_laboratory_gateway import Backend, gateway
    from modules.memory_laboratory.context import augment_messages
    g = gateway(tmp_path, Backend())
    identifier = '264bd319-1b80-4b37-8c87-d01766391cf5'
    left, right = 'Observation ' + identifier[:28], identifier[28:] + ' SQLite owns evidence.'
    g.ingest([(left,'episode#offset=0'),(right,f'episode#offset={len(left)}')],
             source='episode',namespace='test',principal='operator')
    result = g.retrieve(identifier, namespace='test',principal='operator')
    assert len(result['results']) == 2
    assert all(h['matched_identifiers']==[identifier] for h in result['results'])
    _, report = augment_messages([{'role':'user','content':identifier}],gateway=g,scope=('test','operator'))
    assert len(report['citations']) == 2 and not report['issues']


def test_inference_snapshot_reads_cloud_model_manager_without_loading_model(monkeypatch):
    brain=SimpleNamespace(model_catalog_sync=Mock(return_value={
        'default':'qwen2.5-coder-3b',
        'aliases':{'local':'qwen2.5-coder-3b'},
        'models':[{'id':'qwen2.5-coder-3b'},{'id':'llama3.2-1b'}],
    }))
    monkeypatch.setitem(sys.modules,'niblit_brain',
                        SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    monkeypatch.delenv('NIBLIT_NATIVE_MODEL_ID',raising=False)
    facts=inference_snapshot()
    brain.model_catalog_sync.assert_called_once_with()
    assert facts['status']=='observed'
    assert facts['provider']=='niblit-cloud-managed-gguf'
    assert facts['registry_owner']=='niblit-cloud-server ModelManager'
    assert facts['selected_model']=='qwen2.5-coder-3b'
    assert facts['generation_performed'] is False


def test_inference_snapshot_rejects_unregistered_native_model(monkeypatch):
    brain=SimpleNamespace(model_catalog_sync=Mock(return_value={
        'default':'qwen2.5-coder-3b',
        'models':[{'id':'qwen2.5-coder-3b'}],
    }))
    monkeypatch.setitem(sys.modules,'niblit_brain',
                        SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    monkeypatch.setenv('NIBLIT_NATIVE_MODEL_ID','missing-model')
    facts=inference_snapshot()
    assert facts['status']=='misconfigured'
    assert facts['issue']=='selected_model_not_registered'
    assert facts['selected_model']=='missing-model'


def test_inference_snapshot_reads_cloud_model_manager_without_loading_model(monkeypatch):
    brain=SimpleNamespace(model_catalog_sync=Mock(return_value={
        'default':'qwen2.5-coder-3b',
        'aliases':{'local':'qwen2.5-coder-3b'},
        'models':[{'id':'qwen2.5-coder-3b'},{'id':'llama3.2-1b'}],
    }))
    monkeypatch.setitem(sys.modules,'niblit_brain',
                        SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    monkeypatch.delenv('NIBLIT_NATIVE_MODEL_ID',raising=False)
    facts=inference_snapshot()
    brain.model_catalog_sync.assert_called_once_with()
    assert facts['status']=='observed'
    assert facts['provider']=='niblit-cloud-managed-gguf'
    assert facts['registry_owner']=='niblit-cloud-server ModelManager'
    assert facts['selected_model']=='qwen2.5-coder-3b'
    assert facts['generation_performed'] is False


def test_inference_snapshot_rejects_unregistered_native_model(monkeypatch):
    brain=SimpleNamespace(model_catalog_sync=Mock(return_value={
        'default':'qwen2.5-coder-3b',
        'models':[{'id':'qwen2.5-coder-3b'}],
    }))
    monkeypatch.setitem(sys.modules,'niblit_brain',
                        SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    monkeypatch.setenv('NIBLIT_NATIVE_MODEL_ID','missing-model')
    facts=inference_snapshot()
    assert facts['status']=='misconfigured'
    assert facts['issue']=='selected_model_not_registered'
    assert facts['selected_model']=='missing-model'


def test_native_model_profile_is_composite_and_does_not_claim_owned_weights(monkeypatch):
    facts={
        'status':'observed',
        'provider':'niblit-cloud-managed-gguf',
        'selected_model':'qwen2.5-coder-3b',
        'default_model':'qwen2.5-coder-3b',
        'available_models':['qwen2.5-coder-3b','llama3.2-1b'],
        'registry_owner':'niblit-cloud-server ModelManager',
    }
    identity={
        'registered':True,
        'context_limit':8192,
        'runtime_options':{'n_threads':4,'n_gpu_layers':-1},
        'artifact':{'file_name':'qwen2.5-coder-3b.gguf','file_size_bytes':123456,
                    'sha256':None,'digest_status':'not_requested'},
        'gguf_metadata_status':'observed',
        'gguf_metadata':{'schema':'niblit.gguf-metadata/1',
                         'model':{'architecture':'qwen2','context_length':32768}},
        'runtime_descriptor':{'loaded':False,'context_limit':8192,'engine':None},
    }
    brain=SimpleNamespace(model_identity_sync=Mock(return_value=identity))
    monkeypatch.setattr('modules.cognitive_chat.inference_snapshot',lambda:facts)
    monkeypatch.setitem(sys.modules,'niblit_brain',
                        SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    profile=native_model_profile()
    brain.model_identity_sync.assert_called_once_with(
        'qwen2.5-coder-3b',include_weights_digest=False)
    assert profile['artifact_identity_status']=='observed'
    assert profile['base_model']['context_limit_tokens']==8192
    assert profile['base_model']['gguf_metadata_status']=='observed'
    assert profile['base_model']['gguf_metadata']['model']['context_length']==32768
    assert profile['runtime_descriptor']['loaded'] is False
    assert profile['base_model']['artifact']['digest_status']=='not_requested'
    assert 'generation_parameters' not in profile
    assert profile['generation_policy']['scope']=='per_request'
    assert profile['schema']=='niblit.native-model/1'
    assert profile['id']=='niblit' and profile['selectable']
    assert profile['kind']=='composite_cognitive_runtime'
    assert profile['execution']['route']=='/chat'
    assert profile['base_model']['id']=='qwen2.5-coder-3b'
    assert profile['learned_parameters']['niblit_specific_checkpoint_registered'] is False
    assert profile['learned_parameters']['niblit_specific_trained_weights'] is False
    assert profile['learned_parameters']['niblit_specific_trained_biases'] is False
    assert profile['learned_parameters']['weights_digest'] is None
    assert profile['status']['generative_ready'] is True


def test_native_model_profile_reports_cloud_unavailable_without_fake_readiness(monkeypatch):
    facts={
        'status':'UNKNOWN',
        'provider':'UNKNOWN',
        'selected_model':'UNKNOWN',
        'default_model':'UNKNOWN',
        'available_models':[],
        'registry_owner':'niblit-cloud-server ModelManager',
        'issue':'RuntimeError',
    }
    monkeypatch.setattr('modules.cognitive_chat.inference_snapshot',lambda:facts)
    profile=native_model_profile()
    assert profile['selectable'] is True
    assert profile['status']['generative_ready'] is False
    assert profile['status']['base_model_registered'] is False
    assert profile['status']['reason']=='RuntimeError'


def test_native_model_profile_api_exposes_composite_identity(monkeypatch):
    import server
    from fastapi.testclient import TestClient
    facts={
        'status':'observed',
        'provider':'niblit-cloud-managed-gguf',
        'selected_model':'qwen2.5-coder-3b',
        'default_model':'qwen2.5-coder-3b',
        'available_models':['qwen2.5-coder-3b'],
        'registry_owner':'niblit-cloud-server ModelManager',
    }
    brain=SimpleNamespace(model_identity_sync=Mock(return_value={
        'registered':True,
        'context_limit':8192,
        'runtime_options':{'n_threads':4},
        'artifact':{'file_name':'qwen2.5-coder-3b.gguf','file_size_bytes':123456,
                    'sha256':None,'digest_status':'not_requested'},
        'runtime_descriptor':{'loaded':False,'context_limit':8192,'engine':None},
    }))
    monkeypatch.setattr('modules.cognitive_chat.inference_snapshot',lambda:facts)
    monkeypatch.setitem(sys.modules,'niblit_brain',
                        SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    with TestClient(server.app) as api:
        response=api.get('/api/models/native')
    assert response.status_code==200
    assert response.json()['id']=='niblit'
    assert response.json()['base_model']['id']=='qwen2.5-coder-3b'


def test_native_model_profile_can_explicitly_verify_base_checkpoint_digest(monkeypatch):
    facts={
        'status':'observed',
        'provider':'niblit-cloud-managed-gguf',
        'selected_model':'qwen2.5-coder-3b',
        'default_model':'qwen2.5-coder-3b',
        'available_models':['qwen2.5-coder-3b'],
        'registry_owner':'niblit-cloud-server ModelManager',
    }
    identity={
        'registered':True,
        'artifact':{
            'file_name':'qwen2.5-coder-3b.gguf',
            'file_size_bytes':123456,
            'sha256':'a'*64,
            'digest_status':'verified',
        },
        'runtime_weights_match':True,
    }
    brain=SimpleNamespace(model_identity_sync=Mock(return_value=identity))
    monkeypatch.setattr('modules.cognitive_chat.inference_snapshot',lambda:facts)
    monkeypatch.setitem(sys.modules,'niblit_brain',
                        SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    profile=native_model_profile(include_weights_digest=True)
    brain.model_identity_sync.assert_called_once_with(
        'qwen2.5-coder-3b',include_weights_digest=True)
    assert profile['learned_parameters']['weights_digest']=='a'*64
    assert profile['learned_parameters']['weights_digest_status']=='verified'
    assert profile['learned_parameters']['runtime_weights_match'] is True
    assert profile['status']['weights_digest_verified'] is True
    assert profile['base_model']['artifact']['file_name']=='qwen2.5-coder-3b.gguf'


def test_native_model_profile_api_supports_explicit_weights_verification(monkeypatch):
    import server
    from fastapi.testclient import TestClient
    facts={
        'status':'observed',
        'provider':'niblit-cloud-managed-gguf',
        'selected_model':'qwen2.5-coder-3b',
        'default_model':'qwen2.5-coder-3b',
        'available_models':['qwen2.5-coder-3b'],
        'registry_owner':'niblit-cloud-server ModelManager',
    }
    identity={'registered':True,
              'artifact':{'sha256':'b'*64,'digest_status':'verified'},
              'runtime_weights_match':True}
    brain=SimpleNamespace(model_identity_sync=Mock(return_value=identity))
    monkeypatch.setattr('modules.cognitive_chat.inference_snapshot',lambda:facts)
    monkeypatch.setitem(sys.modules,'niblit_brain',
                        SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    with TestClient(server.app) as api:
        response=api.get('/api/models/native?include_weights_digest=true')
    assert response.status_code==200
    assert response.json()['learned_parameters']['weights_digest']=='b'*64


def test_safe_model_execution_provenance_preserves_facts_and_strips_paths_and_secrets():
    from modules.cognitive_chat import safe_model_execution_provenance

    value={
        'request_id':'req-123',
        'executed_model':'qwen2.5-coder-3b',
        'fallback':False,
        'provenance_status':'observed',
        'runtime_descriptor':{
            'registered':True,'loaded':True,'context_limit':8192,
            'configured_threads':6,
            'configured_options':{
                'gpu_backend':'vulkan','n_gpu_layers':-1,'api_key':'do-not-forward',
            },
            'engine':{
                'backend':'llama.cpp/llama-server','runtime_version':'b5000',
                'running':True,'context_size':8192,'threads':6,
                'requested_gpu_layers':-1,'model_file':'model.gguf',
                'binary_file':'llama-server.exe',
                'model_path':'D:/private/model.gguf','pid':1234,
            },
        },
        'artifact':{
            'file_name':'model.gguf','file_size_bytes':1000,'file_mtime_ns':99,
            'sha256':'a'*64,'digest_status':'not_requested',
            'absolute_path':'D:/private/model.gguf',
        },
        'generation':{
            'temperature':0.2,'requested_max_tokens':128,
            'effective_max_tokens':96,'prompt_tokens_estimate':100,
            'context_window_tokens':8192,
        },
    }
    result=safe_model_execution_provenance(value)
    assert result['executed_model']=='qwen2.5-coder-3b'
    assert result['runtime_descriptor']['engine']['runtime_version']=='b5000'
    assert result['runtime_descriptor']['configured_options']=={
        'gpu_backend':'vulkan','n_gpu_layers':-1,
    }
    assert result['artifact']['sha256']=='a'*64
    assert result['generation']['effective_max_tokens']==96
    serialized=str(result)
    assert 'D:/private' not in serialized
    assert 'api_key' not in serialized
    assert 'do-not-forward' not in serialized
    assert '1234' not in serialized


def test_search_chat_model_writes_answer_from_hits_and_keeps_source_links(monkeypatch):
    import json
    import server
    from modules import cognitive_chat
    facts = {'controller': 'Niblit Core', 'available_models': ['qwen2.5-coder-3b'],
             'provider': 'niblit-cloud-managed-gguf', 'endpoint': 'managed_cloud_runtime',
             'default_model': 'qwen2.5-coder-3b', 'selected_model': 'qwen2.5-coder-3b',
             'status': 'observed', 'observed_at': 'now'}
    monkeypatch.setattr(cognitive_chat, 'inference_snapshot', lambda: facts)
    receipt = {'id': 'r1', 'tool': 'web_search', 'status': 'success',
               'result': json.dumps({'query': 'eskom', 'count': 1, 'results': [{
                   'title': 'A', 'url': 'https://news.example/a',
                   'provider': 'tavily', 'snippet': 'recent item'}]})}
    monkeypatch.setattr(cognitive_chat, 'execute_readonly', lambda core, plan: [receipt])
    calls = {}

    def fake_model(text, model, attachment_ids=None, cognitive_context=None,
                   principal_context=None, request_id=None):
        calls['context'] = cognitive_context
        calls['model'] = model
        return {'reply': 'Eskom news: recent item.', 'model': 'qwen2.5-coder-3b',
                'source': 'cloud_managed_gguf'}

    monkeypatch.setattr(server, '_model_backed_chat', fake_model)
    core = SimpleNamespace(command_registry=None)
    out = server._niblit_assistant_chat(core, 'Search the web for recent Eskom news')
    assert calls['context']['admission'] == 'research'
    assert calls['context']['web_search']['sources'][0]['url'] == 'https://news.example/a'
    assert 'https://news.example/a' in out['reply']
    assert out['model'] == 'qwen2.5-coder-3b'
    assert 'Web search results (not independently verified)' not in out['reply']


def test_search_chat_says_model_unreachable_and_keeps_hits(monkeypatch):
    import json
    import server
    from modules import cognitive_chat, llm_chat_memory
    from fastapi.responses import JSONResponse
    facts = {'controller': 'Niblit Core', 'available_models': ['qwen2.5-coder-3b'],
             'provider': 'niblit-cloud-managed-gguf', 'endpoint': 'managed_cloud_runtime',
             'default_model': 'qwen2.5-coder-3b', 'selected_model': 'qwen2.5-coder-3b',
             'status': 'observed', 'observed_at': 'now'}
    monkeypatch.setattr(cognitive_chat, 'inference_snapshot', lambda: facts)
    receipt = {'id': 'r1', 'tool': 'web_search', 'status': 'success',
               'result': json.dumps({'query': 'eskom', 'count': 1, 'results': [{
                   'title': 'A', 'url': 'https://news.example/a',
                   'provider': 'tavily', 'snippet': 'recent item'}]})}
    monkeypatch.setattr(cognitive_chat, 'execute_readonly', lambda core, plan: [receipt])
    monkeypatch.setattr(
        server, '_model_backed_chat',
        lambda *args, **kwargs: JSONResponse(
            {'reply': '', 'error': {'code': 'local_inference_unavailable',
                                    'message': 'offline'}}, status_code=502))
    memory = Mock()
    memory.add_exchange.return_value = True
    monkeypatch.setattr(llm_chat_memory, 'get_llm_chat_memory', lambda: memory)
    core = SimpleNamespace(command_registry=None)
    out = server._niblit_assistant_chat(core, 'Search the web for recent Eskom news')
    assert 'could not reach the local model' in out['reply'].lower()
    assert 'https://news.example/a' in out['reply']
    assert out['web_search']['sources'][0]['url'] == 'https://news.example/a'
    assert out['model'] is None


def test_bounded_result_text_never_slices_json_in_half():
    import json
    from modules.cognitive_chat import _bounded_result_text
    big = {'query': 'q', 'results': [{'url': 'u' * 5000} for _ in range(5)]}
    parsed = json.loads(_bounded_result_text(big, 500))
    assert isinstance(parsed, dict)
    assert len(parsed.get('results') or []) <= 5
    assert 'unreadable' not in json.dumps(parsed)
