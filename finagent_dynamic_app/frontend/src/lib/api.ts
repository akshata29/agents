/**
 * API Client for Dynamic Planning Backend
 */

import axios, { type AxiosInstance } from 'axios';

const API_BASE_URL = import.meta.env.MODE === 'local-cli'
  ? ''
  : (import.meta.env.VITE_API_BASE_URL || '').replace(/\/$/, '');

function localSessionCapability(): string | null {
  if (import.meta.env.MODE !== 'local-cli') return null;
  const key = 'finagent-local-session';
  const fragment = new URLSearchParams(window.location.hash.slice(1));
  const supplied = fragment.get(key);
  if (supplied && /^[A-Za-z0-9_-]{43}$/.test(supplied)) {
    try { window.sessionStorage.setItem(key, supplied); } catch { /* Use this page's in-memory value. */ }
    fragment.delete(key);
    const remaining = fragment.toString();
    window.history.replaceState(window.history.state, '', `${window.location.pathname}${window.location.search}${remaining ? `#${remaining}` : ''}`);
    return supplied;
  }
  try { return window.sessionStorage.getItem(key); } catch { return null; }
}

export function apiErrorMessage(error: unknown, fallback: string): string {
  if (!axios.isAxiosError(error)) return fallback;
  const status = error.response?.status;
  if (status === 401) return 'Sign-in is required. Check your Entra login and API configuration.';
  if (status === 403) return 'Access was denied. Check your permissions and service network access.';
  if (status === 409) return 'The plan changed or the step was already decided. Refresh and review it again.';
  if (status === 502 || status === 503 || !error.response) {
    return 'The backend or a required service is unavailable. Check the local servers and service access.';
  }
  return fallback;
}

// ============= TypeScript Interfaces =============

export interface InputTask {
  description: string;
  ticker?: string;
  session_id?: string;
  scope?: string[];
  depth?: string;
}

export interface Step {
  id: string;
  order?: number;
  action: string;
  agent: string;
  status: 'planned' | 'awaiting_feedback' | 'approved' | 'rejected' | 'action_requested' | 'executing' | 'completed' | 'failed';
  revision: number;
  agent_reply?: string;
  result_message_id?: string | null;
  error_message?: string;
  human_feedback?: string;
  human_approval_status?: 'requested' | 'accepted' | 'rejected';
  updated_action?: string;
  timestamp: string;
  dependencies?: string[];  // List of step IDs this step depends on
  required_artifacts?: string[];  // Types of artifacts needed
  tools?: string[];  // Specific tools/functions to call
  parameters?: Record<string, unknown>;
  approval_hash: string;
  manually_injected?: boolean;  // True if added via task injection feature
}

export interface Plan {
  id: string;
  session_id: string;
  user_id: string;
  initial_goal: string;
  summary?: string;
  overall_status: 'in_progress' | 'completed' | 'failed' | 'cancelled';
  revision: number;
  human_clarification_request?: string;
  human_clarification_response?: string;
  total_steps: number;
  completed_steps: number;
  failed_steps: number;
  ticker?: string;
  scope?: string[];
  steps: Step[];
  steps_requiring_approval: number;
  plan_approval_hash: string;
  plan_approved: boolean;
  plan_approver?: string | null;
  timestamp: string;
}

export interface HumanFeedback {
  session_id: string;
  plan_id: string;
  step_id: string;
  approved: boolean;
  human_feedback?: string;
  updated_action?: string;
  approval_hash: string;
}

export interface AgentMessage {
  id: string;
  session_id: string;
  plan_id: string;
  step_id?: string;
  agent_name: string;
  source?: string;
  content: string;
  message_type: 'info' | 'action' | 'result' | 'error' | 'progress' | 'action_response';
  timestamp: string;
}

export interface ActionResponse {
  step_id: string;
  plan_id: string;
  session_id: string;
  success: boolean;
  result?: string | null;
  error?: string | null;
  metadata?: Record<string, unknown> | null;
}

export interface TaskListItem {
  id: string;
  session_id: string;
  initial_goal: string;
  overall_status: 'in_progress' | 'completed' | 'failed' | 'cancelled';
  total_steps: number;
  completed_steps: number;
  timestamp: string;
  ticker?: string;
}

export interface UserHistoryItem {
  ticker: any;
  session_id: string;
  plan_id: string;
  objective: string;
  status: 'in_progress' | 'completed' | 'failed' | 'cancelled';
  created_at: string;
  steps_count: number;
  user_id: string;
}

export interface TaskInjectionRequest {
  session_id: string;
  plan_id: string;
  task_request: string;
  objective: string;
  current_steps: Array<{
    id: string;
    order: number;
    action: string;
    agent: string;
    status: string;
  }>;
}

export interface TaskInjectionResponse {
  success: boolean;
  message: string;
  action: 'added' | 'duplicate' | 'unsupported' | 'clarification_needed' | 'error';
  inserted_at?: number;
  new_step_id?: string;
  new_step_ids?: string[];
  suggestions?: string[];
}

export interface ChatObjectiveRequest {
  objective: string;
  ticker?: string;
  scope?: string[];
}

export interface ChatObjectiveResponse {
  task_id: string;
  session_id: string;
  plan: Plan;
  web_pubsub_url?: string;
  web_pubsub_group?: string;
}

export interface ChatStepPatch {
  id: string;
  action?: string;
  human_feedback?: string;
}

export interface ChatConfirmRequest {
  task_id: string;
  session_id?: string;
  action: 'continue' | 'modify';
  steps?: ChatStepPatch[];
  approved_step_ids?: string[];
  approve_all_steps?: boolean;
  approval_hashes?: Record<string, string>;
  plan_approval_hash?: string;
}

export interface ChatConfirmResponse {
  task_id: string;
  session_id: string;
  plan: Plan;
}

export interface ChatCancelRequest {
  task_id: string;
  session_id?: string;
}

export interface ChatStatusResponse {
  task_id: string;
  session_id: string;
  plan: Plan;
  messages: AgentMessage[];
  updated_at: string;
}

export interface ChatFeatureConfig {
  enabled: boolean;
}

export interface CurrentUser {
  display_name: string | null;
  identity_assurance: string;
}

export interface IQProviderStatus {
  state: 'disabled' | 'blocked' | 'unavailable' | 'configured_not_verified';
  missing: string[];
  live_verified: boolean;
}

export type IQStatus = Record<
  'foundry_iq' | 'web_iq' | 'work_iq' | 'work_iq_retrieval' | 'm365_copilot_retrieval' | 'fabric_iq', IQProviderStatus
>;

export interface IQCitation {
  source_uri: string;
  source_title: string | null;
  provider: string;
  backend: string;
  data_boundary: string;
  acl_mode: string;
  retrieved_at: string;
  is_fallback: boolean;
}

export interface IQResearchResult {
  provider: string;
  backend: string;
  degraded: boolean;
  items: Array<{ text: string; source: IQCitation }>;
  warnings: string[];
}

export interface IQResearchRequest {
  provider: 'foundry_iq' | 'web_iq' | 'work_iq' | 'fabric_iq';
  ticker?: string;
  topic?: 'risk_factors' | 'business_overview' | 'recent_news';
  work_path?: string;
  work_url?: string;
  work_mode?: 'file' | 'retrieval_preview' | 'copilot_retrieval';
  iq_question?: string;
}

export interface IQEvaluationStatus {
  sdk_installed: boolean;
  sdk_version: string | null;
  selector: string;
  metadata_diagnostics: string;
  golden_dataset: string;
  model_quality: string;
  acceptance: string;
}

// ============= API Client =============

class APIClient {
  private baseURL: string;
  private http: AxiosInstance;

  constructor(baseURL: string) {
    this.baseURL = baseURL;
    this.http = axios.create();
    if (import.meta.env.MODE === 'local-cli') {
      this.http.defaults.headers.common['X-Finagent-Local-Client'] = '1';
      const session = localSessionCapability();
      if (session) this.http.defaults.headers.common['X-Finagent-Local-Session'] = session;
    }
  }

  async createPlan(inputTask: InputTask): Promise<Plan> {
    const response = await this.http.post<Plan>(
      `${this.baseURL}/api/input_task`,
      inputTask
    );
    return response.data;
  }

  async getPlan(sessionId: string, planId: string): Promise<Plan> {
    const response = await this.http.get<Plan>(
      `${this.baseURL}/api/plans/${sessionId}/${planId}`
    );
    return response.data;
  }

  async listPlans(sessionId: string): Promise<Plan[]> {
    const response = await this.http.get<Plan[]>(
      `${this.baseURL}/api/plans/${sessionId}`
    );
    return response.data;
  }

  async getAllTasks(): Promise<TaskListItem[]> {
    const response = await this.http.get<TaskListItem[]>(
      `${this.baseURL}/api/tasks`
    );
    return response.data;
  }

  async getUserHistory(limit: number = 20): Promise<UserHistoryItem[]> {
    const response = await this.http.get<UserHistoryItem[]>(
      `${this.baseURL}/api/history?limit=${limit}`
    );
    return response.data;
  }

  async deleteSession(sessionId: string): Promise<{ message: string }> {
    const response = await this.http.delete<{ message: string }>(
      `${this.baseURL}/api/sessions/${sessionId}`
    );
    return response.data;
  }

  async approveStep(feedback: HumanFeedback): Promise<ActionResponse> {
    const response = await this.http.post<ActionResponse>(
      `${this.baseURL}/api/approve_step`,
      feedback
    );
    return response.data;
  }

  async approvePlan(feedback: {
    session_id: string; plan_id: string; approved: boolean; approval_hash: string;
  }): Promise<Plan> {
    const response = await this.http.post<Plan>(`${this.baseURL}/api/approve_plan`, feedback);
    return response.data;
  }

  async approveSteps(feedbacks: HumanFeedback[]): Promise<ActionResponse[]> {
    const response = await this.http.post<ActionResponse[]>(
      `${this.baseURL}/api/approve_steps`,
      feedbacks
    );
    return response.data;
  }

  async getSteps(sessionId: string, planId: string): Promise<Step[]> {
    const response = await this.http.get<Step[]>(
      `${this.baseURL}/api/steps/${sessionId}/${planId}`
    );
    return response.data;
  }

  async getMessages(sessionId: string): Promise<AgentMessage[]> {
    const response = await this.http.get<AgentMessage[]>(
      `${this.baseURL}/api/messages/${sessionId}`
    );
    return response.data;
  }

  async getMessagesByPlan(sessionId: string, planId: string): Promise<AgentMessage[]> {
    const response = await this.http.get<AgentMessage[]>(
      `${this.baseURL}/api/messages/${sessionId}?plan_id=${planId}`
    );
    return response.data;
  }

  async healthCheck(): Promise<{ status: string; service: string }> {
    const response = await this.http.get(`${this.baseURL}/health`);
    return response.data;
  }

  async currentUser(): Promise<CurrentUser> {
    const response = await this.http.get<CurrentUser>(`${this.baseURL}/api/auth/me`);
    return response.data;
  }

  async iqStatus(): Promise<IQStatus> {
    const response = await this.http.get<IQStatus>(`${this.baseURL}/api/iq/status`);
    return response.data;
  }

  async iqResearch(request: IQResearchRequest): Promise<IQResearchResult> {
    const response = await this.http.post<IQResearchResult>(`${this.baseURL}/api/iq/research`, request);
    return response.data;
  }

  async iqEvaluationStatus(): Promise<IQEvaluationStatus> {
    const response = await this.http.get<IQEvaluationStatus>(`${this.baseURL}/api/iq/evaluation/status`);
    return response.data;
  }

  async injectTask(request: TaskInjectionRequest): Promise<TaskInjectionResponse> {
    const response = await this.http.post<TaskInjectionResponse>(
      `${this.baseURL}/api/inject_task`,
      request
    );
    return response.data;
  }

  async createChatObjective(payload: ChatObjectiveRequest): Promise<ChatObjectiveResponse> {
    const response = await this.http.post<ChatObjectiveResponse>(
      `${this.baseURL}/api/chat/objective`,
      payload
    );
    return response.data;
  }

  async confirmChatPlan(payload: ChatConfirmRequest): Promise<ChatConfirmResponse> {
    const response = await this.http.post<ChatConfirmResponse>(
      `${this.baseURL}/api/chat/confirm`,
      payload
    );
    return response.data;
  }

  async cancelChatRun(payload: ChatCancelRequest): Promise<{ message: string }> {
    const response = await this.http.post<{ message: string }>(
      `${this.baseURL}/api/chat/cancel`,
      payload
    );
    return response.data;
  }

  async getChatStatus(taskId: string, sessionId?: string): Promise<ChatStatusResponse> {
    const url = new URL(`${this.baseURL}/api/chat/status`, window.location.origin);
    url.searchParams.set('taskId', taskId);
    if (sessionId) {
      url.searchParams.set('sessionId', sessionId);
    }
    const response = await this.http.get<ChatStatusResponse>(url.toString());
    return response.data;
  }

  async getChatConfig(): Promise<ChatFeatureConfig> {
    const response = await this.http.get<ChatFeatureConfig>(
      `${this.baseURL}/api/chat/config`
    );
    return response.data;
  }
}

export const apiClient = new APIClient(API_BASE_URL);
