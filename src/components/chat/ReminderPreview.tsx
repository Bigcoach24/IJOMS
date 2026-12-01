import type { ReminderPreview as ReminderPreviewData } from "@/lib/agentApi";

/** A calm, clearly labelled preview of the reorder reminder a real shop could send. Nothing is sent. */
export default function ReminderPreview({ preview }: { preview: ReminderPreviewData }) {
  return (
    <aside aria-label="Reminder preview" className="border-t border-stone-200 bg-stone-50 px-4 py-3 text-sm">
      <p className="text-[11px] font-bold uppercase tracking-wide text-stone-500">Reminder preview</p>
      <p className="mt-1 text-stone-700">In about {preview.days} days we&apos;d send:</p>
      <blockquote className="mt-2 rounded-xl border border-stone-200 bg-white px-3 py-2 text-stone-800">
        {preview.message}
      </blockquote>
      <p className="mt-2 text-[11px] text-stone-500">
        Preview only: in this demo nothing is sent. A real shop sends it only if you say yes to reminders.
      </p>
    </aside>
  );
}
