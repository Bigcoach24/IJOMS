"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import {
  AgentApiError,
  MAX_MESSAGE_CHARS,
  createAgentClient,
  type ChatResponse,
  type PublicBusiness,
} from "@/lib/agentApi";
import ProductCardView from "./ProductCardView";
import OrderSummary from "./OrderSummary";
import HandoverBanner, { SafetyNotice } from "./HandoverBanner";

interface Msg {
  id: number;
  role: "customer" | "assistant";
  text: string;
  response?: ChatResponse;
}

const FALLBACK_PUBLIC: PublicBusiness = {
  business_id: "demo",
  brand_name: "Demo store",
  assistant_name: "Assistant",
  greeting: "Hi! Tell me about your skin and what you are looking for, and I will help you choose.",
  disclaimer: "Sample brand. I give product guidance, not medical advice.",
  quick_replies: ["Is this good for oily skin?", "Do you deliver?"],
  simulated_notice: "Demo only. Nothing here is real: no orders, no payments.",
};

export default function LiveChat({ mock }: { mock: boolean }) {
  const client = useMemo(() => createAgentClient({ mock }), [mock]);
  const [pub, setPub] = useState<PublicBusiness>(FALLBACK_PUBLIC);
  const [messages, setMessages] = useState<Msg[]>([]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<AgentApiError | null>(null);
  const [cooldown, setCooldown] = useState(0);
  const [lastSent, setLastSent] = useState<string | null>(null);
  const idRef = useRef(0);
  const listRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const abortRef = useRef<AbortController | null>(null);

  // Load the public business info (greeting, quick replies). Falls back silently.
  useEffect(() => {
    const ctrl = new AbortController();
    client
      .getPublic(ctrl.signal)
      .then((p) => setPub(p))
      .catch(() => {
        /* keep the fallback greeting */
      });
    return () => ctrl.abort();
  }, [client]);

  // Abort any in-flight request on unmount.
  useEffect(() => () => abortRef.current?.abort(), []);

  // Rate-limit countdown.
  useEffect(() => {
    if (cooldown <= 0) return;
    const t = setInterval(() => setCooldown((c) => Math.max(0, c - 1)), 1000);
    return () => clearInterval(t);
  }, [cooldown > 0]); // eslint-disable-line react-hooks/exhaustive-deps

  // Keep the newest message in view by scrolling the list only, never the page (no scrollIntoView).
  // If the newest entry is taller than the list (product cards, order summary), show its start
  // instead of its end so the assistant's sentence isn't scrolled away.
  useEffect(() => {
    const el = listRef.current;
    if (!el) return;
    const last = el.lastElementChild as HTMLElement | null;
    const top = last ? last.offsetTop - 12 : el.scrollHeight;
    el.scrollTop = last && last.offsetHeight > el.clientHeight ? top : el.scrollHeight;
  }, [messages, loading, error]);

  const capReached = error?.code === "daily_cap_reached";
  const rateLimited = error?.code === "rate_limited" && cooldown > 0;
  const blocked = loading || capReached || rateLimited;

  const send = useCallback(
    async (raw: string, isRetry = false) => {
      const text = raw.trim();
      if (!text || text.length > MAX_MESSAGE_CHARS) return;
      setError(null);
      setLastSent(text);
      if (!isRetry) {
        idRef.current += 1;
        const id = idRef.current;
        setMessages((prev) => [...prev, { id, role: "customer", text }]);
        setInput("");
      }
      setLoading(true);
      const ctrl = new AbortController();
      abortRef.current = ctrl;
      try {
        const res = await client.sendMessage(text, ctrl.signal);
        idRef.current += 1;
        const id = idRef.current;
        setMessages((prev) => [...prev, { id, role: "assistant", text: res.reply, response: res }]);
      } catch (err) {
        if (ctrl.signal.aborted) return;
        const apiErr =
          err instanceof AgentApiError
            ? err
            : new AgentApiError("agent_unavailable", "Something went wrong. Please try again.");
        setError(apiErr);
        if (apiErr.code === "rate_limited") setCooldown(apiErr.retryAfter ?? 10);
        if (apiErr.code === "message_too_long" || apiErr.code === "bad_request") setInput(text);
      } finally {
        if (abortRef.current === ctrl) setLoading(false);
      }
    },
    [client],
  );

  async function handleReset() {
    abortRef.current?.abort();
    setLoading(false);
    setMessages([]);
    setError(null);
    setCooldown(0);
    setLastSent(null);
    setInput("");
    try {
      await client.resetSession();
    } catch {
      /* a fresh local session id is used regardless */
    }
    // preventScroll: focusing must not scroll the page and push the chat header under the site menu.
    inputRef.current?.focus({ preventScroll: true });
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (!blocked) void send(input);
  }

  function handleKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (!blocked) void send(input);
    }
  }

  // Latest assistant message drives quick replies, order and handover cards.
  const lastAssistant = [...messages].reverse().find((m) => m.role === "assistant");
  const lastOrderId = [...messages].reverse().find((m) => m.response?.order)?.id;
  const lastHandoverId = [...messages].reverse().find((m) => m.response?.handover)?.id;
  const quickReplies = (lastAssistant?.response?.quick_replies ?? (messages.length === 0 ? pub.quick_replies : [])).slice(0, 4);

  const remaining = MAX_MESSAGE_CHARS - input.length;
  const canRetry = !!lastSent && !!error && ["agent_unavailable", "network", "timeout"].includes(error.code);

  return (
    // Fixed height that always fits below the site's sticky menu (~4.5rem), so the whole chat,
    // header included, stays visible together; only the message list scrolls inside it.
    <div className="flex h-[min(44rem,calc(100svh-6rem))] min-h-[26rem] flex-col overflow-hidden rounded-3xl border border-stone-200 bg-white shadow-xl shadow-stone-900/5">
      {/* Header */}
      <div className="flex shrink-0 items-center justify-between gap-3 bg-orange-950 px-4 py-3 text-white sm:px-5">
        <div className="flex min-w-0 items-center gap-3">
          <div
            aria-hidden="true"
            className="hidden h-10 w-10 shrink-0 items-center justify-center rounded-full bg-orange-700 text-sm font-bold sm:flex"
          >
            {pub.assistant_name.slice(0, 1).toUpperCase()}
          </div>
          <div className="min-w-0">
            <p className="truncate text-sm font-bold">
              {pub.assistant_name} · {pub.brand_name}
            </p>
            <p className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-orange-200">
              <span className="whitespace-nowrap rounded-full bg-amber-400 px-2 py-0.5 text-[11px] font-extrabold uppercase tracking-wide text-amber-950">
                Demo, nothing here is real
              </span>
              {mock && <span className="rounded-full bg-orange-800 px-2 py-0.5 text-[11px] font-bold text-white">mock</span>}
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={handleReset}
          className="min-h-10 shrink-0 rounded-full border border-orange-600 bg-orange-900 px-4 py-2 text-sm font-semibold text-orange-50 transition hover:bg-orange-800 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-white"
        >
          Reset
        </button>
      </div>

      {/* Messages */}
      <div
        ref={listRef}
        role="log"
        aria-live="polite"
        aria-relevant="additions"
        aria-label="Conversation with the sales assistant"
        className="relative flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain bg-[#FBEEDD] p-3.5 sm:p-5"
      >
        <AssistantBubble>
          {pub.greeting}
          <span className="mt-2 block text-xs text-stone-600">{pub.disclaimer}</span>
          {mock && (
            <span className="mt-1.5 block text-xs font-semibold text-orange-800">
              Demo mode: these replies are scripted samples, not the real assistant.
            </span>
          )}
        </AssistantBubble>

        {messages.map((m) =>
          m.role === "customer" ? (
            <div key={m.id} className="flex justify-end">
              <p className="max-w-[85%] whitespace-pre-wrap break-words rounded-2xl rounded-br-sm bg-orange-700 px-4 py-2.5 text-sm leading-relaxed text-white shadow-sm">
                <span className="sr-only">You said: </span>
                {m.text}
              </p>
            </div>
          ) : (
            <div key={m.id} className="flex flex-col items-start gap-2.5">
              <AssistantBubble>{m.text}</AssistantBubble>

              {m.response && m.response.cards.length > 0 && (
                <div
                  role="list"
                  aria-label="Recommended products"
                  className="-mx-3.5 flex w-[calc(100%+1.75rem)] snap-x gap-3 overflow-x-auto px-3.5 pb-1 sm:-mx-5 sm:w-[calc(100%+2.5rem)] sm:px-5"
                >
                  {m.response.cards.map((c) => (
                    <div role="listitem" key={c.sku} className="flex">
                      <ProductCardView card={c} />
                    </div>
                  ))}
                </div>
              )}

              {m.response?.safety_notice && <SafetyNotice text={m.response.safety_notice} />}
              {m.response?.order && m.id === lastOrderId && (
                <OrderSummary order={m.response.order} reminderPreview={m.response.reminder_preview ?? null} />
              )}
              {m.response?.handover && m.id === lastHandoverId && <HandoverBanner handover={m.response.handover} />}
            </div>
          ),
        )}

        {loading && (
          <div role="status" className="flex items-start">
            <span className="sr-only">{pub.assistant_name} is typing</span>
            <div
              aria-hidden="true"
              className="flex items-center gap-1.5 rounded-2xl rounded-bl-sm border border-stone-200 bg-white px-4 py-3.5 shadow-sm"
            >
              {[0, 150, 300].map((d) => (
                <span
                  key={d}
                  className="h-2 w-2 animate-bounce rounded-full bg-orange-400"
                  style={{ animationDelay: `${d}ms` }}
                />
              ))}
            </div>
          </div>
        )}

        {error && (
          <div
            role="alert"
            className={`rounded-2xl border px-4 py-3 text-sm ${
              error.code === "daily_cap_reached"
                ? "border-amber-300 bg-amber-50 text-amber-950"
                : "border-rose-200 bg-rose-50 text-rose-900"
            }`}
          >
            <p className="font-semibold">
              {error.code === "rate_limited"
                ? "Slow down a little"
                : error.code === "daily_cap_reached"
                  ? "Demo limit reached for today"
                  : error.code === "network"
                    ? "You seem to be offline"
                    : "That did not go through"}
            </p>
            <p className="mt-1 text-xs leading-relaxed">
              {error.message}
              {error.code === "rate_limited" && cooldown > 0 && ` You can send again in ${cooldown}s.`}
            </p>
            {canRetry && (
              <button
                type="button"
                onClick={() => lastSent && void send(lastSent, true)}
                disabled={loading}
                className="mt-2.5 min-h-10 rounded-full bg-rose-700 px-4 py-2 text-sm font-semibold text-white transition hover:bg-rose-800 disabled:opacity-50"
              >
                Try again
              </button>
            )}
            {capReached && (
              <button
                type="button"
                onClick={handleReset}
                className="mt-2.5 min-h-10 rounded-full border border-amber-400 bg-white px-4 py-2 text-sm font-semibold text-amber-900 transition hover:bg-amber-100"
              >
                Start a new chat
              </button>
            )}
          </div>
        )}
      </div>

      {/* Quick replies */}
      {quickReplies.length > 0 && !loading && !capReached && (
        <div className="shrink-0 border-t border-stone-200 bg-stone-50 px-3.5 py-2.5 sm:px-5">
          <p className="sr-only">Suggested replies</p>
          {/* One swipeable row on phones so suggestions don't eat the message area; wraps from sm up. */}
          <div className="-mx-3.5 flex gap-2 overflow-x-auto px-3.5 pb-0.5 sm:mx-0 sm:flex-wrap sm:overflow-visible sm:px-0 sm:pb-0">
            {quickReplies.map((q) => (
              <button
                key={q}
                type="button"
                disabled={blocked}
                onClick={() => void send(q)}
                className="min-h-10 shrink-0 whitespace-nowrap rounded-full border sm:whitespace-normal border-orange-300 bg-white px-3.5 py-2 text-left text-sm font-medium leading-snug text-orange-900 transition hover:border-orange-600 hover:bg-orange-50 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {q}
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Input */}
      <form onSubmit={handleSubmit} className="shrink-0 border-t border-stone-200 bg-white p-3 sm:px-4">
        <div className="flex items-end gap-2">
          <div className="min-w-0 flex-1">
            <label htmlFor="livechat-input" className="sr-only">
              Type your message
            </label>
            <textarea
              id="livechat-input"
              ref={inputRef}
              rows={1}
              value={input}
              maxLength={MAX_MESSAGE_CHARS}
              disabled={capReached}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder={capReached ? "Chat paused for today" : "Type your question..."}
              className="block max-h-28 min-h-[2.75rem] w-full resize-none rounded-2xl border border-stone-300 bg-stone-50 px-4 py-2.5 text-base text-stone-900 placeholder:text-stone-500 focus:border-orange-600 focus:bg-white focus:outline-none focus-visible:ring-2 focus-visible:ring-orange-600/30 sm:text-sm disabled:cursor-not-allowed disabled:opacity-60"
            />
          </div>
          <button
            type="submit"
            disabled={blocked || input.trim() === ""}
            className="h-11 shrink-0 rounded-full bg-orange-700 px-5 text-sm font-semibold text-white transition hover:bg-orange-800 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {rateLimited ? `${cooldown}s` : "Send"}
          </button>
        </div>
        <div className="mt-1.5 flex items-center justify-between gap-3 px-1 text-[11px] text-stone-600">
          <span>{pub.simulated_notice}</span>
          <span className={remaining < 60 ? "font-semibold text-rose-700" : ""} aria-label={`${remaining} characters left`}>
            {input.length}/{MAX_MESSAGE_CHARS}
          </span>
        </div>
      </form>
    </div>
  );
}

function AssistantBubble({ children }: { children: React.ReactNode }) {
  return (
    <div className="max-w-[88%] whitespace-pre-line break-words rounded-2xl rounded-bl-sm border border-stone-200 bg-white px-4 py-3 text-sm leading-relaxed text-stone-800 shadow-sm">
      {children}
    </div>
  );
}
