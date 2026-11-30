"""Compare fresh Opus requests with synthetic DSH-size instructions and tools."""

import argparse
import json
import sys
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.vendor'))

import httpx

MODEL = 'antigravity/claude-opus-5-5-low'
SYSTEM_LINE = (
    'Workspace section {:03d}. Review fictional project records in order. '
    'Preserve the spelling of document titles and report only requested information. '
    'Acknowledge a simple check with OK. Do not run tools unless asked.\n'
)
SYSTEM = ''.join(SYSTEM_LINE.format(i) for i in range(200))[:31535]
SYSTEM_SECTIONS = {
    'workspace-rules': (
        '# AGENTS.md\nKeep changes scoped to the fictional library task. '
        'Read the relevant source before editing. Use existing helpers.'
    ),
    'runtime-context': (
        '<environment_context>\n'
        'cwd: C:/fictional/library\nshell: powershell\n'
        'filesystem: workspace-write\nnetwork: restricted\n</environment_context>'
    ),
    'skill-catalog': (
        '## Available skills\n'
        '- catalog-audit: Check fictional shelf records for duplicate entries.\n'
        '- receipt-layout: Format fictional lending receipts.'
    ),
}
TOOLS = [
    {'type': 'function', 'function': {
        'name': f'fixture_lookup_{i:02d}',
        'description': 'Read one record from a fictional inventory shelf.',
        'parameters': {'type': 'object', 'properties': {
            'record_id': {'type': 'string'}, 'limit': {'type': 'integer'},
        }, 'required': ['record_id']},
    }}
    for i in range(68)
]


def structured_tools():
    """Match observed schema features using fictional names and values."""
    tools = deepcopy(TOOLS)
    for index, tool in enumerate(tools):
        schema = tool['function']['parameters']
        props = schema['properties']
        if index < 25:
            props['shelf'] = {'type': 'string', 'enum': ['east', 'west']}
        if index < 2:
            props['record_id']['pattern'] = '^[A-Z][0-9]{3}$'
        if index < 32:
            schema['additionalProperties'] = False
        if index < 8:
            props['tags'] = {'type': 'array', 'items': {'type': 'string'}}
    return tools


def probe(client, label, *, system=None, tools=None, max_tokens=1024):
    messages = [{'role': 'user', 'content': '回复OK即可'}]
    if system:
        messages.insert(0, {'role': 'system', 'content': system})
    payload = {'model': MODEL, 'messages': messages, 'stream': True,
               'stream_options': {'include_usage': True}, 'max_tokens': max_tokens}
    if tools:
        payload['tools'] = tools

    with client.stream('POST', '/v1/chat/completions', json=payload) as response:
        result = {'case': label, 'http': response.status_code,
                  'request_id': response.headers.get('x-request-id')}
        if not response.is_success:
            response.read()
            try:
                result['error'] = response.json().get('error', {}).get('code')
            except (ValueError, AttributeError):
                result['error'] = 'non_json_error'
            return result
        answer, stops, done = [], [], False
        for line in response.iter_lines():
            if line == 'data: [DONE]':
                done = True
            elif line.startswith('data: {'):
                event = json.loads(line[6:])
                if event.get('error'):
                    result['error'] = event['error'].get('code')
                if event.get('usage'):
                    result['input_tokens'] = event['usage'].get('prompt_tokens')
                for choice in event.get('choices', []):
                    answer.append(choice.get('delta', {}).get('content') or '')
                    if choice.get('finish_reason'):
                        stops.append(choice['finish_reason'])
        result.update(ok=''.join(answer).strip().lower() == 'ok', finish=stops, done=done)
        return result


def main():
    combined_sections = '\n\n'.join(SYSTEM_SECTIONS.values())
    schema_tools = structured_tools()
    cases = {
        'baseline': (None, None),
        **{name: (prompt, None) for name, prompt in SYSTEM_SECTIONS.items()},
        'tools': (None, TOOLS),
        'sections+tools': (combined_sections, TOOLS),
        'sections': (combined_sections, None),
        'system': (SYSTEM, None),
        'system+tools': (SYSTEM, TOOLS),
        'structured-tools': (None, schema_tools),
        'sections+structured-tools': (combined_sections, schema_tools),
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=cases, action='append',
                        help='Run only the selected cases after the baseline.')
    args = parser.parse_args()
    labels = dict.fromkeys(['baseline', *(args.case or cases)])
    key = (ROOT / '.gateway-api-key').read_text(encoding='utf-8-sig').strip()
    with httpx.Client(base_url='http://127.0.0.1:8199', trust_env=False, timeout=30,
                      headers={'Authorization': 'Bearer ' + key}) as client:
        for label in labels:
            system, tools = cases[label]
            try:
                result = probe(client, label, system=system, tools=tools)
            except httpx.HTTPError as exc:
                print(json.dumps({'case': label, 'transport': type(exc).__name__}), flush=True)
                return 1
            print(json.dumps(result), flush=True)
            if result['http'] == 429 or result['http'] >= 500:
                return 1
            if label == 'baseline' and not (result.get('ok') and result.get('done')
                                            and result.get('finish') == ['stop']):
                return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
