"""Shared task admission via the existing private memory gateway.

No queue, prompt storage, paid provider or expiry-based overlap. The authority
survives process restarts in SQLite. Ambiguous failures remain quarantined.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import asyncio
import hashlib
import os
from pathlib import Path
import re
import secrets
import time
import urllib.error
import uuid
from urllib.parse import urlsplit
import httpx

_held=ContextVar('niblit_task_held',default=False)
_lease=ContextVar('niblit_task_lease',default=None)
_cancel_event=ContextVar('niblit_task_cancel_event',default=None)
_request_id=ContextVar('niblit_request_id',default=None)

def resolve_request_id(candidate=None):
    """One request id per turn: keep a valid 32-hex client id, else make one."""
    if isinstance(candidate,str) and re.fullmatch(r'[a-f0-9]{32}',candidate):
        return candidate
    return uuid.uuid4().hex

def current_request_id():
    """Return the request id bound to this turn, or None outside a turn."""
    return _request_id.get()

@contextmanager
def request_id_scope(request_id):
    token=_request_id.set(request_id)
    try:
        yield
    finally:
        _request_id.reset(token)

def check_cancelled():
    event=_cancel_event.get()
    if event is not None and event.is_set():raise TaskCancelled('Research request cancelled; no further work scheduled')

def delegation_headers():
    token=_lease.get()
    return {'x-niblit-task-token':token} if token else {}


def ambiguous_failure(exc):
    seen=set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc,urllib.error.HTTPError):return exc.code>=500 or exc.code in (408,429)
        if isinstance(exc,(httpx.TransportError,TimeoutError,urllib.error.URLError,KeyboardInterrupt,SystemExit,asyncio.CancelledError)):
            return True
        if isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code>=500:return True
        exc=exc.__cause__ or exc.__context__
    return False


class AdmissionBusy(RuntimeError):pass
class AdmissionUncertain(RuntimeError):pass
class TaskCancelled(RuntimeError):pass


def task_is_held():return _held.get()


class TaskAuthority:
    def __init__(self,gateway):
        self.gateway=gateway
        with gateway.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS task_admission(singleton INTEGER PRIMARY KEY CHECK(singleton=1),state TEXT,token_hash TEXT,owner TEXT,started REAL,request_id TEXT)')
            columns={row[1] for row in db.execute('PRAGMA table_info(task_admission)').fetchall()}
            if 'request_id' not in columns:
                db.execute('ALTER TABLE task_admission ADD COLUMN request_id TEXT')
            db.execute('''CREATE TABLE IF NOT EXISTS task_admission_audit(
                id INTEGER PRIMARY KEY, at REAL NOT NULL, request_id TEXT,
                owner TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL)''')

            db.execute('''CREATE TABLE IF NOT EXISTS trading_admission(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), state TEXT NOT NULL,
                token_hash TEXT NOT NULL, owner TEXT NOT NULL, started REAL NOT NULL,
                pid INTEGER NOT NULL, process_started REAL NOT NULL, session_id TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS trading_admission_audit(
                id INTEGER PRIMARY KEY, at REAL NOT NULL, session_id TEXT,
                decision TEXT NOT NULL, reason TEXT NOT NULL)''')

            db.execute('CREATE TABLE IF NOT EXISTS inference_foreground_wait(singleton INTEGER PRIMARY KEY CHECK(singleton=1),request_id TEXT NOT NULL,expires REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS task_delegations(token_hash TEXT, request_id TEXT, state TEXT, PRIMARY KEY(token_hash,request_id))')

    @staticmethod
    def _owner_gone(pid, process_started):
        import psutil
        try:
            return abs(psutil.Process(pid).create_time() - process_started) > 0.01
        except psutil.NoSuchProcess:
            return True
        except (psutil.Error, OSError):
            return False

    @staticmethod
    def _trading_audit(db, session_id, decision, reason):
        db.execute('INSERT INTO trading_admission_audit(at,session_id,decision,reason) VALUES(?,?,?,?)',
                   (time.time(), session_id, decision, reason))

    @staticmethod
    def _task_audit(db, request_id, owner, decision, reason):
        db.execute('INSERT INTO task_admission_audit(at,request_id,owner,decision,reason) VALUES(?,?,?,?,?)',
                   (time.time(), request_id, owner, decision, reason))

    def _acquire_trading(self, session_id):
        # Broker delivery is deterministic and does not consume the inference
        # provider. Keep its single-flight reservation in the same authority.
        import psutil
        token = secrets.token_urlsafe(32)
        denied = None
        with self.gateway.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM trading_admission WHERE singleton=1').fetchone()
            if row:
                has_ledger = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trading_orders'"
                ).fetchone()
                uncertain = has_ledger and db.execute(
                    "SELECT 1 FROM trading_orders WHERE state IN ('sending','unknown','partial')"
                ).fetchone()
                if has_ledger and not uncertain and self._owner_gone(row['pid'], row['process_started']):
                    db.execute('DELETE FROM trading_admission WHERE singleton=1')
                    self._trading_audit(db, row['session_id'], 'recovered',
                                        'Owner process ended and broker ledger has no uncertain delivery')
                else:
                    denied = ('Prior broker delivery is quarantined' if row['state'] == 'quarantined'
                              else 'Another Core broker cycle owns admission')
            if denied:
                self._trading_audit(db, session_id, 'denied', denied)
            else:
                db.execute("INSERT INTO trading_admission VALUES(1,'active',?,'trading_cycle',?,?,?,?)",
                           (hashlib.sha256(token.encode()).hexdigest(), time.time(),
                            os.getpid(), psutil.Process().create_time(), session_id))
                self._trading_audit(db, session_id, 'granted', 'Core broker cycle admitted')
        if denied:
            raise AdmissionBusy(denied)
        return {'token': token, 'owner': 'trading_cycle', 'queued': False}

    def acquire(self,owner,*,session_id=None,request_id=None):
        if owner == 'trading_cycle':
            return self._acquire_trading(session_id)
        if owner not in {'portal_chat','local_tutor','core_tool_loop','core_inference','autonomous_step','trading_cycle','niblit_chat'}:raise ValueError('Unknown task owner')
        token=secrets.token_urlsafe(32)
        with self.gateway.db() as db:
            db.execute('BEGIN IMMEDIATE')
            now=time.time()
            # This expiry applies only to an ungranted scheduling preference.
            # Active/quarantined inference leases are NEVER expired or stolen.
            db.execute('DELETE FROM inference_foreground_wait WHERE expires<=?',(now,))
            waiter=db.execute('SELECT request_id,expires FROM inference_foreground_wait WHERE singleton=1').fetchone()
            active=db.execute('SELECT state FROM task_admission WHERE singleton=1').fetchone()
            if owner=='niblit_chat':
                import re
                if not isinstance(request_id,str) or not re.fullmatch('[a-f0-9]{32}',request_id):raise ValueError('Interactive request identity required')
                if active and active['state']=='quarantined':raise AdmissionUncertain('Prior inference remains quarantined')
                if waiter and waiter['request_id']!=request_id:raise AdmissionBusy('Another interactive message is waiting')
                if active:
                    db.execute('INSERT OR IGNORE INTO inference_foreground_wait VALUES(1,?,?)',(request_id,now+60))
                    return {'waiting':True,'queued':True,'retry_after':.5}
            elif waiter:
                raise AdmissionBusy('Interactive chat has the next inference slot')
            if active:raise AdmissionBusy('Another task is active or quarantined; no work queued')
            db.execute('DELETE FROM inference_foreground_wait WHERE request_id=?',(request_id,))
            stored_request_id=request_id if owner=='niblit_chat' else None
            db.execute('INSERT INTO task_admission(singleton,state,token_hash,owner,started,request_id) VALUES(1,?,?,?,?,?)',
                       ('active',hashlib.sha256(token.encode()).hexdigest(),owner,now,stored_request_id))
            if owner=='niblit_chat':
                self._task_audit(db,request_id,owner,'acquired','Interactive chat admitted')
        return {'token':token,'owner':owner,'queued':False}

    def finish(self,token,uncertain=False):
        with self.gateway.db() as db:
            db.execute('BEGIN IMMEDIATE')
            broker = db.execute('SELECT token_hash,session_id FROM trading_admission WHERE singleton=1').fetchone()
            if broker and secrets.compare_digest(broker['token_hash'], hashlib.sha256(token.encode()).hexdigest()):
                if uncertain:
                    db.execute("UPDATE trading_admission SET state='quarantined' WHERE singleton=1")
                else:
                    db.execute('DELETE FROM trading_admission WHERE singleton=1')
                state = 'quarantined' if uncertain else 'idle'
                self._trading_audit(db, broker['session_id'], state, 'Core broker cycle finished')
                return {'state': state}
            row=db.execute('SELECT token_hash,owner,request_id FROM task_admission WHERE singleton=1').fetchone()
            if not row or not secrets.compare_digest(row[0],hashlib.sha256(token.encode()).hexdigest()):raise ValueError('Task ownership mismatch')
            busy=db.execute("SELECT 1 FROM task_delegations WHERE token_hash=? AND state='active'",(row[0],)).fetchone()
            state=db.execute('SELECT state FROM task_admission WHERE singleton=1').fetchone()[0]
            uncertain=uncertain or bool(busy) or bool(db.execute("SELECT 1 FROM task_delegations WHERE token_hash=? AND state='uncertain'",(row[0],)).fetchone())
            if uncertain:db.execute("UPDATE task_admission SET state='quarantined' WHERE singleton=1")
            else:db.execute('DELETE FROM task_admission WHERE singleton=1')
            if row['owner']=='niblit_chat':
                self._task_audit(db,row['request_id'],row['owner'],'finished',
                    'Interactive chat finished'+('; task quarantined: delegated work incomplete or uncertain' if uncertain else ''))
        return {'state':'quarantined' if uncertain else 'idle'}

    def delegate(self,token,request_id,complete=False,uncertain=False):
        import re
        if not isinstance(token,str) or not 32<=len(token)<=120 or not re.fullmatch(r'[a-f0-9]{32}',request_id):
            raise ValueError('Invalid delegation')
        hashed=hashlib.sha256(token.encode()).hexdigest()
        with self.gateway.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT token_hash,state FROM task_admission WHERE singleton=1').fetchone()
            if not row or not secrets.compare_digest(row[0],hashed):raise ValueError('Task ownership mismatch')
            if not complete and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_authorizations'").fetchone():
                grant=db.execute('SELECT state,expires FROM task_authorizations WHERE token_hash=?',(hashed,)).fetchone()
                if grant and (grant['state']!='running' or grant['expires']<=time.time()):raise AdmissionBusy('Learning task authorization revoked or expired')
                if grant and db.execute('SELECT count(*) FROM task_delegations WHERE token_hash=?',(hashed,)).fetchone()[0]>=1:raise AdmissionBusy('Approved learning generation budget exhausted')
            if complete:
                uncertain=uncertain or row[1]=='quarantined'
                changed=db.execute("UPDATE task_delegations SET state=? WHERE token_hash=? AND request_id=? AND state='active'",('uncertain' if uncertain else 'complete',hashed,request_id)).rowcount
                if changed!=1:raise ValueError('Unknown or completed delegation')
                if uncertain:db.execute("UPDATE task_admission SET state='quarantined' WHERE singleton=1")
            else:
                if row[1]!='active':raise AdmissionBusy('Task quarantined')
                if db.execute("SELECT 1 FROM task_delegations WHERE token_hash=? AND (state='active' OR request_id=?)",(hashed,request_id)).fetchone():raise AdmissionBusy('Delegation busy or replayed')
                db.execute('INSERT INTO task_delegations VALUES(?,?,?)',(hashed,request_id,'active'))
        return {'state':'complete' if complete else 'claimed','execution_authorized':False}

    def recover_quarantined(self, *, confirm_producers_stopped=False,
                            producer_ports=(), model_ports=(),
                            key_path=None, port_is_open=None, model_is_idle=None):
        with self.gateway.db() as db:
            return recover_quarantined(
                db, confirm_producers_stopped=confirm_producers_stopped,
                producer_ports=producer_ports, model_ports=model_ports,
                key_path=key_path, port_is_open=port_is_open,
                model_is_idle=model_is_idle)

    def status(self, resource='inference'):
        with self.gateway.db() as db:
            if resource == 'broker':
                row = db.execute(
                    'SELECT state,owner,started,session_id,pid,process_started '
                    'FROM trading_admission WHERE singleton=1'
                ).fetchone()
            else:
                row = db.execute('SELECT state,owner,started FROM task_admission WHERE singleton=1').fetchone()
        result = dict(row) if row else {'state':'idle'}
        if resource == 'broker' and row:
            result['owner_process_ended'] = self._owner_gone(row['pid'], row['process_started'])
        if resource != 'broker':
            with self.gateway.db() as db:
                waiting=db.execute('SELECT expires FROM inference_foreground_wait WHERE expires>?',(time.time(),)).fetchone()
            result.update(queued=bool(waiting),waiting_owner='niblit_chat' if waiting else None)
            return result
        return {**result, 'queued': False}


class AdmissionRecoveryRefused(RuntimeError):
    """Raised when a quarantine recovery cannot be proven safe."""


def _port_open(port: int, timeout: float = 1.0) -> bool:
    import socket
    with socket.socket() as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(('127.0.0.1', int(port))) == 0


def _model_slots_idle(port: int, *, key_path=None, timeout: float = 3.0) -> bool:
    if not _port_open(port):
        return True
    if key_path is None:
        raise AdmissionRecoveryRefused('Local model key unavailable; idle state is unverified')
    try:
        key = Path(key_path).read_text(encoding='utf-8').strip()
    except OSError as exc:
        raise AdmissionRecoveryRefused('Local model key unavailable; idle state is unverified') from exc
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            response = client.get(
                'http://127.0.0.1:%d/slots' % int(port),
                headers={'Authorization': 'Bearer ' + key}, timeout=timeout)
            response.raise_for_status()
            slots = response.json()
    except Exception as exc:
        raise AdmissionRecoveryRefused(
            'Local model idle state is unverified; recovery refused') from exc
    if not isinstance(slots, list) or any(slot.get('is_processing', True) for slot in slots):
        raise AdmissionRecoveryRefused(
            'Local model is busy or idle state is unverified; recovery refused')
    return True


def recover_quarantined(db, *, confirm_producers_stopped=False,
                        producer_ports=(), model_ports=(), key_path=None,
                        port_is_open=None, model_is_idle=None):
    """Explicit, audited recovery of one quarantined task-admission row.

    Refuses unless every configured producer port is closed, every local
    model is idle (or not running), and the operator supplied the explicit
    confirmation. The row deletion and ``recovered`` audit row commit in one
    ``BEGIN IMMEDIATE`` transaction. Active leases and other rows are untouched.
    """
    if confirm_producers_stopped is not True:
        raise AdmissionRecoveryRefused(
            'Stop all request producers and supply the explicit confirmation flag')
    check_port = port_is_open or _port_open
    for port in producer_ports:
        try:
            listening = bool(check_port(port))
        except Exception as exc:
            raise AdmissionRecoveryRefused(
                'Producer state is unverified on port %d; recovery refused' % int(port)) from exc
        if listening:
            raise AdmissionRecoveryRefused(
                'Producer port %d is still listening; stop Niblit Core, Cloud, Lean, portal, '
                'memory desk and paper runtime before recovery' % int(port))
    check_model = model_is_idle or (lambda port: _model_slots_idle(port, key_path=key_path))
    for port in model_ports:
        try:
            idle = bool(check_model(port))
        except AdmissionRecoveryRefused:
            raise
        except Exception as exc:
            raise AdmissionRecoveryRefused(
                'Local model idle state is unverified on port %d; recovery refused' % int(port)) from exc
        if not idle:
            raise AdmissionRecoveryRefused(
                'Local model on port %d is busy or unverified; recovery refused' % int(port))

    db.execute('BEGIN IMMEDIATE')
    try:
        row = db.execute(
            'SELECT state,owner,started,request_id FROM task_admission WHERE singleton=1'
        ).fetchone()
        if row is None:
            db.execute('ROLLBACK')
            return {'recovered': False, 'state': 'idle'}
        columns = set(row.keys()) if hasattr(row, 'keys') else set()
        def value(key, index):
            return row[key] if key in columns else row[index]
        state = str(value('state', 0))
        if state != 'quarantined':
            db.execute('ROLLBACK')
            raise AdmissionRecoveryRefused(
                'Only a quarantined task admission can be recovered (current state: %s)' % state)
        owner = value('owner', 1)
        started = value('started', 2)
        request_id = value('request_id', 3)
        db.execute('DELETE FROM task_admission WHERE singleton=1')
        db.execute(
            'INSERT INTO task_admission_audit(at,request_id,owner,decision,reason) '
            'VALUES(?,?,?,?,?)',
            (time.time(), request_id, owner, 'recovered',
             'Explicit operator recovery after producer-stop confirmation and local model idle check'))
        db.execute('COMMIT')
    except Exception:
        if getattr(db, 'in_transaction', False):
            db.execute('ROLLBACK')
        raise
    return {'recovered': True, 'state': 'idle', 'owner': owner,
            'started': started, 'request_id': request_id}


@contextmanager
def admitted(owner):
    if os.getenv('NIBLIT_SHARED_ADMISSION','0')!='1' or _held.get():
        yield;return
    url=os.getenv('NIBLIT_ADMISSION_URL','http://127.0.0.1:8772')
    parsed=urlsplit(url)
    if parsed.scheme!='http' or parsed.hostname not in {'127.0.0.1','localhost','host.docker.internal'} or parsed.port!=8772 or parsed.path or parsed.query or parsed.fragment or parsed.username:
        raise ValueError('Admission authority must be the fixed private gateway')
    keypath=os.getenv('NIBLIT_PORTAL_GGUF_KEY_FILE',str(Path(__file__).resolve().parents[1]/'runtime/client-portal/gguf-api-key'))
    key=Path(keypath).read_text().strip()
    if len(key)<32:raise ValueError('Admission authentication unavailable')
    with httpx.Client(trust_env=False,timeout=5) as client:
        headers={'Authorization':'Bearer '+key}
        body={'owner':owner}
        if owner=='niblit_chat':
            body['request_id']=resolve_request_id(_request_id.get())
        deadline=time.monotonic()+60
        while True:
            check_cancelled()
            response=client.post(url+'/api/local-tutor/task/acquire',headers=headers,json=body)
            if response.status_code==423:raise AdmissionUncertain('Prior inference needs verified recovery')
            if response.status_code==409:raise AdmissionBusy('Another task or interactive message owns admission')
            response.raise_for_status();payload=response.json()
            if payload.get('waiting'):
                if owner!='niblit_chat' or time.monotonic()>=deadline:raise AdmissionBusy('Interactive wait limit reached; no generation started')
                time.sleep(.5);continue
            lease=payload['token'];break
        marker=_held.set(True)
        lease_marker=_lease.set(lease)
        try:
            yield
        except BaseException as exc:
            # No automatic expiry: the old provider may still be generating.
            try:client.post(url+'/api/local-tutor/task/finish',headers=headers,json={'token':lease,'uncertain':ambiguous_failure(exc)}).raise_for_status()
            except Exception:pass
            raise
        else:
            finished=client.post(url+'/api/local-tutor/task/finish',headers=headers,json={'token':lease,'uncertain':False})
            finished.raise_for_status()
            if finished.json().get('state')=='quarantined':
                raise AdmissionUncertain('Task remains reserved: delegated work is incomplete or uncertain')
        finally:
            _lease.reset(lease_marker)
            _held.reset(marker)


def task_owned(owner):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args,**kwargs):
            event=kwargs.get('cancel_event') or _cancel_event.get()
            marker=_cancel_event.set(event)
            try:
                check_cancelled()
                with admitted(owner):
                    result=fn(*args,**kwargs)
                    check_cancelled()
                    return result
            finally:_cancel_event.reset(marker)
        return wrapped
    return decorate
