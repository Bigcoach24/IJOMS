"use client";

import { useState } from "react";
import { formatNaira, type ProductCard } from "@/lib/agentApi";

export default function ProductCardView({ card }: { card: ProductCard }) {
  const [imgFailed, setImgFailed] = useState(false);
  const showImage = card.image && !imgFailed;

  return (
    <article className="flex w-56 shrink-0 snap-start flex-col overflow-hidden rounded-2xl border border-stone-200 bg-white shadow-sm sm:w-60">
      <div className="aspect-[4/3] w-full bg-orange-50">
        {showImage ? (
          // Plain img on purpose: the image URL comes from the API and may be remote.
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={card.image ?? undefined}
            alt={`${card.name}${card.size ? `, ${card.size}` : ""}`}
            loading="lazy"
            onError={() => setImgFailed(true)}
            className="h-full w-full object-cover"
          />
        ) : (
          <div
            role="img"
            aria-label={`${card.name} (photo not available)`}
            className="flex h-full w-full items-center justify-center bg-gradient-to-br from-orange-100 to-orange-200 px-4 text-center text-xs font-semibold text-orange-900"
          >
            {card.name}
          </div>
        )}
      </div>

      <div className="flex flex-1 flex-col gap-1.5 p-3.5">
        <h3 className="text-sm font-bold leading-snug text-stone-900">{card.name}</h3>
        <p className="flex items-baseline gap-2 text-xs text-stone-600">
          {card.size && <span>{card.size}</span>}
          {card.price_ngn === null ? (
            <span className="text-xs font-semibold text-stone-500">Price on request</span>
          ) : (
            <span className="text-base font-extrabold text-orange-800">{formatNaira(card.price_ngn)}</span>
          )}
        </p>
        {card.blurb && <p className="text-xs leading-relaxed text-stone-700">{card.blurb}</p>}
        {card.why_recommended && (
          <p className="rounded-lg bg-green-50 px-2.5 py-1.5 text-xs leading-relaxed text-green-900">
            <span className="font-semibold">Why: </span>
            {card.why_recommended}
          </p>
        )}
        {card.usage && (
          <details className="group mt-auto pt-1 text-xs">
            <summary className="flex min-h-10 cursor-pointer list-none items-center justify-between rounded-lg font-semibold text-orange-800 hover:text-orange-950 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-orange-700">
              How to use
              <span aria-hidden="true" className="transition group-open:rotate-45">
                +
              </span>
            </summary>
            <p className="mt-1.5 leading-relaxed text-stone-700">{card.usage}</p>
          </details>
        )}
      </div>
    </article>
  );
}
