const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { runInNewContext } = require('node:vm');

// Фрагмент для Confluence остаётся автономным. Тест запускает его функции без загрузки вложения.
const html = readFileSync(join(__dirname, '..', 'viewer.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const entry = /  start\(\);\s*\}\(\)\);\s*$/;
assert.match(script, entry);
function api() {
  const context = { document: { getElementById() {} } };
  runInNewContext(script.replace(entry,
    '  globalThis.viewer={state,parseYaml,buildDocumentModel,yamlSelection,sliceYaml,csvData,csvValue,csvText}; }());'), context);
  return context.viewer;
}

const source = '\uFEFF' + `# первоначальный комментарий
asyncapi: '3.1.0'
info: {title: Spec, version: '1.0'}
channels: # порядок каналов задан в источнике
  first: {address: x.one, messages: {event: {$ref: '#/components/messages/M'}}, x-recipients: [R, S]}
  second: {address: x.two}
operations: {one: {channel: {$ref: '#/channels/first'}}, two: {channel: {$ref: '#/channels/second'}}}
components:
  messages:
    M:
      payload: {$ref: '#/components/schemas/A~1B'}
      examples: [{payload: {$ref: '#/business/example'}}]
  schemas:
    # описание используемой схемы
    'A/B':
      type: object
      required: [field]
      properties:
        field: {anyOf: [{$ref: '#/components/schemas/Enum'}, {type: 'null'}]}
        nums: {type: array, items: {type: [integer, 'null'], default: 9007199254740993}}
        default: {$ref: '#/components/schemas/A~1B'}
        literal: {type: object, default: {$ref: '#/business/instance'}, examples: [{$ref: '#/components/schemas/Unused'}]}
        text:
          type: string
          description: >-
            first
            line

            next
              indented
    Unused: {enum: [unused]}
    Enum: {type: string, enum: [A, B]}
  x-extension: {amount: 0.5000}
`.replaceAll('\n', '\r\n');

test('выборка сохраняет исходные фрагменты и только достижимые сообщения и типы', () => {
  const v=api(), layout=new WeakMap(), raw=v.parseYaml(source,layout), entry=v.buildDocumentModel(raw).byAddress.get('x.one');
  const result=v.sliceYaml(source,raw,layout,v.yamlSelection(raw,[entry]));
  const expected=source.replace('  second: {address: x.two}\r\n','')
    .replace(", two: {channel: {$ref: '#/channels/second'}}",'')
    .replace('    Unused: {enum: [unused]}\r\n','');
  assert.equal(result,expected);
  assert.deepEqual(Object.keys(v.parseYaml(result).components.schemas),['A/B','Enum']);
});

test('CSV содержит исходное объявление, точные числа и значения элементов массива', () => {
  const v=api(), s=v.state; s.source=source; s.layout=new WeakMap(); s.raw=v.parseYaml(source,s.layout);
  const rows=v.csvData([v.buildDocumentModel(s.raw).byAddress.get('x.one')],false);
  const field=rows.find(r=>r.row.path==='field'), item=rows.find(r=>r.row.path==='nums[]');
  assert.equal(v.csvValue(field,'type'),'');
  assert.equal(v.csvValue(field,'anyOf'),"[{$ref: '#/components/schemas/Enum'}, {type: 'null'}]");
  assert.equal(v.csvValue(field,'../../required'),'[field]');
  assert.equal(v.csvValue(rows.find(r=>r.row.path==='text'),'description'),'first line\nnext\n  indented');
  assert.equal(v.csvText([item],['channels.*.x-recipients','properties.*','type','default']),
    "\uFEFFchannels.*.x-recipients;properties.*;type;default\r\n[R, S];nums;[integer, 'null'];9007199254740993");
});

test('выборка примеров проекта повторно читается и сохраняет значения определений', () => {
  for (const name of ['asyncapi_example','kfk-test','kfk-unit']) {
    const text=readFileSync(join(__dirname,'..','..','examples',name+'.yaml'),'utf8');
    const v=api(), layout=new WeakMap(), raw=v.parseYaml(text,layout), model=v.buildDocumentModel(raw);
    const first=(model.topics.length?model.topics:model.standalone)[0];
    const part=v.parseYaml(v.sliceYaml(text,raw,layout,v.yamlSelection(raw,[first])));
    for (const [k,schema] of Object.entries(part.components.schemas)) assert.deepEqual(schema,raw.components.schemas[k]);
    if (first.kind==='topic') assert.deepEqual(part.channels[first.channelKey],raw.channels[first.channelKey]);
  }
});
