export interface ServerSentEvent {
  event: string;
  data: string;
}

/**
 * Incremental parser for a `text/event-stream` body.
 *
 * Network reads can split anywhere — between an `event:` line and its `data:`
 * line, or in the middle of a line — so state is kept across chunks and an
 * event is only emitted at the blank line that ends it.
 */
export class SSEParser {
  private buffer = '';
  private eventType = '';
  private dataLines: string[] = [];

  /** Feed the next decoded chunk; returns the events it completed. */
  push(text: string): ServerSentEvent[] {
    this.buffer += text;
    const lines = this.buffer.split('\n');
    this.buffer = lines.pop() ?? '';

    const events: ServerSentEvent[] = [];
    for (const rawLine of lines) {
      const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
      if (line === '') {
        if (this.dataLines.length > 0) {
          events.push({ event: this.eventType || 'message', data: this.dataLines.join('\n') });
        }
        this.eventType = '';
        this.dataLines = [];
        continue;
      }
      if (line.startsWith(':')) continue; // comment / keep-alive

      const colon = line.indexOf(':');
      const field = colon === -1 ? line : line.slice(0, colon);
      let value = colon === -1 ? '' : line.slice(colon + 1);
      if (value.startsWith(' ')) value = value.slice(1);

      if (field === 'event') this.eventType = value;
      else if (field === 'data') this.dataLines.push(value);
    }
    return events;
  }

  /** Flush anything left when the stream ends without a trailing blank line. */
  end(): ServerSentEvent[] {
    return this.push('\n\n');
  }
}
