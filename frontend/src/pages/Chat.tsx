import { useState, useEffect, useRef, useCallback } from 'react';
import { useParams, useNavigate, useOutletContext } from 'react-router-dom';
import { X, Sparkles, GripHorizontal, Code2, ChevronDown } from 'lucide-react';
import { useQuery } from '@tanstack/react-query';
import api, { formatApiError } from '../utils/api';
import { streamAsk } from '../utils/askStream';
import { Dataset, HistoryEntry, Message, ChatSession } from '../types';
import AutoChart from '../components/chat/AutoChart';
import DataTable from '../components/chat/DataTable';
import MessageList from '../components/chat/MessageList';
import ChatInput from '../components/chat/ChatInput';
import ChatSessionPanel from '../components/chat/ChatSessionPanel';
import ExportButton from '../components/chat/ExportButton';
import { useChatSessions } from '../hooks/useChatSessions';

/** Number of past conversation turns (user+assistant pairs) sent to the LLM. */
const MAX_HISTORY_TURNS = 3;

/** Decode the numeric user ID from the JWT stored in localStorage. Returns null if unavailable. */
function getUserIdFromToken(): number | null {
  try {
    const token = localStorage.getItem('token');
    if (!token) return null;
    const payload = JSON.parse(atob(token.split('.')[1]));
    return typeof payload.id === 'number' ? payload.id : null;
  } catch {
    return null;
  }
}

/** Slugify a string for use as a filename stem. */
function toSlug(s: string) {
  return s
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_|_$/g, '')
    .slice(0, 40);
}

