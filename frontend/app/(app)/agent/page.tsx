"use client";

/**
 * The copilot console.
 *
 * Two things are deliberately visible here that most agent UIs hide:
 *
 * 1. **The tool catalogue**, filtered to what this caller may actually use.
 *    The agent runs as the person asking, so its reach is their reach — and
 *    showing that is the clearest way to say so.
 * 2. **The confirmation gate.** A write action comes back as a proposal with
 *    the exact arguments and a token. Nothing happens until a person sends
 *    that token back, and the token encodes the action, so a confirmation
 *    cannot be replayed against a different amount.
 */

import { useRef, useState } from "react";

import { api } from "@/lib/api";
import { humanise } from "@/lib/format";
import { useAction, useResource } from "@/lib/use-resource";
import type { AgentResponse, AgentTool } from "@/lib/types";
import { PageHeader } from "@/components/shell";
import {
  Banner,
  Button,
  Card,
  Empty,
  ErrorNote,
  Loading,
  Pill,
  inputClass,
} from "@/components/ui";

interface Turn {
  id: number;
  prompt: string;
  response: AgentResponse | null;
  failed?: string;
}

const SUGGESTIONS = [
  "Give me a summary of the queue",
  "Show me the exceptions",
  "What is awaiting approval?",
  "Which invoices are overdue?",
];

