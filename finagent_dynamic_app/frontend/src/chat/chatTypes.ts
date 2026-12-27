import type { AgentMessage, Plan, TaskInjectionResponse } from '../lib/api';

export interface ChatRunResult {
  plan: Plan;
  messages: AgentMessage[];
}

export type ChatInjectionOutcome =
  | { status: 'confirmed'; message: string }
  | { status: 'rejected'; action: TaskInjectionResponse['action']; message: string }
  | { status: 'unconfirmed'; message: string };
