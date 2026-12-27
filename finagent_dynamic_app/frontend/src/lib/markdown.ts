import DOMPurify from 'dompurify';
import { marked } from 'marked';

export function renderSafeMarkdown(content: string): { __html: string } {
  const html = marked.parse(content, { breaks: true, gfm: true }) as string;
  return {
    __html: DOMPurify.sanitize(html, {
      USE_PROFILES: { html: true },
      FORBID_TAGS: ['img', 'style', 'iframe', 'form', 'input', 'video', 'audio'],
      FORBID_ATTR: ['style'],
    }),
  };
}
