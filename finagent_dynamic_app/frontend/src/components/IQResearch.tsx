import { useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import axios from 'axios';
import { apiClient, apiErrorMessage, type IQResearchRequest, type IQStatus } from '../lib/api';
import { CitationList } from './CitationList';

const names: Record<keyof IQStatus, string> = {
  foundry_iq: 'Foundry IQ',
  web_iq: 'Web IQ',
  work_iq: 'Work IQ selected-file read',
  work_iq_retrieval: 'Work IQ retrieval (preview)',
  m365_copilot_retrieval: 'Microsoft 365 Copilot Retrieval',
  fabric_iq: 'Fabric IQ',
};

export function IQResearch() {
  const [provider, setProvider] = useState<IQResearchRequest['provider']>('foundry_iq');
  const [ticker, setTicker] = useState('');
  const [topic, setTopic] = useState<NonNullable<IQResearchRequest['topic']>>('risk_factors');
  const [workPath, setWorkPath] = useState('');
  const [workUrl, setWorkUrl] = useState('');
  const [workMode, setWorkMode] = useState<'file' | 'retrieval_preview' | 'copilot_retrieval'>('file');
  const [question, setQuestion] = useState('');
  const isPublic = provider === 'foundry_iq' || provider === 'web_iq';
  const status = useQuery({ queryKey: ['iq-status'], queryFn: () => apiClient.iqStatus(), retry: false });
  const evaluation = useQuery({
    queryKey: ['iq-evaluation-status'],
    queryFn: () => apiClient.iqEvaluationStatus(),
    retry: false,
  });
  const research = useMutation({ mutationFn: (request: IQResearchRequest) => apiClient.iqResearch(request) });
  const current = status.data?.[provider === 'work_iq' && workMode === 'retrieval_preview'
    ? 'work_iq_retrieval'
    : provider === 'work_iq' && workMode === 'copilot_retrieval' ? 'm365_copilot_retrieval' : provider];
  const detail = axios.isAxiosError(research.error) && typeof research.error.response?.data?.detail === 'string'
    ? research.error.response.data.detail
    : apiErrorMessage(research.error, 'The IQ request could not be completed.');

  return (
    <section className="mx-auto max-w-4xl space-y-6">
      <header>
        <h2 className="text-xl font-semibold text-white">IQ research sources</h2>
        <p className="mt-1 text-sm text-slate-300">
          Query approved research sources. Configuration is not proof of live access or quality acceptance.
        </p>
      </header>
      {status.isLoading && <p role="status">Checking configuration…</p>}
      {status.isError && <p role="alert">{apiErrorMessage(status.error, 'IQ status is unavailable.')}</p>}
      {status.data && (
        <ul className="grid gap-3 md:grid-cols-2" aria-label="IQ provider status">
          {(Object.keys(names) as Array<keyof IQStatus>).map((name) => {
            const item = status.data[name];
            return (
              <li key={name} className="rounded border border-slate-700 bg-slate-800 p-3 text-sm">
                <strong>{names[name]}</strong> — {item.state.replace(/_/g, ' ')}
                {item.missing.length > 0 && (
                  <ul className="mt-2 list-inside list-disc text-slate-300">
                    {item.missing.map((missing) => <li key={missing}>{missing}</li>)}
                  </ul>
                )}
              </li>
            );
          })}
        </ul>
      )}
      <section className="rounded border border-slate-700 bg-slate-800 p-4 text-sm" aria-label="Evaluation status">
        <h3 className="font-semibold">Evaluation</h3>
        {evaluation.isLoading && <p role="status">Checking evaluation tooling…</p>}
        {evaluation.isError && <p role="alert">Evaluation status is unavailable.</p>}
        {evaluation.data && (
          <div className="mt-2 space-y-1 text-slate-300">
            <p>Foundry evaluation SDK: {evaluation.data.sdk_version ?? 'not installed'}.</p>
            <p>Synthetic metadata diagnostics are local and non-gating.</p>
            <p>Golden datasets await the D12 interview and review; model quality has not been evaluated.</p>
          </div>
        )}
      </section>
      <form
        className="space-y-4 rounded border border-slate-700 bg-slate-800 p-4"
        onSubmit={(event) => {
          event.preventDefault();
          research.mutate(isPublic
            ? { provider, ticker, topic }
            : provider === 'work_iq'
              ? workMode === 'file'
                ? { provider, work_mode: workMode, work_path: workPath, iq_question: question }
                : { provider, work_mode: workMode, work_url: workUrl, iq_question: question }
              : { provider, iq_question: question });
        }}
      >
        <div className="grid gap-4 md:grid-cols-3">
          <label className="space-y-1 text-sm">
            <span className="block">Source</span>
            <select
              className="w-full rounded bg-slate-700 p-2"
              value={provider}
              onChange={(event) => {
                const next = event.target.value as IQResearchRequest['provider'];
                setProvider(next);
                setTopic(next === 'web_iq' ? 'recent_news' : 'risk_factors');
                research.reset();
              }}
            >
              <option value="foundry_iq">Foundry IQ public filings</option>
              <option value="web_iq">Web IQ public news</option>
              <option value="work_iq">Work IQ approved document</option>
              <option value="fabric_iq">Fabric IQ approved data agent</option>
            </select>
          </label>
          {provider === 'work_iq' && <label className="space-y-1 text-sm">
            <span className="block">Work IQ mode</span>
            <select
              className="w-full rounded bg-slate-700 p-2"
              value={workMode}
              onChange={(event) => {
                setWorkMode(event.target.value as 'file' | 'retrieval_preview' | 'copilot_retrieval');
                research.reset();
              }}
            >
              <option value="file">Selected-file read (Graph-backed)</option>
              <option value="retrieval_preview">Native retrieval (preview)</option>
              <option value="copilot_retrieval">Microsoft 365 Copilot Retrieval (read-only)</option>
            </select>
          </label>}
          {isPublic && <label className="space-y-1 text-sm">
            <span className="block">Ticker</span>
            <input
              className="w-full rounded bg-slate-700 p-2 uppercase"
              value={ticker}
              onChange={(event) => setTicker(event.target.value.toUpperCase())}
              pattern="[A-Za-z][A-Za-z0-9.\-]{0,9}"
              maxLength={10}
              required
            />
          </label>}
          {isPublic && <label className="space-y-1 text-sm">
            <span className="block">Research topic</span>
            <select
              className="w-full rounded bg-slate-700 p-2"
              value={topic}
              onChange={(event) => setTopic(event.target.value as NonNullable<IQResearchRequest['topic']>)}
            >
              {provider === 'foundry_iq' ? (
                <>
                  <option value="risk_factors">Risk factors</option>
                  <option value="business_overview">Business overview</option>
                </>
              ) : <option value="recent_news">Recent news</option>}
            </select>
          </label>}
          {provider === 'work_iq' && <label className="space-y-1 text-sm md:col-span-2">
            <span className="block">
              {workMode === 'file' ? 'Approved document resource path' : 'Approved canonical SharePoint scope URL'}
            </span>
            <input
              className="w-full rounded bg-slate-700 p-2"
              value={workMode === 'file' ? workPath : workUrl}
              onChange={(event) => workMode === 'file' ? setWorkPath(event.target.value) : setWorkUrl(event.target.value)}
              maxLength={workMode === 'file' ? 1024 : 2048}
              required
            />
          </label>}
          {!isPublic && <label className="space-y-1 text-sm md:col-span-3">
            <span className="block">Research question</span>
            <textarea
              className="w-full rounded bg-slate-700 p-2"
              value={question}
              onChange={(event) => setQuestion(event.target.value)}
              maxLength={4000}
              required
              rows={3}
            />
          </label>}
        </div>
        <button
          type="submit"
          disabled={current?.state !== 'configured_not_verified' || research.isPending}
          className="rounded bg-primary-600 px-4 py-2 text-sm font-medium disabled:cursor-not-allowed disabled:opacity-50"
        >
          {research.isPending ? 'Searching…' : 'Search live source'}
        </button>
        <p className="text-xs text-slate-400">
          {isPublic
            ? 'Only the selected ticker and a fixed public-research question are sent.'
            : 'Only an approved source and your delegated identity are used. Questions pass managed PII redaction.'}
        </p>
        {provider === 'foundry_iq' && (
          <p className="text-xs text-slate-400">
            The initial approved corpus contains an MSFT annual filing; other tickers need approved filings to be ingested.
          </p>
        )}
        {!isPublic && (
          <p className="text-xs text-slate-400">
            When approved for local use, a browser sign-in may open and must match your current Entra user.
          </p>
        )}
        {provider === 'work_iq' && workMode === 'retrieval_preview' && (
          <p className="text-xs text-amber-300">
            Retrieval is preview and requires a separately approved WorkIQAgent.Ask permission that can also write.
          </p>
        )}
        {provider === 'work_iq' && workMode === 'copilot_retrieval' && (
          <p className="text-xs text-amber-300">
            Requires separately approved delegated Files.Read.All and Sites.Read.All permissions.
          </p>
        )}
      </form>
      {research.isError && <p role="alert" className="text-red-300">{detail}</p>}
      {research.data && (
        <div className="space-y-3">
          {research.data.warnings.map((warning) => <p key={warning} className="text-sm text-amber-300">{warning}</p>)}
          <CitationList result={research.data} />
        </div>
      )}
    </section>
  );
}
