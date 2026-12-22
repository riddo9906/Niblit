"""Bounded Chat admission adapter over the existing Core tool authority.

This is not an autonomous planner. Explicit objectives map to fixed registered
capabilities; learning writes require their existing operator permission.
Model text and memories never select a tool.
"""
import json
import os
import re
import uuid
from datetime import datetime, timezone


def inference_snapshot():
    """Observe the managed Cloud model registry; never start or load a model."""
    facts = {'controller': 'Niblit Core', 'provider': 'UNKNOWN',
             'available_models': [], 'default_model': 'UNKNOWN',
             'selected_model': 'UNKNOWN', 'endpoint': 'managed_cloud_runtime',
             'registry_owner': 'niblit-cloud-server ModelManager',
             'fallback': False, 'generation_performed': False,
             'observed_at': datetime.now(timezone.utc).isoformat()}
    try:
        from niblit_brain import get_niblit_cloud_brain

        catalog = get_niblit_cloud_brain().model_catalog_sync()
        records = catalog.get('models', []) if isinstance(catalog, dict) else []
        available = [str(item['id'])[:160] for item in records
                     if isinstance(item, dict) and isinstance(item.get('id'), str)]
        default_model = str(catalog.get('default') or '').strip()
        configured_model = os.environ.get('NIBLIT_NATIVE_MODEL_ID', '').strip()
        selected_model = configured_model or default_model
        aliases = catalog.get('aliases', {}) if isinstance(catalog, dict) else {}
        if selected_model in aliases:
            selected_model = str(aliases[selected_model] or '').strip()
        facts.update(provider='niblit-cloud-managed-gguf',
                     available_models=available[:64],
                     default_model=default_model or 'UNKNOWN',
                     selected_model=selected_model or 'UNKNOWN')
        if not selected_model:
            facts.update(status='misconfigured', issue='cloud_default_model_missing')
        elif selected_model not in available:
            facts.update(status='misconfigured', issue='selected_model_not_registered')
        else:
            facts.update(status='observed', issue=None)
    except Exception as exc:
        facts.update(status='UNKNOWN', issue=type(exc).__name__)
    return facts