export default function AgentPage() {
  const [prompt, setPrompt] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const nextId = useRef(1);
  const { busy, error, run } = useAction();

  const tools = useResource<AgentTool[]>((signal) =>
    api.get<AgentTool[]>("/api/v1/agent/tools", undefined, signal),
  );

  function ask(text: string, confirmToken?: string) {
    const trimmed = text.trim();
    if (!trimmed) return;
    const id = nextId.current++;
    setTurns((previous) => [...previous, { id, prompt: trimmed, response: null }]);
    setPrompt("");
    void run("ask", async () => {
      try {
        const response = await api.post<AgentResponse>("/api/v1/agent/ask", {
          prompt: trimmed,
          confirm_token: confirmToken,
        });
        setTurns((previous) =>
          previous.map((turn) => (turn.id === id ? { ...turn, response } : turn)),
        );
      } catch (caught) {
        const message = caught instanceof Error ? caught.message : String(caught);
        setTurns((previous) =>
          previous.map((turn) => (turn.id === id ? { ...turn, failed: message } : turn)),
        );
        throw caught;
      }
    });
  }

  return (
    <>
      <PageHeader
        title="Copilot"
        description="Ask in plain language. It acts as you, with your permissions, and proposes anything that writes."
      />

      <div className="grid gap-5 xl:grid-cols-3">
        <div className="space-y-4 xl:col-span-2">
          <Card title="Conversation">
            {turns.length === 0 ? (
              <div className="py-6">
                <Empty
                  title="Nothing asked yet"
                  hint="Try one of the suggestions below, or ask about a specific invoice or approval id."
                />
                <div className="mt-4 flex flex-wrap justify-center gap-2">
                  {SUGGESTIONS.map((suggestion) => (
                    <button
                      key={suggestion}
                      onClick={() => ask(suggestion)}
                      className="rounded-full border border-paper-line bg-paper px-3 py-1.5 text-xs text-ink-muted transition hover:border-brand/40 hover:text-ink"
                    >
                      {suggestion}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              <ol className="space-y-5">
                {turns.map((turn) => (
                  <li key={turn.id} className="space-y-2">
                    <div className="flex justify-end">
                      <p className="max-w-[80%] rounded-lg rounded-br-sm bg-brand px-3 py-2 text-sm text-white">
                        {turn.prompt}
                      </p>
                    </div>

                    {turn.failed ? (
                      <div className="max-w-[90%]">
                        <ErrorNote error={{ message: turn.failed, code: "agent_error" }} />
                      </div>
                    ) : !turn.response ? (
                      <Loading label="Thinking" />
                    ) : (
                      <div className="max-w-[90%] space-y-2">
                        <div className="rounded-lg rounded-bl-sm border border-paper-line bg-paper px-3 py-2">
                          <p className="whitespace-pre-wrap text-sm text-ink">
                            {turn.response.answer}
                          </p>
                          {turn.response.intent && (
                            <p className="mt-1.5 font-mono text-[11px] text-ink-muted">
                              tool: {turn.response.intent} · run {turn.response.run_id.slice(0, 16)}
                            </p>
                          )}
                        </div>

                        {turn.response.requires_confirmation && turn.response.proposed_action && (
                          <Proposal
                            action={turn.response.proposed_action}
                            busy={busy === "ask"}
                            onConfirm={(token) => ask("Confirm that action", token)}
                          />
                        )}

                        {Array.isArray(turn.response.data) && turn.response.data.length > 0 && (
                          <details className="rounded-md border border-paper-line bg-paper px-3 py-2">
                            <summary className="cursor-pointer text-xs font-medium text-ink-muted">
                              {turn.response.data.length} record(s) returned
                            </summary>
                            <pre className="mt-2 max-h-64 overflow-auto font-mono text-[11px] leading-relaxed text-ink-muted">
                              {JSON.stringify(turn.response.data, null, 2)}
                            </pre>
                          </details>
                        )}
                      </div>
                    )}
                  </li>
                ))}
              </ol>
            )}

            <form
              onSubmit={(event) => {
                event.preventDefault();
                ask(prompt);
              }}
              className="mt-4 flex items-center gap-2 border-t border-paper-line pt-4"
            >
              <input
                value={prompt}
                onChange={(event) => setPrompt(event.target.value)}
                placeholder="Ask about the queue, or name an invoice or approval id…"
                className={`${inputClass} flex-1`}
                aria-label="Ask the copilot"
              />
              <Button type="submit" variant="primary" busy={busy === "ask"} disabled={!prompt.trim()}>
                Ask
              </Button>
            </form>

            <ErrorNote error={error} />
          </Card>
        </div>

        <div className="space-y-5">
          <Card
            title="What it can do"
            description="Filtered to your permissions — the agent cannot exceed them"
          >
            {tools.initial ? (
              <Loading />
            ) : tools.error ? (
              <ErrorNote error={tools.error} onRetry={tools.reload} />
            ) : (
              <ul className="space-y-2.5">
                {tools.data!.map((tool) => (
                  <li key={tool.name}>
                    <div className="flex items-center gap-2">
                      <span className="font-mono text-xs text-ink">{tool.name}</span>
                      {tool.sensitive && (
                        <Pill tone="warn" title="Proposed and confirmed, never executed directly">
                          needs confirmation
                        </Pill>
                      )}
                    </div>
                    <p className="mt-0.5 text-[11px] leading-relaxed text-ink-muted">
                      {tool.description}
                    </p>
                  </li>
                ))}
              </ul>
            )}
          </Card>

          <Banner tone="info" title="Why the agent cannot go rogue">
            It holds no identity of its own. Every call runs under your principal, so it is bound by
            the same role, approval limit and segregation-of-duties rules you are — and an
            instruction embedded in an invoice cannot grant it anything you do not have.
          </Banner>
        </div>
      </div>
    </>
  );
}

function Proposal({
  action,
  busy,
  onConfirm,
}: {
  action: NonNullable<AgentResponse["proposed_action"]>;
  busy: boolean;
  onConfirm: (token: string) => void;
}) {
  const [confirmed, setConfirmed] = useState(false);

  return (
    <div className="rounded-card border border-state-warn/30 bg-state-warnSoft px-4 py-3">
      <p className="text-sm font-medium text-state-warn">
        Confirm before this runs: {humanise(action.action)}
      </p>
      <p className="mt-1 text-xs text-state-warn/90">{action.description}</p>
      {Object.keys(action.arguments).length > 0 && (
        <pre className="mt-2 overflow-auto rounded bg-state-warn/10 px-2 py-1.5 font-mono text-[11px] text-state-warn">
          {JSON.stringify(action.arguments, null, 2)}
        </pre>
      )}
      <div className="mt-3 flex items-center gap-2">
        <Button
          variant="primary"
          busy={busy}
          disabled={confirmed}
          onClick={() => {
            setConfirmed(true);
            onConfirm(action.confirm_token);
          }}
        >
          {confirmed ? "Confirmed" : "Confirm and run"}
        </Button>
        <span className="text-[11px] text-state-warn/80">
          The token encodes this exact action, so it cannot be reused for another.
        </span>
      </div>
    </div>
  );
}
