"use client";

import type { HandoverView } from "@/lib/agentApi";

const REASON_LABEL: Record<HandoverView["reason"], string> = {
  wants_person: "You asked for a person",
  complaint: "Complaint",
  refund: "Refund request",
  medical_safety: "Health and safety",
  cannot_answer: "I could not answer this",
};

export function SafetyNotice({ text }: { text: string }) {
  return (
    <div
      role="note"
      className="flex max-w-md items-start gap-2.5 rounded-2xl border border-sky-200 bg-sky-50 px-3.5 py-3 text-xs leading-relaxed text-sky-950"
    >
      <span
        aria-hidden="true"
        className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-sky-600 text-[10px] font-bold text-white"
      >
        i
      </span>
      <p>{text}</p>
    </div>
  );
}

export default function HandoverBanner({ handover }: { handover: HandoverView }) {
  return (
    <section
      aria-label="Handover to a person"
      className="w-full max-w-md overflow-hidden rounded-2xl border border-amber-300 bg-amber-50 text-amber-950 shadow-sm"
    >
      <div className="flex items-center justify-between gap-2 border-b border-amber-200 px-4 py-2.5">
        <p className="text-sm font-bold">A person will take over</p>
        <span className="shrink-0 whitespace-nowrap rounded-full bg-white px-2.5 py-0.5 text-[11px] font-semibold text-amber-900 ring-1 ring-amber-300">
          {REASON_LABEL[handover.reason]}
        </span>
      </div>
      <div className="space-y-2 px-4 py-3 text-xs leading-relaxed">
        <p>
          <span className="font-semibold">Passed to: </span>
          {handover.contact_label}
        </p>
        <p>
          <span className="font-semibold">Note for the team: </span>
          {handover.summary}
        </p>
      </div>
      <p className="bg-amber-900 px-4 py-1.5 text-center text-[11px] font-bold uppercase tracking-wide text-amber-50">
        Simulated: no real person was contacted
      </p>
    </section>
  );
}