export default function Chat() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { datasets } = useOutletContext<{ activeFolder: string | null; datasets: Dataset[] }>();

  // Compute the IDs of all datasets in the same folder as the current one.
  // This is sent to the backend so the LLM only sees tables from this folder.
  const currentDataset = id ? datasets.find(ds => String(ds.id) === String(id)) : null;
  const currentFolderId = currentDataset?.folder_id ?? null;
  const folderDatasetIds = datasets
    .filter(ds => (ds.folder_id ?? null) === currentFolderId)
    .map(ds => Number(ds.id));

  // ── Chat messages state ─────────────────────────────────────────────────
  const [messages, setMessages] = useState<Message[]>([]);
  const [isAsking, setIsAsking] = useState(false);

  // ── Active session ──────────────────────────────────────────────────────
  const [activeSessionId, setActiveSessionId] = useState<number | null>(null);

  // ── Results panel state ─────────────────────────────────────────────────
  const [activeSql, setActiveSql] = useState<string | null>(null);
  const [activeResults, setActiveResults] = useState<any[]>([]);
  const [activeQuestion, setActiveQuestion] = useState<string>('');

  // The in-flight answer stream. Aborted whenever the view changes (another
  // dataset, another session, new chat, unmount) so it can't write into it.
  const abortRef = useRef<AbortController | null>(null);
  const abortStream = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    setIsAsking(false);
  }, []);
  useEffect(() => () => abortRef.current?.abort(), []);

  // SQL query collapsed by default — toggle to expand
  const [sqlExpanded, setSqlExpanded] = useState(false);

  // ── Chat / Results outer split ─────────────────────────────────────────────
  // Chat panel width as a percentage of the combined area (default ~28%)
  const [chatPct, setChatPct] = useState(28);
  const outerContainerRef = useRef<HTMLDivElement>(null);
  const isOuterDragging = useRef(false);

  const onOuterDragStart = useCallback((e: React.MouseEvent) => {
    e.preventDefault();
    isOuterDragging.current = true;

    const onMouseMove = (ev: MouseEvent) => {
      if (!isOuterDragging.current || !outerContainerRef.current) return;
      const rect = outerContainerRef.current.getBoundingClientRect();
      const rawPct = ((ev.clientX - rect.left) / rect.width) * 100;
      // Clamp: chat panel min 18%, max 50%
      setChatPct(Math.max(18, Math.min(50, rawPct)));
    };

    const onMouseUp = () => {
      isOuterDragging.current = false;
      window.removeEventListener('mousemove', onMouseMove);
      window.removeEventListener('mouseup', onMouseUp);
    };

    window.addEventListener('mousemove', onMouseMove);
    window.addEventListener('mouseup', onMouseUp);
  }, []);

  // ── Chart / Table inner split ──────────────────────────────────────────────
  // Left chart panel width as a percentage (default 50%)
  const [splitPct, setSplitPct] = useState(50);
  const splitContainerRef = useRef<HTMLDivElement>(null);
  const isDragging = useRef(false);

  const onDragStart = useCallback((e: React.MouseEvent) => {
    e.preventDefault();
    isDragging.current = true;

    const onMouseMove = (ev: MouseEvent) => {
      if (!isDragging.current || !splitContainerRef.current) return;
      const rect = splitContainerRef.current.getBoundingClientRect();
      const rawPct = ((ev.clientX - rect.left) / rect.width) * 100;
      // Clamp between 20% and 80% so neither panel disappears
      setSplitPct(Math.max(20, Math.min(80, rawPct)));
    };

    const onMouseUp = () => {
      isDragging.current = false;
      window.removeEventListener('mousemove', onMouseMove);
      window.removeEventListener('mouseup', onMouseUp);
    };

    window.addEventListener('mousemove', onMouseMove);
    window.addEventListener('mouseup', onMouseUp);
  }, []);


  // ── Fetch Dataset Info & Preview ────────────────────────────────────────
  const { data: datasetInfo, isLoading: isDatasetLoading } = useQuery<Dataset>({
    queryKey: ['dataset', id],
    queryFn: async () => {
      const res = await api.get(`/datasets/${id}`);
      return res.data;
    }
  });

  const { data: previewData, isPending: isPreviewPending } = useQuery({
    queryKey: ['dataset-preview', id],
    queryFn: async () => {
      const res = await api.get(`/datasets/${id}/preview?limit=10`);
      return res.data.rows;
    }
  });

  // ── Chat session hooks ──────────────────────────────────────────────────
  const { sessions, isLoadingSessions, refreshSessions, createSession, renameSession, deleteSession } =
    useChatSessions(id ? { type: 'dataset', id } : undefined);

  // ── Export filename ─────────────────────────────────────────────────────
  const userId = getUserIdFromToken();
  const exportFilename = datasetInfo
    ? `u${userId ?? 'x'}_d${id}_${toSlug(datasetInfo.name)}`
    : `u${userId ?? 'x'}_d${id}_results`;

  // ── Reset state when the dataset changes ────────────────────────────────
  useEffect(() => {
    abortStream();
    setMessages([]);
    setActiveSql(null);
    setActiveResults([]);
    setActiveQuestion('');
    setSplitPct(50);
    setSqlExpanded(false);
    setActiveSessionId(null);
  }, [id, abortStream]);

  // ── Initialize messages and preview panel once data is ready ────────────
  useEffect(() => {
    if (datasetInfo && !isPreviewPending && previewData && activeSessionId === null) {
      setMessages([{
        role: 'system',
        content: `I'm ready to answer questions about the ${datasetInfo.name} dataset.`,
        results: previewData || [],
        sql: null
      }]);
      setActiveResults(previewData || []);
      setActiveQuestion(`Data Overview: ${datasetInfo.name}`);
    }
  }, [datasetInfo, previewData, isPreviewPending, activeSessionId]);

  // ── Load a session (restore its messages) ──────────────────────────────
  const loadSession = async (session: ChatSession) => {
    abortStream();
    setActiveSessionId(session.id);
    setActiveSql(null);
    setActiveResults([]);
    setActiveQuestion('');

    try {
      const res = await api.get(`/chats/${session.id}`);
      const detail = res.data;
      const restored: Message[] = (detail.messages ?? []).map((m: any) => ({
        role: m.role === 'user' ? 'user' : 'system',
        content: m.content,
        sql: m.sql ?? null,
        results: m.results ?? [],
      }));

      // Set the results panel to the last assistant message that has data
      const lastAssistant = [...restored].reverse().find(m => m.role === 'system' && m.results?.length);
      if (lastAssistant) {
        setActiveResults(lastAssistant.results ?? []);
        setActiveSql(lastAssistant.sql ?? null);
        const lastUser = [...restored].reverse().find(m => m.role === 'user');
        setActiveQuestion(lastUser?.content ?? session.title);
      }

      setMessages(restored.length > 0 ? restored : [{
        role: 'system',
        content: `Resumed session: "${session.title}". Ask me anything about this dataset.`,
        results: [],
        sql: null,
      }]);
    } catch {
      setMessages([{
        role: 'system',
        content: `Resumed session: "${session.title}". Ask me anything about this dataset.`,
        results: [],
        sql: null,
      }]);
    }
  };

  // ── Start a new chat session ────────────────────────────────────────────
  const handleNewChat = async (firstQuestion?: string) => {
    const title = firstQuestion
      ? firstQuestion.slice(0, 80)
      : `Chat ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;

    const session = await createSession(title);
    setActiveSessionId(session.id);
    return session.id;
  };

  /**
   * Build the history array from the current messages state.
   * Converts user/system message pairs into {role, content} HistoryEntry objects
   * and caps at MAX_HISTORY_TURNS.
   */
  const buildHistory = (currentMessages: Message[]): HistoryEntry[] => {
    const history: HistoryEntry[] = [];
    for (const msg of currentMessages) {
      if (msg.role === 'user') {
        history.push({ role: 'user', content: msg.content });
      } else if (msg.role === 'system' && msg.content && !msg.content.startsWith("I'm ready") && !msg.content.startsWith('Resumed')) {
        history.push({ role: 'assistant', content: msg.content });
      }
    }
    return history.slice(-(MAX_HISTORY_TURNS * 2));
  };

  /** Replace the last message (the streaming placeholder) in place. */
  const updateLastMessage = (update: (last: Message) => Message) => {
    setMessages(prev => {
      if (prev.length === 0) return prev;
      const updated = [...prev];
      updated[updated.length - 1] = update(updated[updated.length - 1]);
      return updated;
    });
  };

  const handleSubmit = async (input: string) => {
    const history = buildHistory(messages);

    abortStream();
    const controller = new AbortController();
    abortRef.current = controller;

    setMessages(prev => [
      ...prev,
      { role: 'user', content: input },
      // Placeholder that the streamed answer fills in
      { role: 'system', content: '', isStreaming: true, sql: null, results: [] },
    ]);
    setIsAsking(true);
    setActiveQuestion(input);
    setActiveSql(null);
    setSqlExpanded(false);

    const showError = (message: string) =>
      updateLastMessage(() => ({ role: 'system', content: `Sorry, I couldn't process that query. ${message}`, isStreaming: false }));

    try {
      // On the very first question of a session-less chat, create the session now
      let sessionId = activeSessionId;
      if (sessionId === null) {
        sessionId = await handleNewChat(input);
      }
      if (controller.signal.aborted) return;

      await streamAsk(
        `/datasets/${id}/ask`,
        { question: input, history, folder_dataset_ids: folderDatasetIds, session_id: sessionId },
        {
          onSql: sql => {
            setActiveSql(sql);
            updateLastMessage(last => ({ ...last, sql }));
          },
          onToken: token => updateLastMessage(last => ({ ...last, content: last.content + token })),
          onDone: payload => {
            setActiveResults(payload.results ?? []);
            updateLastMessage(last => ({ ...last, isStreaming: false, results: payload.results ?? [] }));
            // Refresh session list so updated_at re-sorts
            refreshSessions();
          },
          onError: showError,
        },
        controller.signal,
      );
    } catch (err: any) {
      if (controller.signal.aborted) return;
      showError(formatApiError(err?.response?.data?.detail) || err?.message || '');
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
        setIsAsking(false);
      }
    }
  };

  const handleDeleteSession = async (sessionId: number) => {
    await deleteSession(sessionId);
    if (activeSessionId === sessionId) {
      // Reset to the fresh "no session" view
      abortStream();
      setActiveSessionId(null);
      if (datasetInfo && previewData) {
        setMessages([{
          role: 'system',
          content: `I'm ready to answer questions about the ${datasetInfo.name} dataset.`,
          results: previewData || [],
          sql: null,
        }]);
        setActiveResults(previewData || []);
        setActiveQuestion(`Data Overview: ${datasetInfo.name}`);
      } else {
        setMessages([]);
        setActiveResults([]);
      }
    }
  };

  const handleSelectSession = (session: ChatSession) => {
    loadSession(session);
  };

  const handleNewChatButton = async () => {
    abortStream();
    setActiveSessionId(null);
    if (datasetInfo && previewData) {
      setMessages([{
        role: 'system',
        content: `I'm ready to answer questions about the ${datasetInfo.name} dataset.`,
        results: previewData || [],
        sql: null,
      }]);
      setActiveResults(previewData || []);
      setActiveQuestion(`Data Overview: ${datasetInfo.name}`);
    } else {
      setMessages([]);
      setActiveResults([]);
      setActiveQuestion('');
    }
  };

  return (
    <div ref={outerContainerRef} className="flex-1 flex min-w-0 h-full overflow-hidden">
      {/* Left: Chat Assistant */}
      <div
        className="bg-[#191e2b] rounded-xl border border-white/5 flex flex-col shrink-0 overflow-hidden min-h-0"
        style={{ width: `${chatPct}%` }}
      >
        <div className="flex items-center justify-between py-4 px-5 border-b border-white/5 bg-[#11141d]">
          <div className="flex items-center gap-2">
            <Sparkles size={16} className="text-slate-400" />
            <h3 className="text-white font-medium m-0">Data Assistant</h3>
          </div>
          <div className="flex gap-2 text-slate-400">
            <div className="cursor-pointer hover:text-white transition-colors" onClick={() => navigate('/')} title="Close Chat">
              <X size={16} />
            </div>
          </div>
        </div>

        {isDatasetLoading ? (
          <div className="flex-1 flex items-center justify-center text-slate-400">Loading...</div>
        ) : (
          <>
            <MessageList messages={messages} isLoading={isAsking} />
            <ChatInput onSubmit={handleSubmit} isLoading={isAsking} />
            <ChatSessionPanel
              sessions={sessions}
              activeSessionId={activeSessionId}
              isLoading={isLoadingSessions}
              onNew={handleNewChatButton}
              onSelect={handleSelectSession}
              onRename={(sessionId, title) => renameSession({ sessionId, title })}
              onDelete={handleDeleteSession}
            />
          </>
        )}
      </div>

      {/* Outer vertical drag handle */}
      <div
        onMouseDown={onOuterDragStart}
        className="flex items-center justify-center w-4 cursor-col-resize group shrink-0 hover:bg-white/[0.03] transition-colors select-none"
        title="Drag to resize panels"
      >
        <div className="w-[3px] h-8 rounded-full bg-white/10 group-hover:bg-accent-primary/60 transition-colors" />
      </div>

      {/* Right: Results Display */}
      <div className="flex-1 bg-[#11141d] rounded-xl border border-white/5 flex flex-col p-6 overflow-hidden min-w-0 max-w-full">

        {/* Header: question title + SQL toggle */}
        <div className="mb-4 shrink-0">
          <div className="flex items-start justify-between gap-3">
            <h2 className="text-xl font-medium text-white m-0 leading-snug">{activeQuestion}</h2>
            {activeSql && (
              <button
                onClick={() => setSqlExpanded(prev => !prev)}
                className="flex items-center gap-1.5 text-xs text-slate-400 hover:text-white bg-[#191e2b] border border-white/5 px-2.5 py-1.5 rounded-lg transition-colors shrink-0"
                title={sqlExpanded ? 'Hide SQL' : 'Show SQL'}
              >
                <Code2 size={12} />
                SQL
                <ChevronDown
                  size={12}
                  className={`transition-transform duration-200 ${sqlExpanded ? 'rotate-180' : ''}`}
                />
              </button>
            )}
          </div>

          {/* Collapsible SQL block */}
          {activeSql && sqlExpanded && (
            <div className="mt-3 font-mono text-[13px] text-slate-400 leading-relaxed bg-[#191e2b] p-3 rounded-lg border border-white/5 overflow-x-auto">
              {activeSql}
            </div>
          )}
        </div>

        {activeResults && activeResults.length > 0 ? (
          <div className="flex-1 flex flex-col overflow-hidden min-h-0">
            {/* Horizontal split container */}
            <div
              ref={splitContainerRef}
              className="flex-1 flex overflow-hidden rounded-xl border border-accent-primary/30 min-h-0"
            >
              {/* Left: Chart */}
              <div
                className="flex flex-col overflow-hidden bg-[#191e2b] min-w-0"
                style={{ width: `${splitPct}%` }}
              >
                <div className="flex items-center px-4 py-2.5 border-b border-white/5 shrink-0">
                  <span className="text-xs font-medium text-slate-400 uppercase tracking-wider">Chart</span>
                </div>
                <div className="flex-1 min-h-0 p-4">
                  <AutoChart data={activeResults} />
                </div>
              </div>

              {/* Vertical drag handle */}
              <div
                onMouseDown={onDragStart}
                className="flex items-center justify-center w-3 cursor-col-resize group shrink-0 border-l border-r border-white/5 bg-[#11141d] hover:bg-[#1e2435] transition-colors select-none"
                title="Drag to resize"
              >
                <GripHorizontal size={12} className="text-slate-600 group-hover:text-slate-400 transition-colors rotate-90" />
              </div>

              {/* Right: Table */}
              <div
                className="flex flex-col overflow-hidden bg-[#191e2b] min-w-0"
                style={{ width: `${100 - splitPct}%` }}
              >
                <div className="flex items-center px-4 py-2.5 border-b border-white/5 shrink-0">
                  <span className="text-xs font-medium text-slate-400 uppercase tracking-wider">Table</span>
                </div>
                <div className="flex-1 min-h-0 overflow-auto">
                  <DataTable data={activeResults} />
                </div>
              </div>
            </div>

            {/* Footer: View Raw JSON + Export */}
            <div className="flex items-center justify-between mt-2 p-4 border-t border-white/5 shrink-0 gap-4">
              <details className="text-slate-500 text-xs flex-1 min-w-0">
                <summary className="cursor-pointer hover:text-slate-300 transition-colors w-fit">View Raw JSON</summary>
                <pre className="bg-[#11141d] p-3 rounded-md overflow-x-auto mt-2 whitespace-pre-wrap break-words border border-white/5">
                  {JSON.stringify(activeResults, null, 2)}
                </pre>
              </details>
              <ExportButton data={activeResults} defaultFilename={exportFilename} />
            </div>
          </div>
        ) : (
          <div className="h-full flex items-center justify-center text-slate-500 bg-[#191e2b] rounded-xl border border-white/5">
            No data to display.
          </div>
        )}
      </div>
    </div>
  );
}