def admission(text):
    """Conservative interpretation; ambiguous actions do not execute."""
    lower = text.casefold().strip()
    if lower in {'review demo execution preparation','review demo execution preparation.'}:
        return 'execution_rehearsal',[('recall_environment_preparation',{})]

    if lower.rstrip('.!') in ('run the governed execution rehearsal','run an intercepted execution rehearsal for mt5 and freqtrade'):
        return 'execution_rehearsal',[('run_execution_rehearsal',{})]
    if lower.rstrip('.!')=='explain the latest execution rehearsal':
        return 'execution_rehearsal',[('recall_execution_rehearsal',{})]
    condition_review=re.fullmatch(r'review (mt5|freqtrade) execution conditions[.!]?',lower)
    if condition_review:
        return 'trading_readiness',[('observe_trading',{'review':True,'platform':condition_review.group(1)})]
    if lower.rstrip('.!')=='compare current trading risk and costs':
        return 'trading_readiness',[('observe_trading',{'review':True,'platform':'all'})]
    if lower.rstrip('.!')=='explain why execution remains denied':
        return 'trading_readiness',[('recall_trading_observations',{'review':True})]
    if lower.rstrip('.!') in ('observe trading now','compare trading observations','recall trading observations'):
        return 'trading_readiness', [('observe_trading' if lower.startswith('observe ') else 'recall_trading_observations',{})]
    readiness=re.fullmatch(r'(?:explain|recall) reconciled (?:(mt5|freqtrade) )?trading (?:readiness|history)[.!]?',lower)
    if readiness:
        return 'trading_readiness',[('read_trading_readiness',{'platform':readiness.group(1) or 'all'})]
    paper = re.fullmatch(r'(?:please )?run a governed paper trading evaluation using the approved replay dataset(?: as (paper-[a-z0-9-]{8,48}))?(?:, evaluate strategy agreement, execute only eligible simulated trades, monitor positions, and report the outcome)?[.!]?',lower)
    if paper:
        return 'paper_replay',[('run_paper_replay',{'run_id':paper.group(1) or 'paper-'+uuid.uuid4().hex,
            'dataset':'governed_paper_v1'})]
    paper_read = re.fullmatch(r'(?:explain|recall|read) paper (?:episode|evaluation) (paper-[a-z0-9-]{8,48})[.!]?',lower)
    if paper_read:
        return 'paper_replay',[('read_paper_episode',{'run_id':paper_read.group(1)})]
    paper_cancel = re.fullmatch(r'cancel paper (?:episode|evaluation) (paper-[a-z0-9-]{8,48})[.!]?',lower)
    if paper_cancel:
        return 'paper_replay',[('cancel_paper_replay',{'run_id':paper_cancel.group(1)})]
    natural_research = re.fullmatch(r'(?:please )?research (.{3,500}?),? and learn (?:the )?(?:useful )?findings[.!]?',text.strip(),re.I)
    if natural_research:
        import hashlib
        objective=natural_research.group(1).rstrip(',')
        subject='research.'+hashlib.sha256(objective.casefold().encode()).hexdigest()[:16]
        return 'learning', [('run_learning', {
            'profile':'public_sources','objective':objective,'subject':subject,
            'permitted_actions':['recall','fetch_public','store_observations'],
            'sources':[{'kind':'public_search'}],
            'max_seconds':30,'max_research_calls':4,'max_accepted_records':4})]
    discovery = re.fullmatch(r'(?:please )?research (.{3,500}?) and learn (?:for|as) (?:subject )?([A-Za-z0-9_.-]{3,120})[.!]?',text.strip(),re.I)
    if discovery and ' using https://' not in text.lower():
        return 'learning', [('run_learning', {
            'profile':'public_sources','objective':discovery.group(1),
            'subject':discovery.group(2).rstrip('.'),
            'permitted_actions':['recall','fetch_public','store_observations'],
            'sources':[{'kind':'public_search'}],
            'max_seconds':30,'max_research_calls':4,'max_accepted_records':4})]
    research = re.fullmatch(r'(?:please )?research (.{3,500}?) using (https://\S+(?:\s*,\s*https://\S+)*) (?:and )?learn (?:for|as) (?:subject )?([A-Za-z0-9_.-]{3,120})[.!]?',text.strip(),re.I)
    if research:
        urls = [u.strip() for u in research.group(2).split(',')]
        return 'learning', [('run_learning', {
            'profile':'public_sources','objective':research.group(1),
            'subject':research.group(3).rstrip('.'),
            'permitted_actions':['recall','fetch_public','store_observations'],
            'sources':[{'kind':'public_web','url':u} for u in urls],
            'max_seconds':30,'max_research_calls':min(len(urls),4),'max_accepted_records':min(2*len(urls),8)})]
    learning = re.fullmatch(r'(?:please )?learn (?:fields? )?([A-Za-z_][A-Za-z0-9_, ]*) from (?:file |document )?[`\"]?([^`\"\s]+\.json)[`\"]? (?:for|as) (?:subject )?([A-Za-z0-9_.-]{3,120})(?: and explain what you discovered)?[.!]?', text.strip(), re.I)
    if learning:
        fields = [field.strip() for field in learning.group(1).split(',')]
        return 'learning', [('run_learning', {
            'objective':f"Learn {', '.join(fields)} declarations from {learning.group(2)}",
            'subject':learning.group(3).rstrip('.'),
            'permitted_actions':['recall','read_workspace','store_observations'],
            'sources':[{'kind':'workspace_json','path':learning.group(2),'fields':fields}],
            'max_seconds':30,'max_research_calls':1,'max_accepted_records':min(len(fields),8)})]
    if re.match(r'^(?:please )?learn\b', lower):
        return 'learning_clarification', []
    application = re.fullmatch(r'apply learned facts for ([A-Za-z0-9_.-]{3,120})\s*:\s*(.{3,2000})',text.strip(),re.I)
    if application:
        return 'learned_application', [('recall_learning', {'subject':application.group(1)})]
    recall = re.match(r'^(?:what did you learn about|recall learned facts for|use learned facts for)\s+([A-Za-z0-9_.-]{3,120})', text.strip(), re.I)
    if recall:
        return 'learned_recall', [('recall_learning', {'subject':recall.group(1).rstrip('.')})]
    if lower.rstrip('?.!') in {'who are you', 'what are you', 'identify yourself'}:
        return 'identity', []
    # Questions/discussion about doing something are not execution requests.
    if re.match(r'^(explain (?!file\b)|what (?:is|are|does)|how (?:does|would)|could .* explain)', lower):
        return 'retrieval', []
    if re.search(r'(which|what|no local|so not|are you|is this).{0,65}(model|qwen|niblit responding|backend)|is this niblit responding', lower):
        return 'identity', []
    if re.search(r'you (?:are not|aren.t|are\s+not really).{0,35}(say|claim|niblit|real)', lower):
        return 'identity_challenge', []
    if re.search(r'\b(?:perform|run|do|conduct)\b.{0,45}\bself[- ]assessment\b', lower):
        return 'diagnostic', [('runtime_status', {}), ('knowledge_stats', {})]
    if re.match(r'^(?:(?:please|can you|could you) )?(?:inspect|check|investigate) (?:the |your )?(?:runtime|service health|capabilities)', lower):
        return 'diagnostic', [('runtime_status', {}), ('knowledge_stats', {})]
    match = re.match(r'^(?:please )?(?:read|inspect|explain|understand) (?:the )?file\s+[`\"]?([^`\"\n]+?)[`\"]?\s*$', text, re.I)
    if match:
        return 'file', [('workspace_read', {'path': match.group(1).strip(), 'max_chars': 4000})]
    if re.match(r'^(?:please )?(?:research|search (?:the )?web (?:for|about))\s+', lower):
        query = re.sub(r'^(?:please )?(?:research|search (?:the )?web (?:for|about))\s+', '', text, flags=re.I)
        objective = (f"Answer the user's request about {query[:240]}. Rank official, "
                     f"primary and recent sources first; exclude unrelated pages; "
                     f"pull the specific facts, dates and figures needed.")[:500]
        return 'research', [('web_search', {'query': query[:500], 'objective': objective})]
    if re.match(r'^(?:please )?(?:execute|run|delete|write|edit|install|restart|activate|place|buy|sell|close|modify)\b', lower):
        return 'authorization_required', []
    return 'conversation', []


