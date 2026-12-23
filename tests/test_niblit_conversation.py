"""Contract tests isolate the existing API functions without booting a second Core."""
import ast
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest


def functions():
    tree=ast.parse((Path(__file__).parents[1]/'server.py').read_text('utf-8'))
    wanted={'chat','_chat_endpoint','_niblit_assistant_chat','_model_backed_chat','_niblit_local_completion','_niblit_response_validation','_assembled_chat_prompt','_reconcile_tool_reply','_tool_receipt_summary'}
    nodes=[node for node in tree.body if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name in wanted]
    for node in nodes:node.decorator_list=[]
    scope={'ChatBody':object,'_json':json,'os':os,'asyncio':asyncio,'logging':__import__('logging'),'re':__import__('re'),'JSONResponse':__import__('fastapi.responses',fromlist=['JSONResponse']).JSONResponse,'_artifact_owner':lambda req: None,'_artifact_handle':lambda *a, **k: None,'_local_operator_principal_context':lambda req: None,'_trace_chat_response':lambda *a, **k: None,'_record_chat_memory_turn':lambda *a, **k: None}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),'server.py','exec'),scope)
    return scope


def test_chat_endpoint_delegates_niblit_selection_to_core_chat_sync():
    scope=functions();sync=Mock(return_value={'reply':'grounded'})
    scope['_chat_sync']=sync
    body=SimpleNamespace(text='Hello',model='niblit',use_model=True,attachment_ids=[],request_id=None)
    request=SimpleNamespace(headers={},scope={},client=SimpleNamespace(host='127.0.0.1'))
    result=asyncio.run(scope['chat'](body,request))
    assert result['reply']=='grounded'
    sync.assert_called_once_with(body, principal_context=None)


def test_chat_endpoint_preserves_governed_command_routing():
    scope=functions();sync=Mock(return_value={'reply':'governed result'})
    scope['_chat_sync']=sync
    body=SimpleNamespace(text='trade live',model='niblit',use_model=True,attachment_ids=[],request_id=None)
    request=SimpleNamespace(headers={},scope={},client=SimpleNamespace(host='127.0.0.1'))
    result=asyncio.run(scope['chat'](body,request))
    assert result['reply']=='governed result'
    sync.assert_called_once_with(body, principal_context=None)


def test_niblit_uses_cloud_managed_model_and_actual_read_only_context(monkeypatch):
    scope=functions();calls=[]
    facts={'controller':'Niblit Core','provider':'niblit-cloud-managed-gguf',
           'endpoint':'managed_cloud_runtime','status':'observed',
           'available_models':['qwen2.5-coder-3b'],'default_model':'qwen2.5-coder-3b',
           'selected_model':'qwen2.5-coder-3b','registry_owner':'niblit-cloud-server ModelManager',
           'fallback':False,'generation_performed':False}
    from modules import cognitive_chat
    monkeypatch.setattr(cognitive_chat,'inference_snapshot',lambda:facts)
    monkeypatch.setitem(sys.modules,'niblit_router',SimpleNamespace(ChatDetector=SimpleNamespace(classify=lambda t:('general',None))))
    scope['_model_backed_chat']=lambda *a,**k:calls.append((a,k)) or {'reply':'ok'}
    core=SimpleNamespace(cognitive_observation=SimpleNamespace(status=lambda:{'running':True,'execution_authorized':False}))
    scope['_niblit_assistant_chat'](core,'Explain current market health')
    args,kw=calls[0];assert args[1]=='qwen2.5-coder-3b'
    assert kw['cognitive_context']['inference']['registry_owner']=='niblit-cloud-server ModelManager'
    assert kw['cognitive_context']['market_sources']['running']
    assert kw['cognitive_context']['tools_executed']==[]
    assert not kw['cognitive_context']['execution_authorized']


def test_ui_keeps_direct_mode_and_existing_models():
    ui=Path(os.environ.get('NIBLIT_UI_SOURCE',r'D:\NiblitAIOS\repositories\niblit-ui'))/'src/pages/ChatPage.tsx'
    if not ui.is_file():pytest.skip('UI source-of-record is not available in this environment')
    text=ui.read_text('utf-8')
    assert 'Niblit — Unified Cognitive Assistant' in text
    assert "!preferences.defaultModel || preferences.defaultModel === 'niblit'" in text
    assert 'models.map((model)' in text and 'streamInferenceChat(history, selectedModel' in text
    assert "chatMode === 'inference'" in text


def model_scope(monkeypatch,complete):
    scope=functions(); memory=SimpleNamespace(load_messages=lambda **k:[],add_exchange=Mock())
    retrieval=Mock(side_effect=lambda messages,**scope:([],[],{'enabled':True,'citations':[],'issues':[]}))
    monkeypatch.setitem(sys.modules,'niblit_brain',SimpleNamespace(get_niblit_cloud_brain=Mock(side_effect=AssertionError('Cloud fallback forbidden'))))
    monkeypatch.setitem(sys.modules,'modules.llm_chat_memory',SimpleNamespace(get_llm_chat_memory=lambda:memory))
    monkeypatch.setitem(sys.modules,'modules.memory_laboratory.context',SimpleNamespace(augment_messages=retrieval,retrieve_memory=retrieval))
    scope['_niblit_local_completion']=complete
    return scope,memory,retrieval


