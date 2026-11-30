"""Classify the eight CodeArts fixtures using the final policy."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plugin_gateway import plugin_rejection


cases = (
    ('error_code=TM.00000001; error_msg=网络繁忙，请稍后重试', 'upstream_transient'),
    ('error_code=APIGW.0301; error_msg=Incorrect IAM authentication information', 'upstream_forbidden'),
    ('error_msg=not authorized to access this model', 'upstream_forbidden'),
    ('error_msg=permission denied; try again later', 'upstream_forbidden'),
    ('error_code=ModelArts.4401; error_msg=The quota has been used up', 'upstream_quota_exhausted'),
    ('', 'upstream_forbidden'),
    ('error_msg=service temporarily unavailable', 'upstream_transient'),
    ('error_msg=please try again later', 'upstream_transient'),
)

for index, (fixture, expected) in enumerate(cases, 1):
    message = 'codearts: model request failed with HTTP 403'
    if fixture:
        message += f' ({fixture})'
    result = plugin_rejection('codearts', json.dumps({'error': {'message': message}}).encode(), 403)
    assert result is not None and result.code == expected
    assert result.protection_reason == ('http_5xx_transient' if expected == 'upstream_transient' else 'codearts_http_403')
    print(f'{index}/8 {expected} PASS')

secret = 'private-fixture-string'
message = ('codearts: model request failed with HTTP 403 '
           f'(error_code=TM.00000001; error_msg=网络繁忙，请稍后重试; echoed={secret})')
result = plugin_rejection('codearts', json.dumps({'error': {'message': message}}).encode(), 403)
assert result.detail == 'TM.00000001' and secret not in json.dumps(result.payload())
print('Allowlisted detail only: privacy check PASS')
