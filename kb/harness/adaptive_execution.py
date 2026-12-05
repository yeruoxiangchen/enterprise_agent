"""Cost-sensitive execution for the authenticated service desk.

Narrow standalone requests may finish from a real ticket receipt. Other work
stays in the native graph, which can expose a direct evidence read or suspend
an unproductive search within the current subtask.
"""

import json
import re
import uuid

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


# The application generates 32-character UUID hex ticket IDs. Match the full
# standalone request, or the explicit first read in an ordered request.
_ID = r'(?P<ticket>[a-fA-F0-9]{32})'
_VERB = r'(?:(?:请问|请|麻烦|帮我|请帮我|麻烦帮我)?(?:先)?(?:查看|查下|查询|查一下|看一下|看看|查)?)'
_STATUS = r'(?:当前|现在|目前|最新)?(?:的)?(?:处理)?(?:状态|进度)'
_TICKET = r'(?:我的)?(?:这张)?工单(?:号|编号)?[：:#]?'
_STATUS_REQUESTS = [
    re.compile(_VERB + _TICKET + _ID + r'(?:的)?' + _STATUS + r'(?:是什么|如何|怎样|怎么样|到哪了)?'),
    re.compile(_VERB + _TICKET + _ID + r'(?:现在|目前)?(?:到哪一步了|处理到哪一步了|处理得怎么样了)'),
    re.compile(_VERB + _TICKET + _STATUS + r'[：:#]?' + _ID),
]
_UNBOUND_ACTION = re.compile(
    r'(?:请|帮我|请帮我|麻烦|麻烦帮我)?(?:处理|办理)(?:一下)?'
    r'(?:(?:一下)?这些|这批|这几个)?(?:逾期(?:的)?)?(?:工单)?(?:吧)?'
)
_ORDERED = re.compile(r'((?:请问|请帮我|麻烦帮我|帮我|麻烦|请)?先[^，,；;。]+?)[，,；;]?(?:然后|接着|再)(.+)')
_STATUS_LABELS = {
    'draft': '待确认',
    'submitted': '已提交',
    'processing': '处理中',
    'resolved': '已解决',
    'cancelled': '已取消',
}


def _status_ticket(text):
    for expression in _STATUS_REQUESTS:
        match = expression.fullmatch(text)
        if match:
            return match['ticket'].lower()
    return None


def select_route(question, fresh, requires_evidence, has_attachment=False):
    if fresh and not has_attachment:
        text = re.sub(r'\s+', '', question).rstrip('。？！?!')
        steps = _ORDERED.fullmatch(text)
        if steps and not re.search(r'别查|不查|不要|不用|取消|算了|如果', steps[2]):
            ticket = _status_ticket(steps[1])
            if ticket:
                return 'ticket_then_plan', ticket
        if not requires_evidence:
            ticket = _status_ticket(text)
            if ticket:
                return 'ticket_status', ticket
            if _UNBOUND_ACTION.fullmatch(text):
                return 'clarify_action', None
    return ('evidence' if requires_evidence else 'native'), None


def search_stalled(messages, records, request_id):
    """Two successive observations added no new source to this subtask.

    Use journaled business results, not a model's statements about progress.
    A fresh human objective or a new business observation restarts the window.
    """
    read_tools = {'search_documents', 'read_incident', 'get_my_ticket', 'list_my_tickets'}
    observations = {
        r['id']: r
        for r in records
        if r['request_id'] == request_id and r['status'] == 'observed' and r['name'] in read_tools
    }
    counted = set()
    other_observations = set()
    seen = set()
    misses = 0
    for message in messages:
        if isinstance(message, HumanMessage) and message.name != 'application_validation':
            seen.clear()
            counted.clear()
            other_observations.clear()
            misses = 0
        elif isinstance(message, ToolMessage) and message.name in read_tools:
            try:
                payload = json.loads(message.content) if isinstance(message.content, str) else {}
            except ValueError:
                continue
            record = observations.get(payload.get('evidence_id')) if isinstance(payload, dict) else None
            if not record or record['name'] != message.name or record['id'] in counted:
                continue
            counted.add(record['id'])
            if message.name != 'search_documents':
                observation = (message.name, json.dumps(record['result'], sort_keys=True))
                if observation not in other_observations:
                    misses = 0
                    other_observations.add(observation)
                continue
            evidence = {(e['id'], e['text']) for e in record['result'].get('evidence', [])}
            misses = 0 if evidence - seen else misses + 1
            seen.update(evidence)
    return misses >= 2


