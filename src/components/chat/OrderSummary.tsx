"use client";

import { formatNaira, type OrderView, type ReminderPreview as ReminderPreviewData } from "@/lib/agentApi";
import ReminderPreview from "./ReminderPreview";

const STATUS_LABEL: Record<OrderView["status"], string> = {
  collecting: "Collecting your details",
  awaiting_confirmation: "Please check and confirm",
  confirmed_simulated: "Sample order confirmed",
};

const FIELD_LABEL: Record<string, string> = {
  name: "name",
  phone: "phone number",
  city: "delivery city",
  address: "address",
  items: "product",
  quantity: "quantity",
};

export default function OrderSummary({
  order,
  reminderPreview = null,
}: {
  order: OrderView;
  reminderPreview?: ReminderPreviewData | null;
}) {
  const confirmed = order.status === "confirmed_simulated";
  const { customer } = order;
  const details: Array<[string, string | null]> = [
    ["Name", customer.name],
    ["Phone", customer.phone],
    ["City", customer.city],
    ["Address", customer.address],
  ];

  return (
    <section
      aria-label="Sample order summary"
      className={`w-full max-w-md overflow-hidden rounded-2xl border bg-white shadow-sm ${
        confirmed ? "border-green-300" : "border-orange-200"
      }`}
    >
      <div
        className={`flex items-center justify-between gap-2 px-4 py-2.5 text-sm font-bold ${
          confirmed ? "bg-green-50 text-green-900" : "bg-orange-50 text-orange-950"
        }`}
      >
        <span className="flex items-center gap-2">
          {confirmed && (
            <span
              aria-hidden="true"
              className="flex h-5 w-5 items-center justify-center rounded-full bg-green-600 text-[11px] text-white"
            >
              ✓
            </span>
          )}
          {STATUS_LABEL[order.status]}
        </span>
        {order.simulated_order_id && (
          <span className="shrink-0 whitespace-nowrap rounded-full bg-white px-2.5 py-0.5 font-mono text-xs text-green-800 ring-1 ring-green-300">
            {order.simulated_order_id}
          </span>
        )}
      </div>

      <div className="space-y-3 p-4 text-sm">
        {order.items.length > 0 && (
          <ul className="divide-y divide-stone-100">
            {order.items.map((item) => (
              <li key={item.sku} className="flex items-start justify-between gap-3 py-1.5">
                <span className="text-stone-800">
                  {item.name} <span className="text-stone-500">x {item.qty}</span>
                </span>
                <span className="shrink-0 font-medium text-stone-900">{formatNaira(item.line_total_ngn)}</span>
              </li>
            ))}
          </ul>
        )}

        <dl className="space-y-1 text-stone-700">
          {order.subtotal_ngn !== null && (
            <div className="flex justify-between">
              <dt>Subtotal</dt>
              <dd>{formatNaira(order.subtotal_ngn)}</dd>
            </div>
          )}
          {order.delivery_fee_ngn !== null && (
            <div className="flex justify-between">
              <dt>Delivery</dt>
              <dd>{formatNaira(order.delivery_fee_ngn)}</dd>
            </div>
          )}
          {order.total_ngn !== null && (
            <div className="flex justify-between border-t border-stone-200 pt-1.5 text-base font-extrabold text-stone-900">
              <dt>Total</dt>
              <dd className="text-orange-800">{formatNaira(order.total_ngn)}</dd>
            </div>
          )}
        </dl>

        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 rounded-xl bg-stone-50 p-3 text-xs">
          {details.map(([label, value]) => (
            <div key={label} className="contents">
              <dt className="font-semibold text-stone-500">{label}</dt>
              <dd className={value ? "break-words text-stone-800" : "text-stone-400"}>{value ?? "not given yet"}</dd>
            </div>
          ))}
        </dl>

        {order.missing.length > 0 && (
          <p className="rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-900">
            <span className="font-semibold">Still needed: </span>
            {order.missing.map((m) => FIELD_LABEL[m] ?? m).join(", ")}
          </p>
        )}
      </div>

      <p
        className={`px-4 py-2 text-center text-xs font-bold uppercase tracking-wide ${
          confirmed ? "bg-green-700 text-white" : "bg-orange-950 text-orange-100"
        }`}
      >
        Simulated: no order placed, no payment taken
      </p>
      <p className="px-4 py-2 text-center text-[11px] text-stone-500">{order.notice}</p>
      {confirmed && reminderPreview && <ReminderPreview preview={reminderPreview} />}
    </section>
  );
}
