import type { Metadata } from "next";
import Link from "next/link";

// DRAFT. Not linked from the site and kept out of search engines until the client approves the wording
// and fills in the [BRACKETS]. Source of truth: docs/agent/PRIVACY_AND_CONSENT.md (section 4.2).
export const metadata: Metadata = {
  title: "Privacy notice | IJOMS Systems",
  description: "How IJOMS Systems uses information from the demo chat and the free audit form.",
  robots: { index: false, follow: false },
};

function Fill({ children }: { children: React.ReactNode }) {
  return (
    <mark className="rounded bg-amber-100 px-1 py-0.5 font-medium text-amber-900">[{children}]</mark>
  );
}

export default function PrivacyPage() {
  return (
    <main className="mx-auto max-w-2xl px-4 py-12 sm:px-6 sm:py-16">
      <Link
        href="/"
        className="text-sm font-semibold text-orange-800 underline-offset-4 hover:underline"
      >
        ← Back to IJOMS Systems
      </Link>

      <div
        role="note"
        className="mt-6 rounded-2xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-950"
      >
        <strong>Draft for approval.</strong> This notice is not final until the highlighted details are filled
        in and the wording has been approved.
      </div>

      <h1 className="mt-8 text-3xl font-extrabold tracking-tight text-stone-900 sm:text-4xl">
        Privacy notice
      </h1>
      <p className="mt-2 text-sm text-stone-600">
        IJOMS Systems · Last updated: <Fill>date</Fill>
      </p>

      <div className="mt-8 space-y-8 text-base leading-relaxed text-stone-800">
        <section>
          <h2 className="text-xl font-bold text-stone-900">Who we are</h2>
          <p className="mt-2">
            IJOMS Systems, <Fill>registered name and address</Fill>, <Fill>contact email</Fill>. We decide
            how the information described below is used.
          </p>
        </section>

        <section>
          <h2 className="text-xl font-bold text-stone-900">The demo chat</h2>
          <p className="mt-2">
            The chat on this site is a demonstration with a fictional brand. If you type into it, we process
            your messages to give you replies. Your messages are sent to Google (Gemini) to write each reply,
            and Google processes them outside Nigeria.
          </p>
          <ul className="mt-3 list-disc space-y-1.5 pl-5">
            <li>We keep a chat in memory for up to 2 hours, and you can delete it sooner with the Reset button.</li>
            <li>We do not store the text of your messages in our logs.</li>
            <li>
              We remove card, BVN, NIN, PIN and one-time-code numbers if you type them, and we do not keep
              phone numbers in the chat history.
            </li>
            <li>The chat does not use cookies.</li>
          </ul>
          <p className="mt-3">
            Please do not type your real name, phone number, address or any health information. No order is
            placed and no payment is taken.
          </p>
        </section>

        <section>
          <h2 className="text-xl font-bold text-stone-900">The free audit form</h2>
          <p className="mt-2">
            If you submit the form, we use your name, business name, WhatsApp number, Instagram link and
            answers only to contact you about your free automation audit and to prepare it. We receive it by
            email through our form provider (Web3Forms) and keep it for <Fill>period, for example 12 months</Fill>{" "}
            unless you ask us to delete it sooner.
          </p>
        </section>

        <section>
          <h2 className="text-xl font-bold text-stone-900">Why we may do this</h2>
          <p className="mt-2">You choose to type or submit it, and you can stop at any time.</p>
        </section>

        <section>
          <h2 className="text-xl font-bold text-stone-900">Your rights</h2>
          <p className="mt-2">
            You can ask to see, correct or delete your information, object to its use, or withdraw your
            consent, by emailing <Fill>contact email</Fill>. You can also complain to the Nigeria Data
            Protection Commission.
          </p>
        </section>

        <section>
          <h2 className="text-xl font-bold text-stone-900">Who else handles your information</h2>
          <p className="mt-2">
            Google (replies in the demo chat), Fly.io (runs the chat server), Cloudflare (hosts this website)
            and Web3Forms (delivers the audit-form email).
          </p>
        </section>

        <section>
          <h2 className="text-xl font-bold text-stone-900">Changes</h2>
          <p className="mt-2">We will update this page and its date if anything changes.</p>
        </section>
      </div>
    </main>
  );
}