def web_search_payload(receipts):
    """Return the first successful web_search receipt as a dict, or None.

    A malformed or truncated receipt is reported as an empty result with an
    ``error`` key instead of raising. Callers must never invent hits.
    """
    for receipt in receipts or []:
        if not isinstance(receipt, dict):
            continue
        if receipt.get('tool') != 'web_search' or receipt.get('status') != 'success':
            continue
        raw = receipt.get('result')
        if isinstance(raw, dict):
            return raw
        if not isinstance(raw, str) or not raw.strip():
            return {'results': [], 'error': 'unreadable search receipt'}
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            return {'results': [], 'error': 'unreadable search receipt'}
        if not isinstance(value, dict):
            return {'results': [], 'error': 'unreadable search receipt'}
        return value
    return None


def _bounded_result_text(result, limit):
    """Serialize a tool result without ever cutting JSON in half."""
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    if isinstance(result, dict):
        trimmed = dict(result)
        for key in ('results', 'items', 'records', 'findings', 'facts', 'reports'):
            rows = trimmed.get(key)
            if isinstance(rows, list):
                trimmed[key] = rows[:5]
        for key, value in list(trimmed.items()):
            if isinstance(value, str) and len(value) > 2000:
                trimmed[key] = value[:2000]
            elif isinstance(value, list) and len(value) > 5:
                trimmed[key] = value[:5]
        text = json.dumps(trimmed, ensure_ascii=False, default=str)
        if len(text) <= limit:
            return text
    return json.dumps({'truncated': True, 'error': 'tool result too large to include'},
                      ensure_ascii=False)


