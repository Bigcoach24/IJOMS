/**
 * Canned agent for building and testing the chat UI with no backend.
 * Type one of the trigger words (the quick replies do this for you):
 *   oily / serum  -> product cards        order / buy   -> order being collected
 *   details       -> order summary         confirm / yes -> simulated confirmation
 *   human         -> handover              pregnant      -> safety notice + handover
 *   test limit    -> rate_limited (8s)     test cap      -> daily_cap_reached
 *   test down     -> agent_unavailable     test offline  -> network error
 */
import {
  AgentApiError,
  type ChatResponse,
  type OrderView,
  type ProductCard,
  type PublicBusiness,
} from "@/lib/agentApi";

const NOTICE = "This is a demo. No order was placed and no payment was taken.";

const PUBLIC: PublicBusiness = {
  business_id: "demo",
  brand_name: "Glow Demo Naturals",
  assistant_name: "Ada",
  greeting:
    "Hi, I'm Ada from Glow Demo Naturals, a demo assistant with sample products. Tell me your skin goal and I'll help you pick the right products.",
  disclaimer: "Sample brand and sample products. I give product guidance, not medical advice.",
  quick_replies: ["Is this good for oily skin?", "I want to buy the serum", "Do you deliver?", "Talk to a person"],
  simulated_notice: "Demo only. Nothing here is real: no orders, no payments.",
};

const SERUM_PRICE_NGN = 12500; // a number, not null: orders never hold an unknown-price item

const SERUM: ProductCard = {
  sku: "GR-SERUM-30",
  name: "Clear Balance Serum",
  size: "30 ml",
  price_ngn: SERUM_PRICE_NGN,
  image: "/products/GR-SERUM-30.svg",
  blurb: "A lightweight daily serum with niacinamide.",
  why_recommended: "Light texture that suits oily and combination skin.",
  usage: "After cleansing, apply 2 to 3 drops to the face morning and night, then moisturise.",
};

const CLEANSER: ProductCard = {
  sku: "GR-CLEANSE-150",
  name: "Gentle Gel Cleanser",
  size: "150 ml",
  price_ngn: 6500,
  image: "/products/GR-CLEANSE-150.svg",
  blurb: "A soft foaming gel for daily face washing.",
  why_recommended: "A mild first step for oily skin routines.",
  usage: null,
};

const SUNSCREEN: ProductCard = {
  sku: "GR-SPF-50",
  name: "Daily Shield SPF 50",
  size: "50 ml",
  price_ngn: 9800,
  image: "/products/does-not-exist.svg", // exercises the image fallback
  blurb: "A light sunscreen for everyday wear.",
  why_recommended: "Pairs with the serum for a simple morning routine.",
  usage: "Apply generously as the last step of your morning routine.",
};

let turn = 0;
let fallbackCount = 0;

/** Rotated so unknown messages don't get the exact same sentence every time. */
const FALLBACK_REPLIES: Array<Pick<ChatResponse, "reply" | "quick_replies">> = [
  {
    reply: "Happy to help. Is your skin mostly oily, dry, or a mix? You can also ask about delivery or how to use a product.",
    quick_replies: ["Is this good for oily skin?", "Do you deliver?", "Talk to a person"],
  },
  {
    reply: "I'm a demo, so I only know a few topics. Try asking about oily skin, buying the serum, or delivery.",
    quick_replies: ["Recommend a routine", "I want to buy the serum", "Do you deliver?"],
  },
  {
    reply: "Sorry, I didn't quite catch that. Tell me your skin type or goal and I'll suggest something from our sample range.",
    quick_replies: ["My skin is oily", "Do you deliver?", "Talk to a person"],
  },
];

function base(partial: Partial<ChatResponse> & Pick<ChatResponse, "reply">, sessionId: string): ChatResponse {
  turn += 1;
  return {
    session_id: sessionId,
    stage: "enquiry",
    cards: [],
    quick_replies: [],
    order: null,
    handover: null,
    safety_notice: null,
    simulated: true,
    meta: { turn, latency_ms: 600 + Math.round(Math.random() * 700) },
    reminder_preview: null,
    ...partial,
  };
}

function orderView(status: OrderView["status"]): OrderView {
  const filled = status !== "collecting";
  return {
    status,
    items: [
      {
        sku: SERUM.sku,
        name: SERUM.name,
        qty: 2,
        unit_price_ngn: SERUM_PRICE_NGN,
        line_total_ngn: SERUM_PRICE_NGN * 2,
      },
    ],
    subtotal_ngn: SERUM_PRICE_NGN * 2,
    delivery_fee_ngn: filled ? 2500 : null,
    total_ngn: filled ? SERUM_PRICE_NGN * 2 + 2500 : null,
    customer: {
      name: "Chidinma Okafor",
      phone: filled ? "+2348031234567" : null,
      city: filled ? "Port Harcourt" : null,
      address: filled ? "12 Aba Road, GRA" : null,
    },
    missing: filled ? [] : ["phone", "city", "address"],
    simulated_order_id: status === "confirmed_simulated" ? "SIM-K7P2QX" : null,
    simulated: true,
    notice: NOTICE,
  };
}

