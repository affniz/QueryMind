// Run with `npm test` (Node's built-in test runner; no extra dependencies).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { SSEParser, type ServerSentEvent } from './sse.ts';

function parse(chunks: string[]): ServerSentEvent[] {
  const parser = new SSEParser();
  return [...chunks.flatMap(chunk => parser.push(chunk)), ...parser.end()];
}

// A realistic /ask response: sql, several tokens, a comment line, and a large done payload.
const rows = Array.from({ length: 100 }, (_, i) => ({ region: `R${i}`, amount: i, note: 'a: b\nc' }));
const stream =
  'event: sql\ndata: "SELECT region FROM t"\n\n' +
  ['The', ' answer', ' is', ' 42.'].map(t => `event: token\ndata: ${JSON.stringify(t)}\n\n`).join('') +
  ': keep-alive\n\n' +
  `event: done\ndata: ${JSON.stringify({ row_count: rows.length, results: rows, cached: false })}\n\n`;

test('parses a whole /ask stream', () => {
  const events = parse([stream]);
  assert.deepEqual(events.map(e => e.event), ['sql', 'token', 'token', 'token', 'token', 'done']);
  assert.equal(JSON.parse(events[events.length - 1].data).results.length, 100);
});

test('gives identical events however the network splits the stream', () => {
  // The old parser looked for an event's name only within the current read, so a
  // split between `event: done` and its `data:` line dropped the results.
  const expected = parse([stream]);
  for (let i = 0; i <= stream.length; i++) {
    assert.deepEqual(parse([stream.slice(0, i), stream.slice(i)]), expected, `split at ${i}`);
  }
  for (let i = 0; i < stream.length; i += 7) {
    for (let j = i; j < stream.length; j += 13) {
      assert.deepEqual(parse([stream.slice(0, i), stream.slice(i, j), stream.slice(j)]), expected, `split at ${i},${j}`);
    }
  }
});

test('handles CRLF line endings', () => {
  assert.deepEqual(parse(['event: token\r\ndata: "x"\r\n\r\n']), [{ event: 'token', data: '"x"' }]);
});

test('flushes a final event with no trailing blank line', () => {
  assert.deepEqual(parse(['event: done\ndata: {"row_count":0}']), [{ event: 'done', data: '{"row_count":0}' }]);
});

test('joins multi-line data and defaults the event type to "message"', () => {
  assert.deepEqual(parse(['data: a\ndata: b\n\n']), [{ event: 'message', data: 'a\nb' }]);
});