def execute_readonly(core, plan):
    from modules.core_tool_runtime import get_governed_tool_loop
    try:
        loop = get_governed_tool_loop(lambda: core)
    except Exception:
        loop = None
    allowed = {'runtime_status', 'knowledge_stats', 'workspace_read', 'web_search', 'run_learning', 'recall_learning',
               'run_paper_replay','read_paper_episode','cancel_paper_replay','read_trading_readiness','observe_trading','recall_trading_observations','run_execution_rehearsal','recall_execution_rehearsal','recall_environment_preparation'}
    receipts = []
    for name, arguments in plan[:2]:
        receipt = {'id': str(uuid.uuid4()), 'tool': name,
                   'observed_at': datetime.now(timezone.utc).isoformat()}
        if loop is None:
            outcome = {'status': 'error', 'error': 'tool_runtime_unavailable'}
        elif name not in allowed:
            outcome = {'status': 'rejected', 'error': 'outside_readonly_chat_scope'}
        else:
            try:
                outcome = loop.invoke(name, arguments)
            except Exception:
                outcome = {'status': 'error', 'error': 'tool_invocation_failed'}
        # Existing capabilities can return an error inside a successful dispatch.
        dispatch_status = outcome.get('status', 'error')
        result = outcome.get('result')
        plain_error = None
        if outcome.get('status') == 'success' and isinstance(result, dict) and result.get('error'):
            plain_error = str(result.get('error'))[:500]
            outcome = {**outcome, 'status': 'error', 'error': plain_error}
        if isinstance(result, dict) and str(result.get('status', '')).startswith(
                ('[niblit_exec error:', '[router_exec error:', '[niblit_exec: core not available')):
            outcome = {**outcome, 'status': 'error', 'error': 'core_status_unavailable'}
        receipt.update(status=outcome.get('status', 'error'), duration_ms=outcome.get('duration_ms', 0))
        receipt['arguments'] = arguments
        receipt['permission_decision'] = ('passed_or_not_required' if dispatch_status == 'success' else
                                          'denied' if dispatch_status == 'authorization_required' else 'not_established')
        # Do not emit exceptions/credentials or unlimited data in Chat receipts.
        # Bound the data by trimming fields, never by slicing serialized JSON
        # (a mid-string cut makes the receipt unparseable).
        receipt['result'] = (_bounded_result_text(result, 64000 if name in {'run_learning','recall_learning','run_paper_replay','read_paper_episode','cancel_paper_replay','read_trading_readiness','observe_trading','recall_trading_observations','run_execution_rehearsal','recall_execution_rehearsal','recall_environment_preparation','web_search'} else 5000)
                             if result is not None and receipt['status'] == 'success' else None)
        receipt['error'] = (plain_error if plain_error else 'canonical_memory_unavailable' if isinstance(result,dict) and
                            str(result.get('error','')).startswith('canonical_memory_unavailable') else
                            'permission_denied' if dispatch_status=='authorization_required' else
                            'tool_unavailable_or_denied' if outcome.get('error') else None)
        receipts.append(receipt)
    return receipts


