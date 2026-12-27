import type { AgentMessage, Step } from '../lib/api';

/** A completed persisted step is authoritative even if its message is still in flight. */
export function committedReplyFallback(step: Step, messages: AgentMessage[]): string | null {
  if (step.status !== 'completed' || !step.agent_reply) return null;
  const displayed = messages.some(message =>
    message.message_type === 'action_response' &&
    (step.result_message_id ? message.id === step.result_message_id : message.content === step.agent_reply),
  );
  return displayed ? null : step.agent_reply;
}
