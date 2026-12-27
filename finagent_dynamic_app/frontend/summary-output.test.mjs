import assert from 'node:assert/strict';
import test from 'node:test';
import { committedReplyFallback } from './src/chat/summaryOutput.ts';

test('completed plan before final message retains the committed report', () => {
  const step = { status: 'completed', agent_reply: 'committed report', result_message_id: 'result' };
  const progress = { id: 'progress', message_type: 'progress', content: 'working' };
  assert.equal(committedReplyFallback(step, [progress]), 'committed report');
  const result = { id: 'result', message_type: 'action_response', content: 'committed report' };
  assert.equal(committedReplyFallback(step, [progress, result]), null);
  assert.equal(committedReplyFallback({ ...step, status: 'failed' }, [progress]), null);
  assert.equal(committedReplyFallback({ ...step, result_message_id: null }, [progress]), 'committed report');
});
