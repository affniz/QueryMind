import { API_URL, formatApiError } from './api';
import { handleUnauthorized } from './session';
import { SSEParser, ServerSentEvent } from './sse';

export interface AskDonePayload {
  row_count: number;
  results: any[];
  cached?: boolean;
}

export interface AskStreamHandlers {
  onSql: (sql: string) => void;
  onToken: (token: string) => void;
  onDone: (payload: AskDonePayload) => void;
  onError: (message: string) => void;
}

/**
 * POST a question to an /ask endpoint and dispatch its SSE events.
 *
 * Handlers are never called after `signal` is aborted, so a stream that is
 * cancelled (navigating away, switching chats) cannot write into the next view.
 * Rejects only with network/abort errors; HTTP and stream errors go to onError.
 */
export async function streamAsk(
  path: string,
  body: unknown,
  handlers: AskStreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  const token = localStorage.getItem('token');
  const response = await fetch(`${API_URL}${path}`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
    signal,
  });

  if (response.status === 401) {
    handleUnauthorized();
    return;
  }
  if (!response.ok || !response.body) {
    const errorData = await response.json().catch(() => ({}));
    handlers.onError(formatApiError(errorData.detail) || `Request failed (${response.status}).`);
    return;
  }

  let finished = false;
  const dispatch = (ev: ServerSentEvent) => {
    if (signal.aborted) return;
    let payload: any;
    try {
      payload = JSON.parse(ev.data);
    } catch {
      return;
    }
    switch (ev.event) {
      case 'sql':
        handlers.onSql(payload);
        break;
      case 'token':
        handlers.onToken(payload);
        break;
      case 'done':
        finished = true;
        handlers.onDone(payload);
        break;
      case 'error':
        finished = true;
        handlers.onError(String(payload));
        break;
    }
  };

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const parser = new SSEParser();
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    parser.push(decoder.decode(value, { stream: true })).forEach(dispatch);
  }
  parser.push(decoder.decode()).forEach(dispatch);
  parser.end().forEach(dispatch);

  if (!finished && !signal.aborted) {
    handlers.onError('The connection closed before the answer was complete.');
  }
}
