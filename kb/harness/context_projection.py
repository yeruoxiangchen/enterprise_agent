"""Build a per-call context view without editing the DeepAgents checkpoint."""
from __future__ import annotations

import json

from langchain_core.messages import HumanMessage, ToolMessage

from .delegation import PREFIX
from .journal import canonical
from .ports import DOCUMENT_READS, SAVED_DOCUMENT_TOOL


CONTEXT_MODES = ('full', 'compact', 'role_scoped')


def customer_message_id(request_id):
    return f'customer-request:{request_id}'


def _evidence_reference(tool, value):
    if not isinstance(value, dict):
        return value
    if tool in DOCUMENT_READS and value.get('evidence'):
        return {'document_sources': [row['source'] for row in value['evidence']],
                'read_with': SAVED_DOCUMENT_TOOL, 'warnings': value.get('warnings', [])}
    if tool == 'read_incident' and value.get('id') and value.get('digest') and 'lines' in value:
        facts = {key: value[key] for key in ('id', 'kind', 'filename', 'digest', 'employee_corrections')
                 if key in value}
        fields = value.get('fields', [])
        facts.update(fields=[{key: field[key] for key in ('kind', 'value', 'source_line', 'confidence')
                              if key in field} for field in fields[:16]],
                     fields_truncated=len(fields) > 16, read_with='read_incident')
        return facts
    return value


def _project_receipts(messages, snapshot, observations, request_id, role):
    def compact_value(tool, owner, value):
        if owner == request_id and role != 'service' and not (role == 'supervisor' and tool == 'read_incident'):
            return value
        return _evidence_reference(tool, value)

    visible = {}
    compacted_messages = 0
    for index, message in enumerate(messages):
        if not isinstance(message, ToolMessage) or not isinstance(message.content, str):
            continue
        try:
            result = json.loads(message.content)
        except ValueError:
            continue
        if not isinstance(result, dict) or result.get('status') != 'observed' or 'value' not in result:
            continue
        ident = result.get('evidence_id')
        if not isinstance(ident, str) or ident not in observations:
            continue
        owner, tool = observations[ident]
        if message.name != tool:
            continue
        value = result['value']
        visible[ident] = (message.tool_call_id, value)
        short = compact_value(tool, owner, value)
        if short is not value:
            messages[index] = message.model_copy(update={'content': canonical({**result, 'value': short})})
            compacted_messages += 1

    projected = []
    deduplicated_receipts = compacted_receipts = 0
    for receipt in snapshot['recent_observations']:
        ident = receipt['evidence_id']
        if receipt['status'] != 'observed' or ident not in observations:
            projected.append(receipt)
            continue
        value = receipt['value']
        if ident in visible and value == visible[ident][1]:
            reference = {key: item for key, item in receipt.items() if key != 'value'}
            projected.append({**reference, 'value_in_tool_result': visible[ident][0]})
            deduplicated_receipts += 1
            continue
        owner, tool = observations[ident]
        short = compact_value(tool, owner, value)
        projected.append(receipt if short is value else {**receipt, 'value': short})
        compacted_receipts += short is not value
    return {**snapshot, 'recent_observations': projected}, {
        'tool_results_compacted': compacted_messages, 'receipts_compacted': compacted_receipts,
        'receipt_duplicates_removed': deduplicated_receipts,
    }


def _project_handoff(messages, originals, contract, request_id):
    current = next((row for row in originals if row['request_id'] == request_id), None)
    moved_current = False
    if current and contract and 'authoritative_customer_requests' in contract:
        # Match the actual envelope inserted at the native task boundary. The
        # surrounding upstream fork preamble carries the specialist instructions.
        envelope = PREFIX + canonical(contract)
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if (isinstance(message, HumanMessage) and isinstance(message.content, str)
                    and message.content.endswith(envelope) and message.id != customer_message_id(request_id)):
                handoff = {'current_user_request': current,
                           'supervisor_proposed_objective': contract['objective'],
                           'allowed_write_tools': contract['allowed_write_tools']}
                replacement = ('Delegated task. Follow the original user wording and prior user corrections. '
                               'Check conditions before acting. The supervisor proposal scopes the subtask '
                               'and the tool allowlist only limits capability.\n' + json.dumps(handoff, ensure_ascii=False))
                messages[index] = message.model_copy(update={'content': message.content[:-len(envelope)] + replacement})
                moved_current = True
                break

    visible = {message.id: (index, message) for index, message in enumerate(messages)
               if isinstance(message, HumanMessage)}
    missing = []
    for row in originals:
        ident = row['request_id']
        saved = visible.get(customer_message_id(ident))
        if saved is None or saved[1].content != row['text']:
            if ident != request_id or not moved_current:
                missing.append(row)
        elif ident == request_id and moved_current:
            index, message = saved
            messages[index] = message.model_copy(update={
                'content': 'The current user message is quoted in the delegated task below.'})
    return missing, moved_current


def project_context(messages, context, *, mode, role, request_id, observations, contract):
    messages = list(messages)
    context = dict(context)
    snapshot, stats = _project_receipts(messages, context['actual_business_receipts'], observations,
                                       request_id, role if mode == 'role_scoped' else None)
    context['actual_business_receipts'] = snapshot
    if mode == 'role_scoped':
        originals = ((contract or {}).get('authoritative_customer_requests')
                     or context['quoted_customer_messages'])
        missing, moved_current = _project_handoff(messages, originals, contract, request_id)
        context['quoted_customer_messages'] = missing
        stats.update(user_quote_duplicates_removed=len(originals) - len(missing),
                     current_user_in_handoff=moved_current)
        application = context.get('authenticated_application_context')
        if application and role != 'supervisor':
            unused = {'intent_routing', 'intent_agent_mapping'}
            if role == 'service':
                unused.update(('accessible_base_ids', 'required_evidence', 'incident_intent'))
            context['authenticated_application_context'] = {k: v for k, v in application.items() if k not in unused}
    return messages, context, stats
