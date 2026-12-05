"""Durable tool effects, separate from the model's compressible context."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from .contracts import ToolOutcome


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class Journal:
    @staticmethod
    def new_effect_id():
        return 'effect-' + uuid.uuid4().hex

    def __init__(self, path: Path, namespace: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS effects ('
            'id TEXT PRIMARY KEY, namespace TEXT, request_id TEXT, name TEXT, arguments TEXT,'
            'is_write INTEGER, status TEXT, result TEXT, version TEXT, created REAL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS effect_goals(effect_id TEXT PRIMARY KEY,goal_id TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS draft_intents('
                        'effect_id TEXT PRIMARY KEY REFERENCES effects(id), payload TEXT NOT NULL)')
        self.db.execute('CREATE INDEX IF NOT EXISTS effects_by_request '
                        'ON effects(namespace,request_id,name,status)')
        self.db.commit()
        self.namespace = namespace
        self.lock = threading.RLock()

    def records(self):
        with self.lock:
            rows = self.db.execute('SELECT * FROM effects WHERE namespace=? ORDER BY created,id',
                                   (self.namespace,)).fetchall()
        return [{**dict(r), 'arguments': json.loads(r['arguments']), 'result': json.loads(r['result'])}
                for r in rows]

    def observed_reads(self):
        with self.lock:
            return {row['id']: (row['request_id'], row['name']) for row in self.db.execute(
                "SELECT id,request_id,name FROM effects WHERE namespace=? AND is_write=0 AND status='observed'",
                (self.namespace,))}

    def close(self):
        self.db.close()

    def incident_reads(self, request_id, before_effect=None):
        query = ("SELECT result FROM effects WHERE namespace=? AND request_id=? "
                 "AND name='read_incident' AND status='observed'")
        params = (self.namespace, request_id)
        if before_effect is not None:
            query += ' AND rowid < (SELECT rowid FROM effects WHERE id=? AND namespace=? AND request_id=?)'
            params += (before_effect, self.namespace, request_id)
        with self.lock:
            rows = self.db.execute(query + ' ORDER BY rowid', params).fetchall()
        reads = [json.loads(row['result']) for row in rows]
        return {read['id']:read for read in reads if read.get('id') and read.get('digest')}

    def draft_intent(self, effect_id):
        with self.lock:
            row = self.db.execute('SELECT d.payload FROM draft_intents d JOIN effects e ON e.id=d.effect_id '
                                  'WHERE e.namespace=? AND e.id=?', (self.namespace, effect_id)).fetchone()
        return json.loads(row['payload']) if row else None

    def pending_drafts(self, request_id, port):
        name = getattr(port, 'recoverable_draft_tool', None)
        if name is None:
            return []
        if request_id != port.run_id:
            raise PermissionError('原建单操作与当前任务不匹配')
        with self.lock:
            return [row['id'] for row in self.db.execute(
                "SELECT id FROM effects WHERE namespace=? AND request_id=? AND name=? AND is_write=1 "
                "AND status='unknown' ORDER BY created,id", (self.namespace, request_id, name))]

    def settle_draft(self, effect_id, port, emit, *, recovery=True):
        """The registration is already durable. A crash here leaves that operation retryable."""
        with self.lock:
            row = self.db.execute('SELECT * FROM effects WHERE id=? AND namespace=? AND request_id=? '
                                  'AND name=? AND is_write=1',
                                  (effect_id, self.namespace, port.run_id, port.recoverable_draft_tool)).fetchone()
            if not row:
                raise PermissionError('原建单操作与当前任务不匹配')
            if row['status'] != 'unknown':
                return {'evidence_id':effect_id, 'status':row['status'],
                        'value':json.loads(row['result']), 'reused':True}
        arguments = json.loads(row['arguments'])
        try:
            with self.lock, self.db:
                intent = self.draft_intent(effect_id)
                if intent is None:
                    # Legacy journal: only observations recorded before the original call are admissible.
                    intent = port.prepare_draft(arguments, before_effect=effect_id)
                    self.db.execute('INSERT INTO draft_intents VALUES(?,?) ON CONFLICT(effect_id) DO NOTHING',
                                    (effect_id, canonical(intent)))
                    intent = self.draft_intent(effect_id)
            outcome = port.save_prepared_draft(intent, effect_id)
        except (ValueError, PermissionError, LookupError) as exc:
            outcome = ToolOutcome({'error':type(exc).__name__, 'message':str(exc)}, 'refused')
        with self.lock, self.db:
            updated = self.db.execute("UPDATE effects SET status=?,result=?,version=? WHERE id=? AND status='unknown'",
                                      (outcome.status, canonical(outcome.value), port.version(), effect_id))
            if not updated.rowcount:
                settled = self.db.execute('SELECT status,result FROM effects WHERE id=?', (effect_id,)).fetchone()
                return {'evidence_id':effect_id, 'status':settled['status'],
                        'value':json.loads(settled['result']), 'reused':True}
        record = {'evidence_id':effect_id, 'status':outcome.status, 'value':outcome.value}
        emit('operation_reconciled' if recovery else 'tool_effect',
             {'name':row['name'], 'arguments':arguments, 'request_id':port.run_id, **record})
        return record

    def _invoke_draft(self, spec, arguments, request_id, port, emit, goal_id):
        if request_id != port.run_id:
            raise PermissionError('原建单操作与当前任务不匹配')
        encoded = canonical(arguments)
        # One logical draft per run. Serialize selection and registration across connections,
        # then release the journal transaction before starting the business write.
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            previous = self.db.execute(
                "SELECT id,arguments FROM effects WHERE namespace=? AND request_id=? AND name=? "
                "AND is_write=1 AND (status IN ('unknown','committed') OR "
                "(status='refused' AND EXISTS(SELECT 1 FROM draft_intents WHERE effect_id=effects.id))) "
                "ORDER BY created,id LIMIT 1",
                (self.namespace, request_id, spec.name)).fetchone()
            if previous:
                key = previous['id']
            else:
                key = self.new_effect_id()
                try:
                    intent = port.prepare_draft(arguments)
                except (ValueError, PermissionError, LookupError) as exc:
                    outcome = ToolOutcome({'error':type(exc).__name__, 'message':str(exc)}, 'refused')
                else:
                    outcome = ToolOutcome({'pending':True}, 'unknown')
                self.db.execute('INSERT INTO effects VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (key,self.namespace,request_id,spec.name,encoded,1,outcome.status,
                     canonical(outcome.value),port.version(),time.time()))
                if goal_id:
                    self.db.execute('INSERT INTO effect_goals VALUES(?,?)', (key, goal_id))
                if outcome.status == 'unknown':
                    self.db.execute('INSERT INTO draft_intents VALUES(?,?)', (key, canonical(intent)))
        if previous is None and outcome.status == 'refused':
            result = {'evidence_id':key, 'status':'refused', 'value':outcome.value}
            emit('tool_effect', {'name':spec.name, 'arguments':arguments, 'request_id':request_id, **result})
            return result
        if previous and json.loads(previous['arguments']) != arguments:
            conflict = {'error':'draft_conflict', 'original_operation_id':key,
                        'message':'本次建单内容与原操作不同，请核对原请求。'}
            emit('draft_conflict', {'request_id':request_id, **conflict})
            return {'status':'refused', 'value':conflict}
        result = self.settle_draft(key, port, emit, recovery=previous is not None)
        if previous:
            result['reused'] = True
            emit('effect_reused', {'id':key, 'name':spec.name, 'request_id':request_id, **result})
        return result

    def invoke(self, spec, arguments, request_id, port, emit,*,goal_id=None):
        with self.lock:
            if spec.write and spec.name == getattr(port, 'recoverable_draft_tool', None):
                return self._invoke_draft(spec, arguments, request_id, port, emit, goal_id)
            matching = [r for r in self.records() if r['name'] == spec.name and r['arguments'] == arguments]
            if spec.write:
                unknown = next((r for r in reversed(matching) if r['status'] == 'unknown'), None)
                if unknown:
                    return {'evidence_id': unknown['id'], 'status': 'unknown',
                            'value': unknown['result'], 'reused': True,
                            'instruction': 'Use reconcile_operation before any retry of this uncertain write.'}
                committed = next((r for r in reversed(matching)if r['status']=='committed'and (
                    r['request_id']==request_id or goal_id and self.db.execute(
                        'SELECT 1 FROM effect_goals WHERE effect_id=? AND goal_id=?',(r['id'],goal_id)).fetchone())),None)
                if committed:
                    emit('effect_reused', committed)
                    return {'evidence_id': committed['id'], 'status': 'committed',
                            'value': committed['result'], 'reused': True}
            version = port.version()
            key = self.new_effect_id()
            initial = 'unknown' if spec.write else 'observed'
            self.db.execute('INSERT INTO effects VALUES(?,?,?,?,?,?,?,?,?,?)',
                (key,self.namespace,request_id,spec.name,canonical(arguments),int(spec.write),initial,
                 canonical({'pending': True}),version,time.time()))
            if goal_id:self.db.execute('INSERT INTO effect_goals VALUES(?,?)',(key,goal_id))
            self.db.commit()  # persist before entering a side-effecting backend
            try:
                outcome = port.execute(spec.name, arguments, key)
            except (TimeoutError, ConnectionError) as exc:
                outcome = ToolOutcome({'error': type(exc).__name__, 'needs_reconciliation': spec.write},
                                      'unknown' if spec.write else 'refused')
            except (ValueError, PermissionError, LookupError) as exc:
                outcome = ToolOutcome({'error': type(exc).__name__, 'message': str(exc)}, 'refused')
            except BaseException:
                # The durable pending write remains unknown if execution stops.
                raise
            self.db.execute('UPDATE effects SET status=?, result=?, version=? WHERE id=?',
                            (outcome.status,canonical(outcome.value),port.version(),key))
            self.db.commit()
            record = {'evidence_id': key, 'status': outcome.status, 'value': outcome.value}
            emit('tool_effect', {'name':spec.name,'arguments':arguments,'request_id':request_id,**record})
            return record

    def reconcile(self, ident, port, emit):
        with self.lock:
            record = next((r for r in self.records() if r['id'] == ident), None)
            if not record:
                raise ValueError('Operation does not belong to this conversation')
            if record['name'] == getattr(port, 'recoverable_draft_tool', None) and record['request_id'] != port.run_id:
                raise PermissionError('原建单操作与当前任务不匹配')
            if record['status'] != 'unknown':
                return {'evidence_id': ident, 'status':record['status'],'value':record['result']}
            result = port.reconcile(record['name'], record['arguments'], ident)
            with self.db:
                updated = self.db.execute("UPDATE effects SET status=?,result=?,version=? WHERE id=? AND status='unknown'",
                                          (result.status,canonical(result.value),port.version(),ident))
                if not updated.rowcount:
                    row = self.db.execute('SELECT status,result FROM effects WHERE id=?', (ident,)).fetchone()
                    result = ToolOutcome(json.loads(row['result']), row['status'])
            emit('operation_reconciled', {'evidence_id':ident,'status':result.status,'value':result.value})
            return {'evidence_id':ident,'status':result.status,'value':result.value}

    def snapshot(self,request_id=None,*,request_ids=None,current_version=None,pending_request_id=None):
        records = self.records()
        if pending_request_id is not None:
            records = [r for r in records if r['status'] != 'unknown' or r['request_id'] == pending_request_id]
        scope=request_ids if request_ids is not None else {request_id}if request_id is not None else None
        if scope is not None:
            records=[r for r in records if r['request_id']in scope or r['status']=='unknown']
        observations=[]
        for r in records[-8:]:
            observation={'evidence_id':r['id'],'tool':r['name'],
                         'status':r['status'],'value':r['result']}
            if current_version is not None:
                # The receipt proves what this tool returned at execution time;
                # it never changes into a claim about the entity's current state.
                observation.update(evidence_kind='historical_tool_receipt',recorded_at=r['created'],
                    observed_state_version=r['version'],
                    state_changed_since_observation=str(r['version'])!=str(current_version))
            observations.append(observation)
        return {'committed': [r['id'] for r in records if r['status'] == 'committed'],
                'uncertain': [r['id'] for r in records if r['status'] == 'unknown'],
                'recent_observations': observations}