class AdaptiveExecution:
    def __init__(self, port):
        self.port = port
        self.route = 'native'
        self.ticket_id = None
        self.status = None

    def begin(self, question, fresh):
        if fresh:
            previous = self.port.db.one(
                'SELECT 1 FROM runs WHERE user_id=? AND id<>? AND conversation_id='
                '(SELECT conversation_id FROM runs WHERE id=?) LIMIT 1',
                (self.port.user['id'], self.port.run_id, self.port.run_id),
            )
            fresh = previous is None
        evidence = bool(self.port.knowledge_grounded or self.port.attachments)
        self.route, self.ticket_id = select_route(question, fresh, evidence, bool(self.port.attachments))
        self.status = None

    def direct_response(self, messages):
        if self.route == 'clarify_action':
            self.status = 'clarify'
            return ModelResponse(
                result=[
                    AIMessage(
                        content='请说明要处理哪件事，以及希望我完成什么操作。若涉及已有工单，请提供工单号。'
                    )
                ]
            )
        if self.route not in ('ticket_status', 'ticket_then_plan'):
            return None
        last = messages[-1]
        if isinstance(last, HumanMessage) and (self.route == 'ticket_status' or last.name is None):
            # Normal upstream ToolNode/middleware executes and journals this
            # call. Both the user request and observation enter the checkpoint.
            call = {
                'name': 'get_my_ticket',
                'args': {'ticket_id': self.ticket_id},
                'id': 'status_' + uuid.uuid4().hex,
                'type': 'tool_call',
            }
            return ModelResponse(result=[AIMessage(content='', tool_calls=[call])])
        if self.route == 'ticket_then_plan':
            return None
        if not isinstance(last, ToolMessage) or last.name != 'get_my_ticket':
            return None
        data = json.loads(last.content)
        state, message = self.ticket_fact(data['status'], data.get('value', {}))
        self.status = 'answered' if state else 'insufficient'
        return ModelResponse(result=[AIMessage(content=message)])

    def ticket_fact(self, receipt_status, value):
        if receipt_status == 'observed':
            view = self.port.progress_snapshot({})
            row = next((r for r in view['current_ticket_states'] if r['id'] == self.ticket_id), None)
            if row and row['status'] in _STATUS_LABELS:
                state = row['status']
                return state, f'工单 {self.ticket_id} 当前状态为{_STATUS_LABELS[state]}。'
        if value.get('error') in ('ConnectionError', 'TimeoutError'):
            return None, '工单服务暂时未能返回当前状态，请稍后重试。'
        return None, '当前无法读取这张工单，请核对编号和访问权限。'

    def compose_answer(self, answer, records):
        """Deliver the verified first subgoal alongside the planner's remaining work."""
        gap = '当前可访问的知识库未检索到可引用的依据。请补充相关制度、文档或更具体的关键词。'
        if self.evidence_gap(records):
            self.status = 'insufficient'
            return gap
        if self.route != 'ticket_then_plan':
            return answer
        current = [r for r in records if r['request_id'] == self.port.run_id]
        reads = [
            r
            for r in current
            if r['name'] == 'get_my_ticket' and r['arguments'].get('ticket_id') == self.ticket_id
        ]
        if not reads:
            return answer
        state, fact = self.ticket_fact(reads[-1]['status'], reads[-1]['result'])
        # An existing delivery checkpoint can be reopened after the ticket has
        # changed. Preserve the remaining work and replace our own first field.
        first, separator, rest = answer.partition('\n\n')
        generated = {f'工单 {self.ticket_id} 当前状态为{label}。' for label in _STATUS_LABELS.values()}
        generated.update(
            ('当前无法读取这张工单，请核对编号和访问权限。', '工单服务暂时未能返回当前状态，请稍后重试。')
        )
        if separator and first in generated:
            answer = rest
        remainder = [r for r in current if r not in reads]
        if self.evidence_gap(remainder):
            self.status = 'partial_success' if state else 'insufficient'
            return fact + '\n\n' + gap
        if not state:
            self.status = (
                'partial_success'
                if any(r['status'] in ('observed', 'committed') for r in remainder)
                else 'insufficient'
            )
        return fact + '\n\n' + answer.strip()

    def allow_root_search(self):
        return self.route in ('native', 'evidence', 'ticket_then_plan') and not self.port.attachments

    def evidence_gap(self, records):
        if not self.port.knowledge_grounded or self.port.attachments:
            return False
        current = [r for r in records if r['request_id'] == self.port.run_id]
        return bool(current) and all(
            r['name'] == 'search_documents' and r['status'] == 'observed' and not r['result'].get('evidence')
            for r in current
        )

    def model_request(self, request, engine, is_root):
        search = 'search_documents'
        if not any(getattr(t, 'name', '') == search for t in request.tools):
            return request
        expose = not is_root or self.allow_root_search()
        guidance = ''
        if expose and search_stalled(request.messages, engine.journal.records(), engine.request_id):
            expose = False
            guidance = (
                '连续两次检索没有获得新证据。基于已核实的资料回答能回答的部分，'
                '说明缺失依据并请用户补充资料，或用其他授权工具完成剩余目标。'
            )
            engine.emit(
                'adaptive_search_paused',
                {'request_id': engine.request_id, 'scope': 'root' if is_root else 'specialist'},
            )
        elif expose and is_root:
            guidance = (
                '当前可直接调用 search_documents。简单的制度或文档查询可在主管处检索并按原文引用作答。'
                '需要核验多项事实或执行业务时仍可委派专业 Agent。'
            )
        if is_root and self.route == 'ticket_then_plan':
            guidance += (
                '\n工单状态由应用按数据库回执单独展示。继续完成原请求中余下的工作，'
                '最终答复写明其余结论及依据，无需复述工单状态。'
            )
        if not expose:
            request = request.override(tools=[t for t in request.tools if getattr(t, 'name', '') != search])
        if guidance:
            current = request.system_message.content if request.system_message else ''
            content = (
                current + '\n' + guidance
                if isinstance(current, str)
                else [*current, {'type': 'text', 'text': guidance}]
            )
            request = request.override(system_message=SystemMessage(content=content))
        return request