def evidence_reply(intent, facts, receipts):
    """Runtime claims come from observations, never probabilistic self-report."""
    if intent=='execution_rehearsal':
        if not receipts or receipts[0]['status']!='success':return 'Execution rehearsal unavailable or denied. No external order execution was authorized.'
        value=json.loads(receipts[0]['result'])
        lines=[value.get('summary','Execution rehearsal UNKNOWN.'),'Status: '+value['status']+'. All external delivery remains DENIED. '+('Preparation includes timestamped read-only observations and explicitly intercepted tests.' if value.get('record_type')=='environment_preparation' else 'Acknowledgements and outcomes below are simulated.')]
        for case in value.get('cases',[]):
            lines.append(f"{case['platform'].upper()} {case['case']}: passed={case['passed']}; intercepted calls={case['intercepted_calls']}; signal={case['signal']}; eligible rules={case.get('eligible_strategies')}; simulated net={case.get('net')}; limitation/error={case.get('error')}.")
            if case.get('net') is not None:
                lines.append('Intercepted entry: '+json.dumps(case.get('entry_order'))+'; exit: '+json.dumps(case.get('exit_order'))+
                    '; exit reason: '+str(case.get('exit_reason'))+'; simulated cost/risk: '+json.dumps(case.get('modeled_cost_risk')))
        lines.extend(value.get('limitations',[]))
        lines.append('External native send count: '+str(value.get('external_native_send_count','UNKNOWN'))+'; evidence '+value.get('evidence','UNKNOWN'))
        return '\n\n'.join(lines)
    if intent=='trading_readiness':
        if not receipts or receipts[0]['status']!='success':return 'UNKNOWN — authorized trading evidence unavailable. External execution remains DENIED.'
        value=json.loads(receipts[0]['result']);lines=['Recorded trading reconciliation. All new external execution remains DENIED.']
        for report in value.get('reports',[]):
            observation=report['observation']
            lines.append(report['platform'].upper()+' — '+observation['summary'])
            lines.extend(observation.get('findings',[]))
            lines.append('Observed at '+observation['observed_at']+'; evidence '+report['citation'])
        lines.append(value['limitation'])
        return '\n\n'.join(lines)
    if intent == 'paper_replay':
        if not receipts or receipts[0]['status'] != 'success':
            return 'Paper evaluation unavailable or permission denied. No paper execution is established by this response.'
        result=json.loads(receipts[0]['result'])
        lines=[f"Paper replay {result.get('run_id')}: {result.get('status')}."]
        if result.get('error'):lines.append(result['error'])
        if result.get('reason'):lines.append(result['reason'])
        for episode in result.get('scenarios',[]):
            lines.append(f"{episode['name']}: {episode['status']}; {episode['observations']} observations; "
                f"realized net {episode['realized_net']:.6f} USDT; fees {episode['fees']:.6f}; "
                f"open positions {episode['open_positions']}.")
            lines.append('Rules: '+', '.join(s['strategy']+'='+s['side'] for s in episode['signals']))
            for decision in episode['decisions']:
                lines.append(f"{decision['action']} ({decision['strategy']}): {decision['status']} "
                    f"[{decision['decision_id']}]"+(f" — {decision['error']}" if decision.get('error') else ''))
            for reason in episode['exit_reasons']:lines.append('Exit: '+reason)
            for actual in episode['actuals']:
                lines.append(f"Fill actuals: {actual['side']} {actual['quantity']:.6f} units; "
                    f"{actual['entry']} → {actual['exit']}; gross {actual['gross']:.6f} "
                    f"− fees {actual['fees']:.6f} = net {actual['net']:.6f} USDT.")
        if result.get('replayed_existing'):lines.append('Existing receipt retrieved. No new execution.')
        if result.get('cancellation_acknowledged_at'):
            lines.append('Worker cancellation acknowledged at '+datetime.fromtimestamp(
                result['cancellation_acknowledged_at'],timezone.utc).isoformat()+
                '. Existing simulated positions remain recorded; cancellation does not force an exit.')
        if result.get('evidence'):lines.append('Persistent evidence: '+result['evidence'])
        lines.extend(result.get('limitations',[]))
        if result.get('limitation'):lines.append(result['limitation'])
        lines.append('Simulated execution only. No broker orders. These results do not establish profitability or calibrated predictions.')
        return '\n\n'.join(lines)
    if intent == 'learned_application':
        if not receipts or receipts[0]['status']!='success':
            return 'UNKNOWN — canonical learning retrieval failed; no evidence-backed application was performed.'
        try:
            if not json.loads(receipts[0]['result']).get('facts'):
                return 'UNKNOWN — no authorized stored learning evidence was found for this subject.'
        except (ValueError,TypeError):
            return 'UNKNOWN — unreadable learning evidence.'
        return None
    if intent == 'learning_clarification':
        return ('For structured learning, provide a JSON workspace filename, scalar field names and a subject. '
                'For example: Learn name, version from file sample.json for subject my.project. '
                'For approved public research: Research inventory count adjustment and learn for subject retail.inventory. '
                'No learning tool was executed.')
    if intent in {'learning','learned_recall'}:
        if not receipts or receipts[0]['status'] != 'success':
            return 'Learning request not completed: ' + (receipts[0]['status']+' — '+str(receipts[0].get('error') or 'UNKNOWN')+' ['+receipts[0]['id']+'].' if receipts else 'tool unavailable.')
        try:
            result = json.loads(receipts[0]['result'])
        except (ValueError,TypeError):
            return 'UNKNOWN — the learning tool did not return a readable receipt.'
        if intent == 'learning':
            lines = [f"Learning investigation: {result.get('status','UNKNOWN')}. "
                     f"New records: {result.get('new_records',0)}; repeated observations: {result.get('repeated_observations',0)}."]
            lines.append('Subject: '+str(result.get('subject','UNKNOWN')))
            for item in result.get('accepted',[]):
                lines.append(f"{item.get('field')}: {json.dumps(item.get('value'),ensure_ascii=False)} — {item['status']}; evidence {item['id']}; {item['citation']}")
            if result.get('rejected'):lines.append('Rejected: '+json.dumps(result['rejected'],ensure_ascii=False))
            if result.get('unresolved'):lines.append('Unresolved/held for review: '+json.dumps(result['unresolved'],ensure_ascii=False))
            lines.append('Learning receipt: '+str(result.get('event_id','UNKNOWN'))+'. These are source declarations, not independently verified world facts.')
            if result.get('profile')=='public_sources':
                lines.append('Research scope: approved public-source excerpts; not general autonomous research. Publication dates and hardware-retail applicability remain UNKNOWN unless documented.')
                lines.append('Limitations: '+'; '.join(result.get('limitations',[])))
            return '\n'.join(lines)
        values = result.get('facts',[])
        if not values:return 'UNKNOWN — no authorized stored learning evidence was found for this subject.'
        lines = [f"Stored source observations for {result['subject']}:"]
        for item in values:
            lines.append(f"{item['field']}: {json.dumps(item['value'],ensure_ascii=False)} [evidence {item['id']}; {item['citation']}]")
        mapping = {item['field']:item['value'] for item in values}
        if 'name' in mapping and 'version' in mapping:
            lines.append(f"Application — name@version label: {mapping['name']}@{mapping['version']}")
        return '\n'.join(lines)
    if intent == 'authorization_required':
        return ('This action is outside automatic read-only Chat execution. Use the existing '
                'governed command controls and their required authorization. No action was executed.')
    if intent in {'file', 'research'} and any(r['status'] != 'success' for r in receipts):
        return 'The read-only request did not complete:\n' + '\n'.join(
            f"{r['tool']}: {r['status']} [{r['id']}]. {r['error'] or 'UNKNOWN'}" for r in receipts)
    if intent == 'research' and receipts:
        receipt = receipts[0]
        if receipt.get('tool') == 'web_search' and receipt.get('status') == 'success':
            value = web_search_payload([receipt]) or {'results': [], 'error': 'unreadable search receipt'}
            if value.get('error') == 'unreadable search receipt':
                return 'Web search returned an unreadable result; no results are reported.'
            hits = value.get('results') or []
            lines = []
            for warning in value.get('warnings') or []:
                lines.append('Note: ' + str(warning))
            if not hits:
                lines.append('Web search returned no results. ' + str(value.get('error') or ''))
                return '\n'.join(lines).strip()
            lines.append('Web search results (not independently verified):')
            for hit in hits[:5]:
                snippet = ' '.join(str(hit.get('snippet') or '').split())[:300]
                line = f"- {hit.get('title') or '(no title)'} — {hit.get('url')} (provider: {hit.get('provider') or 'unknown'})"
                if snippet:
                    line += ' — ' + snippet
                lines.append(line)
            return '\n'.join(lines)
        if receipt.get('tool') == 'web_search':
            return 'Web search failed: ' + str(receipt.get('error') or 'UNKNOWN')
        return None
    if intent in {'identity', 'identity_challenge'}:
        models = ', '.join(facts['available_models']) or 'UNKNOWN'
        prefix = ('You are right to question unsupported claims. ' if intent == 'identity_challenge' else '')
        selected = facts.get('selected_model', 'UNKNOWN')
        default = facts.get('default_model', 'UNKNOWN')
        return (prefix + 'Niblit Core is the cognitive controller. The managed Cloud ModelManager reports '
                f"provider {facts['provider']}, selected base model {selected}, default model {default}, "
                f"available models {models}, endpoint {facts['endpoint']}. "
                'This response was assembled from runtime evidence; no generative model produced its text '
                'and no fallback was used. This identifies the configured model, not a verified weights digest '
                'or the model that generated an earlier reply. '
                f"Evidence: inference observation at {facts['observed_at']}.")
    if intent == 'diagnostic':
        lines = ['Completed the bounded read-only assessment:']
        for receipt in receipts:
            lines.append(f"- {receipt['tool']}: {receipt['status']} [{receipt['id']}]. "
                         + (receipt['result'] or receipt['error'] or 'UNKNOWN'))
        lines.append('Not tested: broker execution, full learning cycle, privileged operations or all registered capabilities. '
                     'Tool dispatch success alone does not verify every subsystem mentioned in its output.')
        return '\n'.join(lines)
    return None


