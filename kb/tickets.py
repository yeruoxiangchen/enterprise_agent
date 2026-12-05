"""Local service desk. Models can prepare drafts; only the authenticated UI confirms."""
import json
import time
from .db import uid


def get_ticket(db, user, ticket_id):
    row = db.one('SELECT * FROM service_tickets WHERE id=? AND user_id=?', (ticket_id, user['id']))
    if not row:
        raise LookupError('工单不存在或不属于当前用户')
    return row


def check_draft_request(connection, user_id, run_id, *, active_only=False):
    run = connection.execute('SELECT status,cancel_requested FROM runs WHERE id=? AND user_id=?',
                             (run_id, user_id)).fetchone()
    if not run or run['cancel_requested'] or run['status'] == 'cancelled':
        raise ValueError('问答不存在或已取消')
    if active_only and run['status'] not in ('queued', 'running'):
        raise ValueError('问答已结束，无法补建草稿')
    if connection.execute("SELECT 1 FROM events WHERE run_id=? AND kind='incident_request'", (run_id,)).fetchone():
        raise ValueError('本次操作为只读排查，请另行确认办理工单')


def draft_ticket(db, user, run_id, title, description, *, verified_inputs=None):
    """Save one draft. Journaled writes must match the verified request exactly."""
    if not title.strip() or len(title) > 120 or not description.strip() or len(description) > 3000:
        raise ValueError('标题需1–120字，问题描述需1–3000字')
    title, description = title.strip(), description.strip()
    with db.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        lookup = 'SELECT * FROM service_tickets WHERE source_run=? AND user_id=?'
        owner = (run_id, user['id'])
        if verified_inputs is not None:
            row = c.execute(lookup, owner).fetchone()
            if row:
                if row['title'] != title or row['description'] != description:
                    raise ValueError('原任务已有不同内容的工单，草稿内容冲突')
                return dict(row)
        check_draft_request(c, user['id'], run_id, active_only=verified_inputs is not None)
        if verified_inputs is not None:
            attached = dict(c.execute('SELECT incident_id,digest FROM run_incidents WHERE run_id=?', (run_id,)))
            if attached != verified_inputs['attachments']:
                raise ValueError('原任务所附材料已变更')
            if any(verified_inputs['proofs'].get(ident) != digest for ident, digest in attached.items()):
                raise ValueError('原任务的附件缺少对应核验记录')
            for ident, digest in verified_inputs['proofs'].items():
                row = c.execute("SELECT json_extract(payload,'$.digest') FROM incident_evidence WHERE id=? AND user_id=?",
                                (ident, user['id'])).fetchone()
                if not row or row[0] != digest:
                    raise ValueError('已核验的故障材料已变更或不可访问')
        now = time.time()
        c.execute('INSERT INTO service_tickets VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source_run) DO NOTHING',
                  (uid(), user['id'], run_id, title, description, 'draft', '', 1, now, now))
        row = c.execute(lookup, owner).fetchone()
        if row is None:
            raise PermissionError('工单与任务账号不匹配')
        return dict(row)


def transition(db, user, ticket_id, action, version, note=''):
    with db.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT * FROM service_tickets WHERE id=?', (ticket_id,)).fetchone()
        if not row or (row['user_id'] != user['id'] and user['role'] != 'admin'):
            raise LookupError('工单不存在')
        allowed = {'submit': ('draft', 'submitted'), 'cancel': ('draft', 'cancelled')}
        if user['role'] == 'admin':
            allowed.update({'accept': ('submitted', 'processing'), 'resolve': ('processing', 'resolved')})
        if action not in allowed:
            raise PermissionError('无权进行该操作')
        before, after = allowed[action]
        if row['status'] == after and row['version'] == version + 1:
            return dict(row)  # Idempotent retry of the same confirmation.
        if row['status'] != before or row['version'] != version:
            raise ValueError('工单已更新，请刷新后操作')
        if action == 'submit':
            run = c.execute('SELECT status,cancel_requested,state FROM runs WHERE id=?', (row['source_run'],)).fetchone()
            partial_verified = False
            if run and run['status'] == 'partial_success':
                from .business_status import verified_partial_draft
                partial_verified = verified_partial_draft(run, row)
            if not run or run['cancel_requested'] or (run['status'] not in ('answered', 'clarify', 'insufficient') and not partial_verified):
                raise ValueError('原问答尚未正常完成，不能提交该草稿')
        c.execute('UPDATE service_tickets SET status=?,note=?,version=version+1,updated_at=? WHERE id=?',
                  (after, note[:2000], time.time(), ticket_id))
        c.execute('INSERT INTO ticket_events VALUES(?,?,?,?,?)', (uid(), ticket_id, user['id'],
                  json.dumps({'action': action, 'from': before, 'to': after}, ensure_ascii=False), time.time()))
        return dict(c.execute('SELECT * FROM service_tickets WHERE id=?', (ticket_id,)).fetchone())
