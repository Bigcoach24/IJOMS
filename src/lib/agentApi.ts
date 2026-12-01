/**
 * Typed client for the IJOMS agent API (docs/agent/ARCHITECTURE.md, section 4).
 *
 * Configuration (build-time, inlined by Next.js):
 *   NEXT_PUBLIC_AGENT_API_URL  base URL of the agent service, e.g. https://agent.example.com
 *   NEXT_PUBLIC_AGENT_MOCK=1   serve canned responses (no backend needed)
 *
 * In development only, adding `?mock=1` to the page URL also switches to mock mode.
 */

export type Stage = "enquiry" | "intended_purchase" | "order_confirmed_simulated";

export interface ProductCard {
  sku: string;
  name: string;
  size: string | null;
  /** null when the catalogue has no confirmed price: show "Price on request". */
  price_ngn: number | null;
  image: string | null;
  blurb: string | null;
  why_recommended: string | null;
  usage: string | null;
}

export interface OrderItem {
  sku: string;
  name: string;
  qty: number;
  unit_price_ngn: number;
  line_total_ngn: number;
}

export interface OrderView {
  status: "collecting" | "awaiting_confirmation" | "confirmed_simulated";
  items: OrderItem[];
  subtotal_ngn: number | null;
  delivery_fee_ngn: number | null;
  total_ngn: number | null;
  customer: {
    name: string | null;
    phone: string | null;
    city: string | null;
    address: string | null;
  };
  missing: string[];
  simulated_order_id: string | null;
  simulated: boolean;
  notice: string;
}

export type HandoverReason =
  | "wants_person"
  | "complaint"
  | "refund"
  | "medical_safety"
  | "cannot_answer";

export interface HandoverView {
  requested: boolean;
  reason: HandoverReason;
  summary: string;
  contact_label: string;
  simulated: boolean;
}

/** Website demo only: the reorder reminder that WOULD be sent `days` after the order. Nothing is sent. */
export interface ReminderPreview {
  sku: string;
  days: number;
  message: string;
}

export interface ChatResponse {
  session_id: string;
  reply: string;
  stage: Stage;
  cards: ProductCard[];
  quick_replies: string[];
  order: OrderView | null;
  handover: HandoverView | null;
  safety_notice: string | null;
  simulated: boolean;
  meta: { turn: number; latency_ms: number };
  /** Set on the simulated confirmation turn; show it as a labelled preview. */
  reminder_preview: ReminderPreview | null;
}

export interface PublicBusiness {
  business_id: string;
  brand_name: string;
  assistant_name: string;
  greeting: string;
  disclaimer: string;
  quick_replies: string[];
  simulated_notice: string;
}

export type AgentErrorCode =
  | "bad_request"
  | "business_not_found"
  | "message_too_long"
  | "rate_limited"
  | "daily_cap_reached"
  | "agent_unavailable"
  | "network"
  | "timeout";

export class AgentApiError extends Error {
  readonly code: AgentErrorCode;
  readonly status: number;
  /** Seconds to wait before retrying (rate_limited). */
  readonly retryAfter: number | null;