def native_model_profile(*, include_weights_digest: bool = False):
    """Describe Niblit's composite Core profile; digesting is explicitly opt-in."""
    inference = inference_snapshot()
    selected = inference.get('selected_model', 'UNKNOWN')
    available = set(inference.get('available_models') or [])
    registered = bool(selected and selected != 'UNKNOWN' and selected in available)
    ready = inference.get('status') == 'observed' and registered
    profile = {
        'schema': 'niblit.native-model/1',
        'id': 'niblit',
        'object': 'model',
        'display_name': 'Niblit — Unified Cognitive Assistant',
        'kind': 'composite_cognitive_runtime',
        'owner': 'niblit-core',
        'selectable': True,
        'execution': {
            'route': '/chat',
            'selection_id': 'niblit',
            'controller': 'Niblit Core cognitive chat',
            'inference_owner': 'niblit-cloud-server ModelManager',
        },
        'base_model': {
            'id': selected,
            'default_id': inference.get('default_model', 'UNKNOWN'),
            'available_ids': sorted(available),
            'registry_owner': inference.get('registry_owner'),
            'artifact': None,
            'context_limit_tokens': None,
            'runtime_options': None,
        },
        'learned_parameters': {
            'owner': 'base_model_checkpoint',
            'niblit_specific_checkpoint_registered': False,
            'niblit_specific_trained_weights': False,
            'niblit_specific_trained_biases': False,
            'weights_digest': None,
            'weights_digest_status': 'not_requested',
            'runtime_weights_match': None,
        },
        'generation_policy': {
            'scope': 'per_request',
            'temperature': 'caller_supplied_or_Core_policy',
            'max_tokens': 'bounded_by_Cloud_context_admission',
            'effective_values': 'recorded_per_generation_not_inferred_from_model_profile',
        },
        'runtime_descriptor': None,
        'artifact_identity_status': 'not_requested',
        'components': {
            'cognition': 'Core admission, intent classification and response validation',
            'memory': 'Core persistent chat memory and existing memory retrieval',
            'tools': 'Core governed tool runtime; action authority remains separate',
            'inference': 'Cloud-managed GGUF ModelManager',
        },
        'status': {
            'registry_status': inference.get('status', 'UNKNOWN'),
            'base_model_registered': registered,
            'generative_ready': ready,
            'weights_digest_verified': False,
            'reason': inference.get('issue'),
        },
    }
    if not registered:
        if include_weights_digest:
            profile['learned_parameters']['weights_digest_status'] = 'base_model_not_registered'
        profile['artifact_identity_status'] = 'base_model_not_registered'
        return profile
    try:
        from niblit_brain import get_niblit_cloud_brain

        identity = get_niblit_cloud_brain().model_identity_sync(
            selected, include_weights_digest=include_weights_digest)
        if not isinstance(identity, dict) or identity.get('registered') is not True:
            raise RuntimeError('cloud_model_identity_contract_invalid')
        artifact = identity.get('artifact')
        if isinstance(artifact, dict):
            profile['base_model']['artifact'] = artifact
        profile['base_model']['context_limit_tokens'] = identity.get('context_limit')
        profile['base_model']['runtime_options'] = identity.get('runtime_options')
        profile['base_model']['gguf_metadata'] = identity.get('gguf_metadata')
        profile['base_model']['gguf_metadata_status'] = identity.get('gguf_metadata_status')
        profile['runtime_descriptor'] = identity.get('runtime_descriptor')
        profile['artifact_identity_status'] = 'observed'
        if include_weights_digest:
            if isinstance(artifact, dict):
                profile['learned_parameters']['weights_digest'] = artifact.get('sha256')
                profile['learned_parameters']['weights_digest_status'] = artifact.get('digest_status', 'unknown')
                profile['learned_parameters']['runtime_weights_match'] = identity.get('runtime_weights_match')
                profile['status']['weights_digest_verified'] = bool(artifact.get('sha256'))
            else:
                profile['learned_parameters']['weights_digest_status'] = 'verification_unavailable'
    except Exception as exc:
        profile['artifact_identity_status'] = 'unavailable'
        if include_weights_digest:
            profile['learned_parameters']['weights_digest_status'] = 'verification_unavailable'
            profile['learned_parameters']['weights_digest_issue'] = type(exc).__name__
    return profile


