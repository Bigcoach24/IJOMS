"use client";

import { useSyncExternalStore } from "react";
import SkincareDemo from "@/components/SkincareDemo";
import { CHAT_CONFIGURED, isMockMode } from "@/lib/agentApi";
import LiveChat from "./LiveChat";

type Mode = "live" | "mock" | "fallback";

const subscribe = () => () => {};
// Server and hydration render use the build-time env only; the client then
// re-checks (dev-only ?mock=1) without a hydration mismatch.
const serverMode = (): Mode => (CHAT_CONFIGURED ? (isMockMode() ? "mock" : "live") : "fallback");
const clientMode = (): Mode => (isMockMode() ? "mock" : CHAT_CONFIGURED ? "live" : "fallback");

/** Live chat when configured (or in mock mode), otherwise the old scripted demo. */
export default function DemoSwitch() {
  const mode = useSyncExternalStore(subscribe, clientMode, serverMode);
  if (mode === "fallback") return <SkincareDemo />;
  return <LiveChat mock={mode === "mock"} />;
}