  constructor(code: AgentErrorCode, message: string, status = 0, retryAfter: number | null = null) {
    super(message);
    this.name = "AgentApiError";
    this.code = code;
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

export const BUSINESS_ID = "demo";
export const MAX_MESSAGE_CHARS = 800;
// 5 s longer than the backend's whole-request budget (REQUEST_TIMEOUT_S = 65 s, which covers
// two model attempts and the retry pause), so the browser never gives up while the server is still working.
const CHAT_TIMEOUT_MS = 70_000;
const SHORT_TIMEOUT_MS = 10_000;

const API_URL = (process.env.NEXT_PUBLIC_AGENT_API_URL ?? "").replace(/\/+$/, "");
const MOCK_ENV = process.env.NEXT_PUBLIC_AGENT_MOCK === "1";

/** True when the build is configured for the live chat (backend URL or mock env flag). */
export const CHAT_CONFIGURED = MOCK_ENV || API_URL !== "";

/** Mock mode: env flag, or `?mock=1` while running `next dev` (never in production builds). */
export function isMockMode(): boolean {
  if (MOCK_ENV) return true;
  if (process.env.NODE_ENV !== "production" && typeof window !== "undefined") {
    try {
      return new URLSearchParams(window.location.search).get("mock") === "1";
    } catch {
      return false;
    }
  }
  return false;
}

/* ---------- session id ---------- */

const SESSION_KEY = "ijoms_chat_session";
let memorySession: string | null = null;

function newSessionId(): string {
  try {
    return crypto.randomUUID();
  } catch {
    const rnd = () => Math.random().toString(36).slice(2, 10);
    return `${rnd()}${rnd()}${rnd()}`.padEnd(20, "0");
  }
}

export function getSessionId(): string {
  try {
    const existing = window.sessionStorage.getItem(SESSION_KEY);
    if (existing && /^[A-Za-z0-9_-]{16,64}$/.test(existing)) return existing;
    const fresh = newSessionId();
    window.sessionStorage.setItem(SESSION_KEY, fresh);
    return fresh;
  } catch {
    if (!memorySession) memorySession = newSessionId();
    return memorySession;
  }
}

export function resetSessionId(): string {
  memorySession = null;
  try {
    window.sessionStorage.removeItem(SESSION_KEY);
  } catch {
    /* ignore */
  }
  return getSessionId();
}

/* ---------- transport ---------- */

const FRIENDLY: Record<AgentErrorCode, string> = {
  bad_request: "Sorry, I could not read that message. Please try again.",
  business_not_found: "This demo is not available right now. Please try again later.",
  message_too_long: `That message is too long. Please keep it under ${MAX_MESSAGE_CHARS} characters.`,
  rate_limited: "You are sending messages quite fast. Please wait a moment.",
  daily_cap_reached:
    "The demo has reached its daily limit. Please talk to a person on our team, or try again tomorrow.",
  agent_unavailable: "The assistant is having a short break. Please try again in a moment.",
  network: "Could not reach the assistant. Check your internet connection and try again.",
  timeout: "The assistant took too long to answer. Please try again.",
};

const KNOWN_CODES = new Set<string>([
  "bad_request",
  "business_not_found",
  "message_too_long",
  "rate_limited",
  "daily_cap_reached",
  "agent_unavailable",
]);

function codeFromStatus(status: number): AgentErrorCode {
  switch (status) {
    case 400:
      return "bad_request";
    case 404:
      return "business_not_found";
    case 413:
      return "message_too_long";
    case 429:
      return "rate_limited";
    default:
      return "agent_unavailable";
  }
}

async function toApiError(res: Response): Promise<AgentApiError> {
  let code: AgentErrorCode = codeFromStatus(res.status);
  let message: string | null = null;
  try {
    const body = (await res.json()) as { error?: { code?: string; message?: string } };
    if (body.error?.code && KNOWN_CODES.has(body.error.code)) {
      code = body.error.code as AgentErrorCode;
    }
    if (typeof body.error?.message === "string" && body.error.message.trim()) {
      message = body.error.message;
    }
  } catch {
    /* non-JSON error body: use the friendly default */
  }
  const retryHeader = Number(res.headers.get("Retry-After"));
  const retryAfter =
    code === "rate_limited" ? (Number.isFinite(retryHeader) && retryHeader > 0 ? Math.ceil(retryHeader) : 10) : null;
  return new AgentApiError(code, message ?? FRIENDLY[code], res.status, retryAfter);
}

async function request(
  path: string,
  init: RequestInit,
  timeoutMs: number,
  outerSignal?: AbortSignal,
): Promise<Response> {
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  const onOuterAbort = () => controller.abort();
  outerSignal?.addEventListener("abort", onOuterAbort);
  try {
    const res = await fetch(`${API_URL}${path}`, { ...init, signal: controller.signal });
    if (!res.ok) throw await toApiError(res);
    return res;
  } catch (err) {
    if (err instanceof AgentApiError) throw err;
    if (outerSignal?.aborted) throw err;
    if (timedOut) throw new AgentApiError("timeout", FRIENDLY.timeout);
    throw new AgentApiError("network", FRIENDLY.network);
  } finally {
    clearTimeout(timer);
    outerSignal?.removeEventListener("abort", onOuterAbort);
  }
}

/* ---------- public client ---------- */

export interface AgentClient {
  mock: boolean;
  getPublic(signal?: AbortSignal): Promise<PublicBusiness>;
  sendMessage(message: string, signal?: AbortSignal): Promise<ChatResponse>;
  resetSession(): Promise<void>;
}

export function createAgentClient(opts: { mock: boolean }): AgentClient {
  if (opts.mock) {
    // Loaded lazily so the mock never ships in the main chat chunk.
    const mock = import("@/components/chat/mockAgent");
    return {
      mock: true,
      getPublic: async () => (await mock).mockGetPublic(),
      sendMessage: async (message) => (await mock).mockSendMessage(message, getSessionId()),
      resetSession: async () => {
        (await mock).mockReset();
        resetSessionId();
      },
    };
  }

  return {
    mock: false,
    async getPublic(signal) {
      const res = await request(
        `/v1/businesses/${encodeURIComponent(BUSINESS_ID)}/public`,
        { method: "GET", headers: { Accept: "application/json" } },
        SHORT_TIMEOUT_MS,
        signal,
      );
      return (await res.json()) as PublicBusiness;
    },
    async sendMessage(message, signal) {
      const res = await request(
        "/v1/chat",
        {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify({
            business_id: BUSINESS_ID,
            session_id: getSessionId(),
            message,
          }),
        },
        CHAT_TIMEOUT_MS,
        signal,
      );
      return (await res.json()) as ChatResponse;
    },
    async resetSession() {
      const id = getSessionId();
      try {
        await request(
          `/v1/sessions/${encodeURIComponent(id)}?business_id=${encodeURIComponent(BUSINESS_ID)}`,
          { method: "DELETE" },
          SHORT_TIMEOUT_MS,
        );
      } finally {
        // Always start a fresh local session, even if the server call failed.
        resetSessionId();
      }
    },
  };
}

/** "₦12,500" */
export function formatNaira(amount: number): string {
  const n = Math.round(amount);
  return `₦${String(Math.abs(n)).replace(/\B(?=(\d{3})+(?!\d))/g, ",")}`;
}