def safe_model_execution_provenance(value):
    """Allowlist Cloud execution facts for Core Chat responses; never forward paths or secrets."""
    import re

    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("request_id", "requested_model", "resolved_model", "executed_model"):
        item = value.get(key)
        if isinstance(item, str) and 0 < len(item) <= 160:
            result[key] = item
    if isinstance(value.get("fallback"), bool):
        result["fallback"] = value["fallback"]
    if value.get("provenance_status") in {"observed", "partial"}:
        result["provenance_status"] = value["provenance_status"]

    descriptor = value.get("runtime_descriptor")
    if isinstance(descriptor, dict):
        safe_descriptor = {}
        for key in ("registered", "loaded"):
            if isinstance(descriptor.get(key), bool):
                safe_descriptor[key] = descriptor[key]
        for key in ("context_limit", "configured_threads"):
            item = descriptor.get(key)
            if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
                safe_descriptor[key] = item
        options = descriptor.get("configured_options")
        if isinstance(options, dict):
            safe_options = {}
            allowed = {
                "gpu_backend", "n_gpu_layers", "n_threads", "n_batch",
                "n_ubatch", "use_mmap", "rope_freq_base", "rope_freq_scale",
            }
            for key in allowed:
                item = options.get(key)
                if isinstance(item, (str, int, float, bool)) and not isinstance(item, str) or (
                    isinstance(item, str) and len(item) <= 40
                ):
                    if key in options:
                        safe_options[key] = item
            safe_descriptor["configured_options"] = safe_options
        engine = descriptor.get("engine")
        if isinstance(engine, dict):
            safe_engine = {}
            for key in ("backend", "runtime_version", "model_file", "binary_file"):
                item = engine.get(key)
                if isinstance(item, str) and 0 < len(item) <= 128 and "/" not in item and "\\" not in item:
                    safe_engine[key] = item
            for key in ("running",):
                if isinstance(engine.get(key), bool):
                    safe_engine[key] = engine[key]
            for key in ("context_size", "threads", "requested_gpu_layers"):
                item = engine.get(key)
                if isinstance(item, int) and not isinstance(item, bool):
                    safe_engine[key] = item
            safe_descriptor["engine"] = safe_engine
        result["runtime_descriptor"] = safe_descriptor

    artifact = value.get("artifact")
    if isinstance(artifact, dict):
        safe_artifact = {}
        file_name = artifact.get("file_name")
        if isinstance(file_name, str) and 0 < len(file_name) <= 255 and "/" not in file_name and "\\" not in file_name:
            safe_artifact["file_name"] = file_name
        for key in ("file_size_bytes", "file_mtime_ns"):
            item = artifact.get(key)
            if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
                safe_artifact[key] = item
        if artifact.get("digest_status") in {"not_requested", "verified", "verified_runtime_identity"}:
            safe_artifact["digest_status"] = artifact["digest_status"]
        digest = artifact.get("sha256")
        if isinstance(digest, str) and re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            safe_artifact["sha256"] = digest.lower()
        result["artifact"] = safe_artifact

    generation = value.get("generation")
    if isinstance(generation, dict):
        safe_generation = {}
        for key in ("temperature",):
            item = generation.get(key)
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                safe_generation[key] = float(item)
        for key in ("requested_max_tokens", "effective_max_tokens",
                    "prompt_tokens_estimate", "context_window_tokens"):
            item = generation.get(key)
            if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
                safe_generation[key] = item
        result["generation"] = safe_generation
    return result