def test_niblit_busy_reports_admission_without_cloud_fallback(monkeypatch):
    from modules.task_admission import AdmissionBusy
    scope,memory,retrieval=model_scope(monkeypatch,Mock(side_effect=AdmissionBusy('busy')))
    result=scope['_model_backed_chat']('Explain the market','local',cognitive_context={'execution_authorized':False})
    assert result.status_code==503
    assert json.loads(result.body)['error']['code']=='local_inference_busy'
    memory.add_exchange.assert_not_called()


def test_greeting_skips_irrelevant_memory(monkeypatch):
    complete=Mock(return_value={'choices':[{'message':{'content':'Hello!'}}],'model':'qwen2.5-coder-3b'})
    scope,memory,retrieval=model_scope(monkeypatch,complete)
    result=scope['_model_backed_chat']('hi','local',cognitive_context={'execution_authorized':False})
    assert result['reply']=='Hello!' and result['memory_retrieval']['reason']=='not_needed_for_greeting'
    retrieval.assert_not_called();memory.add_exchange.assert_called_once()


def test_unsupported_authorization_is_flagged_and_corrected(monkeypatch):
    complete=Mock(return_value={'choices':[{'message':{'content':'Predictions can authorize trades.'}}]})
    scope,memory,retrieval=model_scope(monkeypatch,complete)
    result=scope['_model_backed_chat']('Explain predictions','qwen2.5-coder-3b',cognitive_context={'execution_authorized':False})
    assert 'unsupported_authorization_wording' in result['validation']['flags']
    assert 'Runtime correction:' in result['reply'] and not result['validation']['action_authority']


def test_native_completion_uses_authenticated_cloud_model_manager(monkeypatch):
    scope=functions()
    response={'choices':[{'message':{'content':'Niblit response'}}],'model':'qwen2.5-coder-3b'}
    brain=SimpleNamespace(chat_completion_sync=Mock(return_value=response))
    monkeypatch.setitem(sys.modules,'niblit_brain',SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    result=scope['_niblit_local_completion'](
        {'model':'local','messages':[
            {'role':'system','content':'You are Niblit.'},
            {'role':'user','content':'Explain the model runtime.'}],
         'temperature':0.15,'stream':False},
        generation_budget=192,model_id='qwen2.5-coder-3b')
    assert result is response
    brain.chat_completion_sync.assert_called_once()
    payload=brain.chat_completion_sync.call_args.args[0]
    assert payload['model']=='qwen2.5-coder-3b'
    assert payload['max_tokens']==192
    assert payload['temperature']==0.15
    assert payload['stream'] is False


def test_native_completion_resolves_cloud_default_without_portal_transport(monkeypatch):
    scope=functions()
    brain=SimpleNamespace(
        model_catalog_sync=Mock(return_value={'default':'qwen2.5-coder-3b'}),
        chat_completion_sync=Mock(return_value={'choices':[{'message':{'content':'ok'}}]}))
    monkeypatch.setitem(sys.modules,'niblit_brain',SimpleNamespace(get_niblit_cloud_brain=lambda:brain))
    result=scope['_niblit_local_completion'](
        {'model':'local','messages':[
            {'role':'system','content':'Niblit.'},
            {'role':'user','content':'hello'}]})
    assert result['choices'][0]['message']['content']=='ok'
    payload=brain.chat_completion_sync.call_args.args[0]
    assert payload['model']=='qwen2.5-coder-3b'


def test_core_chat_preserves_sanitized_cloud_generation_receipt(monkeypatch):
    cloud_receipt={
        'request_id':'cloud-req-1','executed_model':'qwen2.5-coder-3b',
        'fallback':False,'provenance_status':'observed',
        'runtime_descriptor':{
            'registered':True,'loaded':True,'context_limit':8192,
            'engine':{'backend':'llama.cpp/llama-server','runtime_version':'b5000',
                      'running':True,'context_size':8192,'threads':6,
                      'requested_gpu_layers':-1,'model_file':'qwen.gguf',
                      'binary_file':'llama-server.exe','model_path':'D:/private/model.gguf'},
        },
        'artifact':{'file_name':'qwen.gguf','file_size_bytes':1000,
                    'digest_status':'not_requested','absolute_path':'D:/private/model.gguf'},
        'generation':{'temperature':0.2,'requested_max_tokens':256,
                      'effective_max_tokens':192,'prompt_tokens_estimate':200,
                      'context_window_tokens':8192},
    }
    complete=Mock(return_value={
        'choices':[{'message':{'content':'A grounded answer.'}}],
        'model':'qwen2.5-coder-3b','niblit_model':cloud_receipt,
    })
    scope,memory,retrieval=model_scope(monkeypatch,complete)
    result=scope['_model_backed_chat'](
        'Explain this system','local',
        cognitive_context={'execution_authorized':False,'inference':{'provider':'niblit-cloud-managed-gguf'}},
    )
    receipt=result['niblit_model']['generation_receipt']
    assert receipt['executed_model']=='qwen2.5-coder-3b'
    assert receipt['runtime_descriptor']['engine']['runtime_version']=='b5000'
    assert receipt['generation']['effective_max_tokens']==192
    assert 'D:/private' not in str(receipt)
