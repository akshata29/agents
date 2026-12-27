import type { IQResearchResult } from '../lib/api';

const aclLabels: Record<string, string> = {
  user_enforced: 'User access enforced',
  service_public_corpus: 'Public corpus',
  none_public_web: 'Public web',
  local_file: 'Local file',
};

function safeHttpsUrl(value: string): string | null {
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

export function CitationList({ result }: { result: IQResearchResult }) {
  if (!result.items.length) return <p>No passages were returned by the live provider.</p>;
  return (
    <ol className="space-y-4" aria-label="Retrieved sources">
      {result.items.map(({ text, source }, index) => {
        const href = safeHttpsUrl(source.source_uri);
        return (
          <li key={`${source.source_uri}-${index}`} className="rounded border border-slate-700 bg-slate-800 p-4">
            <div className="mb-2 flex flex-wrap items-center gap-2 text-sm text-slate-300">
              <span className="rounded bg-slate-700 px-2 py-1">{source.provider}</span>
              <span className="rounded bg-slate-700 px-2 py-1">{source.data_boundary}</span>
              <span className="rounded bg-slate-700 px-2 py-1">{aclLabels[source.acl_mode] ?? source.acl_mode}</span>
              {source.is_fallback && <span className="rounded bg-amber-900 px-2 py-1">Fallback</span>}
            </div>
            <p className="mb-2 font-semibold">
              {href ? (
                <a className="text-primary-400 underline" href={href} target="_blank" rel="noopener noreferrer">
                  {source.source_title || 'Open source'}
                </a>
              ) : (source.source_title || 'Source unavailable')}
            </p>
            <p className="whitespace-pre-wrap text-sm text-slate-200">{text}</p>
            <p className="mt-2 text-xs text-slate-400">
              Retrieved {new Date(source.retrieved_at).toLocaleString()} · {source.backend}
            </p>
          </li>
        );
      })}
    </ol>
  );
}