const delay = (ms: number) => new Promise((r) => setTimeout(r, ms));

export async function mockGetPublic(): Promise<PublicBusiness> {
  await delay(250);
  return PUBLIC;
}

export function mockReset(): void {
  turn = 0;
  fallbackCount = 0;
}

export async function mockSendMessage(message: string, sessionId: string): Promise<ChatResponse> {
  await delay(900);
  const q = message.toLowerCase();

  if (q.includes("test limit")) throw new AgentApiError("rate_limited", "You are sending messages quite fast. Please wait a moment.", 429, 8);
  if (q.includes("test cap"))
    throw new AgentApiError("daily_cap_reached", "The demo has reached its daily limit. Please talk to a person on our team, or try again tomorrow.", 503);
  if (q.includes("test down"))
    throw new AgentApiError("agent_unavailable", "The assistant is having a short break. Please try again in a moment.", 503);
  if (q.includes("test offline"))
    throw new AgentApiError("network", "Could not reach the assistant. Check your internet connection and try again.");

  if (q.includes("pregnan") || q.includes("rash") || q.includes("reaction")) {
    return base(
      {
        reply: "I'm sorry to hear that. For something like this it is best to speak to a doctor. I have asked a person on the team to follow up.",
        safety_notice:
          "I can't give medical advice. If you have a reaction or a health concern, please stop using the product and speak to a doctor or pharmacist.",
        handover: {
          requested: true,
          reason: "medical_safety",
          summary: "Customer mentioned a possible skin reaction. No products were recommended. Needs a human follow-up.",
          contact_label: "Demo support team (sample)",
          simulated: true,
        },
      },
      sessionId,
    );
  }

  if (q.includes("human") || q.includes("person") || q.includes("agent") || q.includes("refund")) {
    return base(
      {
        reply: "Of course. I'll pass this chat to a person on the team so you don't have to repeat yourself.",
        handover: {
          requested: true,
          reason: q.includes("refund") ? "refund" : "wants_person",
          summary: "Customer asked to speak to a person. They were looking at the Clear Balance Serum. Phone and address are still missing.",
          contact_label: "Demo support team (sample)",
          simulated: true,
        },
      },
      sessionId,
    );
  }

  if (q.includes("confirm") || q === "yes" || q.startsWith("yes ")) {
    return base(
      {
        reply: "Done. Your sample order is confirmed. Remember this is only a demo.",
        stage: "order_confirmed_simulated",
        order: orderView("confirmed_simulated"),
        reminder_preview: {
          sku: SERUM.sku,
          days: 60,
          message:
            "Hi Chidinma, it's Ada from Glow Demo Naturals. It's been about 9 weeks since your Clear Balance Serum, so you may be running low soon. Would you like to reorder? Just reply here whenever you're ready. Reply STOP any time to stop these messages.",
        },
        quick_replies: ["Start again"],
      },
      sessionId,
    );
  }

  if (q.includes("detail") || q.includes("my name")) {
    return base(
      {
        reply: "Thank you, I have everything. Please check the summary and tell me if I should confirm it.",
        stage: "intended_purchase",
        order: orderView("awaiting_confirmation"),
        quick_replies: ["Yes, confirm", "Change quantity", "Talk to a person"],
      },
      sessionId,
    );
  }

  if (q.includes("order") || q.includes("buy") || q.includes("want")) {
    return base(
      {
        reply: "Lovely choice. I have 2 Clear Balance Serum for you. What phone number, delivery city and address should I use?",
        stage: "intended_purchase",
        order: orderView("collecting"),
        quick_replies: ["My details: Port Harcourt, 12 Aba Road, 0803 123 4567", "Change quantity", "Talk to a person"],
      },
      sessionId,
    );
  }

  if (q.includes("oily") || q.includes("serum") || q.includes("recommend") || q.includes("routine")) {
    return base(
      {
        reply: "For oily skin a light, simple routine works well. Here are three products from our range that fit.",
        cards: [SERUM, CLEANSER, SUNSCREEN],
        quick_replies: ["I want to buy the serum", "How do I use it?", "Do you deliver?"],
      },
      sessionId,
    );
  }

  if (q.includes("deliver")) {
    return base(
      {
        reply: "Yes. We deliver to Port Harcourt, Oyigbo, Lagos and Abuja. Which city are you in?",
        quick_replies: ["Port Harcourt", "Lagos", "Abuja"],
      },
      sessionId,
    );
  }

  const fallback = FALLBACK_REPLIES[fallbackCount % FALLBACK_REPLIES.length];
  fallbackCount += 1;
  return base({ ...fallback }, sessionId);
}
