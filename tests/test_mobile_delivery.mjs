import test from 'node:test';
import assert from 'node:assert/strict';
import { createCaptureStore } from '../web/mobile.js';

test('手机纯文字题只提交一次，刷新历史失败也不重复发送或遗留上次备注', async () => {
  const deliveries = [];
  const store = createCaptureStore({ transport: {
    async submit(payload) { deliveries.push(payload); return { count: 1 }; },
    async list() { throw new Error('offline after submission'); },
  }});
  store.state.paired = true;
  store.state.sourceType = 'screenshot';
  store.setRawText('   ');
  assert.equal(store.canSubmit(), false);
  store.setRawText('已知 x + 1 = 3，求 x');
  store.setNote('从电子试卷复制');
  assert.equal(store.canSubmit(), true);
  assert.equal((await store.submit()).ok, true);
  const [item] = deliveries[0].items;
  assert.equal(item.source_type, 'screenshot');
  assert.deepEqual(item.images, []);
  assert.equal(item.raw_text, '已知 x + 1 = 3，求 x');
  assert.equal(store.state.note, '');
  assert.equal(store.canSubmit(), false);
  assert.equal((await store.retry()).ok, false);
  assert.equal(deliveries.length, 1);
});
