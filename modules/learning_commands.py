"""Explicit operator learning activation through the existing scoped task authority."""
import os
import threading
from pathlib import Path

_chat_cycle_lock = threading.Lock()
_chat_cycle_results = {}
_chat_tasks = {}
_CHAT_TERMINAL_STOP_REASONS = {
    'evidence_found', 'completed', 'nothing_useful', 'stopped', 'failed',
    'not_authorized', 'busy', 'unavailable', 'start_failed', 'time_cap_reached',
}

def start(core,topic=''):
    engine=getattr(core,'autonomous_engine',None)
    if engine is None:return {'state':'unavailable','execution_started':False,'reason':'ALE is not initialized'}
    from server import _get_learning_control,_learning_decision_lock
    from modules.native_runtime_readiness import check_readiness
    with _learning_decision_lock:
        pm,gateway,runtime_id,_=_get_learning_control();pm._load()
        if not pm.check('command.operator.autonomous_learn_start'):
            raise PermissionError('Explicit ALE start command authorization required')
        lifecycle=engine.lifecycle_status()
        if lifecycle['worker_alive'] or lifecycle['unfinished_steps'] or engine.running:
            return {'state':'busy','execution_started':False,'reason':'Existing ALE work still owns its lifecycle','lifecycle':lifecycle}
        readiness=check_readiness(os.environ,Path(os.getenv('NIBLIT_WORKSPACE_ROOT','.')))
        if not readiness['ready']:
            return {'state':'unavailable','execution_started':False,'reason':'Local learning dependencies are not ready','checks':readiness['checks']}
        topic=topic.strip() or 'Niblit canonical memory durability'
        ident=pm.propose_learning(gateway,topic,'Explicit operator Start command: one bounded local-only evidence cycle; no paid calls, code deployment, weight training or trading.',
            source_path='web:approved-providers',renew=True)
        proposal=next(p for p in pm.learning_requests(gateway,runtime_id) if p['id']==ident)
        pm.decide_learning(gateway,ident,proposal['spec_hash'],'approve_once',runtime_id)
        try:
            accepted=engine.start(max_cycles=1,task_authorization=(pm,gateway,ident,runtime_id))
        except Exception:
            pm.finish_learning(gateway,ident,'failed',{'reason':'ALE worker startup failed'});raise
        if not accepted:
            pm.finish_learning(gateway,ident,'failed',{'reason':'ALE lifecycle became busy'})
            return {'state':'busy','execution_started':False,'reason':'ALE lifecycle became busy'}
        state=engine.lifecycle_status()
        if not state['worker_alive'] and not engine.running:
            task=next(p for p in pm.learning_requests(gateway,runtime_id) if p['id']==ident)
            if task['state'] not in ('completed',):
                pm.finish_learning(gateway,ident,'failed',{'reason':'Worker exited without completion'})
                return {'state':'failed','execution_started':False,'reason':'Worker exited before activation was observed','task_id':ident}
        return {'state':'started','execution_started':True,'task_id':ident,'topic':topic,
                'cycles':1,'limits':proposal['spec']['limits'],'local_only':True,'paid_requests':0,
                'lifecycle':state,'funded_execution_enabled':False}

def stop(core):
    engine=getattr(core,'autonomous_engine',None)
    if engine is None:return {'state':'unavailable','execution_started':False,'reason':'ALE is not initialized'}
    finished=engine.stop()
    state=engine.lifecycle_status()
    done=bool(finished and not state['worker_alive'] and not state['unfinished_steps'])
    return {'state':'stopped' if done else 'stopping','execution_started':False,
            'stop_requested':True,'worker_finished':done,'lifecycle':state}


def _read_task(ident):
    """Read one existing learning task record through the existing ledger."""
    from server import _get_learning_control
    pm, gateway, runtime_id, _ = _get_learning_control()
    for item in pm.learning_requests(gateway, runtime_id):
        if item.get('id') == ident:
            return item
    return {}