# Deterministic chat work-intent trigger. Small and rule-based: a message that
# starts with a work verb and names a subject asks for one bounded work cycle.
# Ordinary chat, questions and greetings never match.
_WORK_REQUEST = re.compile(
    r"^\s*(?:(?:please|can you|could you|would you|will you|now|"
    r"go ahead and|help me|i need you to|i want you to|let's|lets)\s+)*"
    r"(investigate|look into|find out(?:\s+about)?|research|study|examine|"
    r"analy[sz]e|explore|diagnose|verify|check|review|plan|figure out|"
    r"work out|map out|inspect|continue)\b[\s:,-]*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_WORK_PLAIN_GUARD = re.compile(
    r"\b(?:which|what|who|how)\b.{0,40}\b(?:model|are you|you are|your name|"
    r"this assistant|yourself)\b", re.IGNORECASE,
)


def work_request(text):
    """Return one small deterministic work request, or None for plain chat.

    The trigger is rule-based only. It never calls a model and grants no
    authority; the caller still uses the existing admission, permission and
    audit path.
    """
    raw = str(text or "").strip()
    if not raw or len(raw) < 6:
        return None
    match = _WORK_REQUEST.match(raw)
    if not match:
        return None
    subject = " ".join(match.group(2).split()).strip(" ?!.,:;-")
    if len(subject) < 3 or _WORK_PLAIN_GUARD.search(raw):
        return None
    topic = " ".join(raw.split())[:160]
    return {"kind": match.group(1).lower(), "subject": subject[:160], "topic": topic}
