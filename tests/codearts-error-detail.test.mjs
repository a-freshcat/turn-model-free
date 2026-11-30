import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const bundle = readFileSync(new URL('../vendor/channel-pack/pack.js', import.meta.url), 'utf8');
const begin = bundle.indexOf('function codeartsUpstreamErrorDetail(');
const end = bundle.indexOf('function httpErrorCode(', begin);
assert.ok(begin >= 0 && end > begin);
const classify = runInNewContext(`${bundle.slice(begin, end)}\ncodeartsUpstreamErrorDetail`);

const privateText = 'fixture-private-value';
const body = (code, message) => JSON.stringify({error: {error_code: code, error_msg: message, trace_id: privateText}});
assert.equal(classify(body('TM.00000001', `网络繁忙，请稍后重试 ${privateText}`)), 'error_code=TM.00000001; reason=busy');
assert.equal(classify(body('APIGW.0301', 'permission denied; try again later')), 'error_code=APIGW.0301; reason=permission');
assert.equal(classify(body('ModelArts.4401', 'quota exceeded')), 'error_code=ModelArts.4401; reason=quota');
assert.equal(classify(body(privateText, privateText)), '');
assert.equal(classify(`arbitrary text ${privateText}`), '');
console.log('Vendored CodeArts classifier: five cases PASS');