def _native_steps(report):
    """Steps that the bounded native evidence report records as performed."""
    if not isinstance(report, dict):
        return []
    trace = report.get('research_trace') if isinstance(report.get('research_trace'), dict) else {}
    steps = []
    if trace.get('memory_recall_attempted'):
        steps.append('memory_recall')
    if report.get('research_attempted') or report.get('research_performed'):
        steps.append('research')
    if int(report.get('model_calls') or 0) > 0:
        steps.append('local_model')
    if report.get('self_teacher'):
        steps.append('self_teacher')
    if int(report.get('trainer_source_observations') or 0) > 0:
        steps.append('brain_trainer')
    if report.get('memory'):
        steps.append('memory_write')
    return steps


def _chat_work_max_cycles():
    """Cycle cap for one chat work request (default 3, clamped 1..5)."""
    try:
        value = int(os.getenv('NIBLIT_CHAT_WORK_MAX_CYCLES', '3') or 3)
    except ValueError:
        value = 3
    return max(1, min(value, 5))


def _useful_next_step(status, stop_reason, steps_used, next_step):
    """A cycle continues only after progress and a real remaining next step."""
    return (status == 'completed'
            and stop_reason not in _CHAT_TERMINAL_STOP_REASONS
            and int(steps_used or 0) > 0
            and bool(next_step))


