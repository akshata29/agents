import assert from 'node:assert/strict';
import test from 'node:test';
import { JSDOM } from 'jsdom';

const dom = new JSDOM('<!doctype html><html><body></body></html>');
globalThis.window = dom.window;
globalThis.document = dom.window.document;

const { renderSafeMarkdown } = await import('./src/lib/markdown.ts');

test('model and tool output keeps ordinary Markdown but strips active content', () => {
  const content = [
    '**Supported fact**',
    '<script>window.compromised = true</script>',
    '<img src="https://attacker.example/pixel" onerror="alert(1)">',
    '<svg onload="alert(1)"></svg>',
    '<a href="javascript:alert(1)">unsafe link</a>',
    '[source](https://example.com/source)',
  ].join('\n\n');
  const container = document.createElement('div');
  container.innerHTML = renderSafeMarkdown(content).__html;

  assert.equal(container.querySelector('strong')?.textContent, 'Supported fact');
  assert.equal(container.querySelectorAll('script,img,svg').length, 0);
  assert.equal(container.querySelector('[onerror],[onload]'), null);
  assert.equal(container.querySelector('a[href^="javascript:"]'), null);
  assert.ok(container.querySelector('a[href="https://example.com/source"]'));
});