def run_chat_cycle(core, topic, *, request_id='', wait_seconds=None):
    """Run a bounded ALE work task (one or more cycles) for one chat turn.

    Each cycle uses the existing operator activation, permission, task ledger
    and one-cycle ALE worker. It never starts the ongoing loop, schedules work
    or adds an authority. A task continues to another cycle only when the last
    cycle made progress and named a useful remaining next step. It stops at
    once on completion, failure, no progress, no next step, the cycle cap
    (``NIBLIT_CHAT_WORK_MAX_CYCLES`` = 3, clamped 1..5) or the wall-time bound
    (``wait_seconds`` / ``NIBLIT_CHAT_WORK_WAIT_SECONDS`` = 45, capped at 120).
    A repeat of a finished ``request_id`` returns the existing outcome; a
    repeat of a paused task continues it.
    """
    import time
    import uuid

    topic = " ".join(str(topic or '').split())[:160]
    request_key = str(request_id or '').strip()
    max_cycles = _chat_work_max_cycles()
    if wait_seconds is None:
        try:
            wait_seconds = float(os.getenv('NIBLIT_CHAT_WORK_WAIT_SECONDS', '45') or 45)
        except ValueError:
            wait_seconds = 45.0
    wait = max(0.0, min(float(wait_seconds), 120.0))

    task = None
    if request_key:
        with _chat_cycle_lock:
            existing_task = _chat_tasks.get(request_key)
            existing = _chat_cycle_results.get(request_key)
        if (isinstance(existing_task, dict) and existing_task.get('status') == 'paused'
                and existing_task.get('resume_next_step')):
            task = dict(existing_task)
        elif existing is not None:
            return dict(existing)

    cycle_ids = list(task.get('cycle_ids') or []) if task else []
    cycles_run = int(task.get('cycles_run') or 0) if task else 0
    goal = str(task.get('goal') or topic) if task else topic
    steps_all = list(task.get('steps') or []) if task else []
    task_id = str(task.get('task_id') or '') if task else ''
    current_cycle_id = uuid.uuid4().hex
    deadline = None
    first_cycle = True

    def build(status, stop_reason, summary, next_step, *, cycle_id_value, steps,
              learning_succeeded, task_status, last_stop_reason=None):
        return {
            'cycle_id': str(cycle_id_value or task_id or ''),
            'cycle_ids': list(cycle_ids),
            'request_id': str(request_id or ''),
            'task_id': str(task_id or cycle_id_value or ''),
            'topic': goal,
            'status': status,
            'task_status': task_status,
            'cycles_run': cycles_run,
            'steps_used': len(steps),
            'steps': list(steps),
            'stop_reason': stop_reason,
            'last_stop_reason': str(last_stop_reason if last_stop_reason is not None else stop_reason),
            'summary': str(summary)[:400],
            'next_step': str(next_step)[:300],
            'learning_succeeded': bool(learning_succeeded),
        }

    def persist(result, *, task_status, resume_next_step=None, cache=True):
        if not request_key:
            return result
        record = {
            'task_id': result.get('task_id') or result.get('cycle_id') or '',
            'goal': goal,
            'cycles_run': result.get('cycles_run', cycles_run),
            'cycle_ids': list(result.get('cycle_ids') or []),
            'steps': list(result.get('steps') or []),
            'last_stop_reason': result.get('last_stop_reason') or result.get('stop_reason') or '',
            'next_step': str(result.get('next_step') or '')[:300],
            'status': task_status,
            'resume_next_step': str(resume_next_step or '')[:300],
        }
        with _chat_cycle_lock:
            if len(_chat_tasks) >= 256 and request_key not in _chat_tasks:
                _chat_tasks.pop(next(iter(_chat_tasks)))
            _chat_tasks[request_key] = record
            if cache:
                if len(_chat_cycle_results) >= 256 and request_key not in _chat_cycle_results:
                    _chat_cycle_results.pop(next(iter(_chat_cycle_results)))
                _chat_cycle_results[request_key] = dict(result)
        return result

    while True:
        try:
            started = start(core, goal)
        except PermissionError:
            return build('not_started', 'not_authorized',
                'Work cycle did not run: the existing operator learning permission is not granted.',
                'Grant command.operator.autonomous_learn_start in the Core permission file, then try again.',
                cycle_id_value=current_cycle_id, steps=steps_all,
                learning_succeeded=False, task_status='stopped')
        except Exception as exc:
            return build('not_started', 'start_failed',
                f'Work cycle did not run: the learning start failed ({type(exc).__name__}).',
                'Check the Core log, then try again.',
                cycle_id_value=current_cycle_id, steps=steps_all,
                learning_succeeded=False, task_status='stopped')
        info = started if isinstance(started, dict) else {}
        if not info.get('execution_started'):
            state = str(info.get('state') or 'unavailable')
            reason = str(info.get('reason') or 'the learning worker is not available')
            cycle_value = info.get('task_id') or current_cycle_id
            if state == 'busy':
                return build('not_started', 'busy',
                    'Work cycle did not run: existing ALE work is busy.',
                    'Wait for the current learning work to finish, then try again.',
                    cycle_id_value=cycle_value, steps=steps_all,
                    learning_succeeded=False, task_status='stopped')
            if state == 'unavailable':
                return build('not_started', 'unavailable',
                    f'Work cycle did not run: {reason}.',
                    'Start the local model and memory services, then try again.',
                    cycle_id_value=cycle_value, steps=steps_all,
                    learning_succeeded=False, task_status='stopped')
            return build('not_started', 'start_failed',
                f'Work cycle did not run: {reason}.',
                'Check the Core log, then try again.',
                cycle_id_value=cycle_value, steps=steps_all,
                learning_succeeded=False, task_status='stopped')

        current_cycle_id = str(info.get('task_id') or uuid.uuid4().hex)
        if not task_id:
            task_id = current_cycle_id
        cycles_run += 1
        cycle_ids.append(current_cycle_id)
        if deadline is None:
            deadline = time.monotonic() + wait
        join_timeout = wait if first_cycle else max(0.0, deadline - time.monotonic())
        first_cycle = False
        engine = getattr(core, 'autonomous_engine', None)
        worker = getattr(engine, 'learning_thread', None)
        if worker is not None and worker is not threading.current_thread():
            try:
                worker.join(max(0.0, join_timeout))
            except Exception:
                pass
        if worker is not None and getattr(worker, 'is_alive', lambda: False)():
            result = build('running', 'time_cap_reached',
                f"Work cycle '{current_cycle_id}' is still running after {int(wait)}s; no result is available yet.",
                'Ask again shortly to read the result; the cycle keeps its existing bounded limits.',
                cycle_id_value=current_cycle_id, steps=steps_all,
                learning_succeeded=False, task_status='paused')
            return persist(result, task_status='paused')

        task_data = {}
        try:
            task_data = _read_task(current_cycle_id) or {}
        except Exception:
            task_data = {}
        task_state = str(task_data.get('state') or '')
        report = task_data.get('result') if isinstance(task_data.get('result'), dict) else {}
        if task_state in ('pending', 'approved', 'running', ''):
            result = build('running', 'time_cap_reached',
                f"Work cycle '{current_cycle_id}' has no terminal result yet.",
                'Ask again shortly to read the result; the cycle keeps its existing bounded limits.',
                cycle_id_value=current_cycle_id, steps=steps_all,
                learning_succeeded=False, task_status='paused')
            return persist(result, task_status='paused')

        report_state = str(report.get('state') or '')
        if task_state == 'completed':
            status = 'completed'
            if report.get('learning_succeeded') or report_state == 'candidate_for_review':
                stop_reason = 'evidence_found'
            elif report_state.startswith('stopped'):
                stop_reason = 'stopped'
            elif report_state in ('knowledge_gap', 'findings_uninterpreted', 'deferred', 'awaiting_approval'):
                stop_reason = 'nothing_useful'
            else:
                stop_reason = report_state or 'completed'
        elif task_state == 'failed':
            status = 'failed'
            if report_state in ('knowledge_gap', 'retrieval_failure', 'findings_uninterpreted', 'deferred', 'awaiting_approval'):
                stop_reason = 'nothing_useful'
            else:
                stop_reason = report_state or 'failed'
        elif task_state in ('cancelled', 'expired', 'interrupted'):
            status = 'failed'
            stop_reason = task_state
        else:
            status = 'failed'
            stop_reason = 'no_terminal_record'

        outcome_info = report.get('outcome') if isinstance(report.get('outcome'), dict) else {}
        raw_next_step = str(report.get('reason') or outcome_info.get('next_action') or '').strip()
        next_step = raw_next_step
        if stop_reason == 'evidence_found':
            evidence = report.get('evidence') if isinstance(report.get('evidence'), list) else []
            model_calls = int(report.get('model_calls') or 0)
            memory_note = ' and stored an unverified memory observation' if report.get('memory') else ''
            summary = (f"One bounded work cycle studied '{goal}': {model_calls} local model call(s), "
                       f"{len(evidence)} cited evidence item(s){memory_note}.")
            if not next_step:
                next_step = 'Review the recorded observation and ask a follow-up question.'
        elif stop_reason == 'nothing_useful':
            summary = (f"One bounded work cycle studied '{goal}' and stopped because it had no usable "
                       'evidence, so it did no further work.')
            if not next_step:
                next_step = 'Consult an approved primary source for this topic; no knowledge was established.'
        elif stop_reason == 'stopped':
            summary = f"One bounded work cycle for '{goal}' stopped early ({report_state or 'stopped'})."
            if not next_step:
                next_step = 'Ask again to run a fresh bounded work cycle.'
        elif status == 'failed':
            summary = f"Work cycle for '{goal}' did not complete ({report_state or stop_reason})."
            if not next_step:
                next_step = 'Check the Core log for this cycle, then try again.'
        else:
            summary = f"One bounded work cycle for '{goal}' finished ({report_state or stop_reason})."
            if not next_step:
                next_step = 'Review the result and decide the next step.'

        cycle_steps = _native_steps(report)
        steps_all.extend(cycle_steps)
        learning_succeeded = bool(report.get('learning_succeeded'))
        useful = _useful_next_step(status, stop_reason, len(cycle_steps), raw_next_step)
        if useful and cycles_run >= max_cycles:
            result = build('stopped', 'cycle_cap',
                f"Work task for '{goal}' stopped at the cycle cap "
                f"({cycles_run} cycle(s) run) with more work remaining.",
                raw_next_step, cycle_id_value=current_cycle_id, steps=steps_all,
                learning_succeeded=learning_succeeded, task_status='stopped',
                last_stop_reason=stop_reason)
            return persist(result, task_status='stopped')
        if useful:
            remaining = deadline - time.monotonic() if deadline is not None else 0.0
            if remaining > 0.0:
                continue
            result = build('paused', 'time_cap_reached',
                f"Work task for '{goal}' paused after {cycles_run} bounded cycle(s): "
                'the request time bound was reached while more work remained.',
                raw_next_step, cycle_id_value=current_cycle_id, steps=steps_all,
                learning_succeeded=learning_succeeded, task_status='paused',
                last_stop_reason=stop_reason)
            return persist(result, task_status='paused', resume_next_step=raw_next_step)

        final_summary = (summary if cycles_run <= 1
                         else f"Work task ran {cycles_run} bounded cycles. {summary}")
        task_status = ('completed' if status == 'completed' and stop_reason in ('evidence_found', 'completed')
                       else 'stopped')
        result = build(status, stop_reason, final_summary, next_step,
                       cycle_id_value=current_cycle_id, steps=steps_all,
                       learning_succeeded=learning_succeeded, task_status=task_status)
        return persist(result, task_status=task_status)
