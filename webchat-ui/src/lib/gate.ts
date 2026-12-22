import type { ServiceStatus } from "@/types";

export type GateMode = "signin" | "denied" | "terms" | "maintenance" | "error";

export interface GateScreen {
  mode: GateMode;
  title: string;
  copy?: string;
  tabTitle: string;
}

const MAINTENANCE: GateScreen = {
  mode: "maintenance",
  title: "Jarvis is under maintenance",
  copy: "We’ll be back soon.",
  tabTitle: "Under maintenance · Jarvis Chat",
};

/** The screen before the chat, from the last answer about the visitor and the service's state now (null: no answer). */
export function gateScreen(asked: GateMode, status: ServiceStatus | null, owner = false): GateScreen {
  switch (asked) {
    case "maintenance":
      return MAINTENANCE;
    case "signin":
      if (!status || status.maintenance) return MAINTENANCE;
      return { mode: "signin", title: "Sign in to Jarvis", tabTitle: "Sign in · Jarvis Chat" };
    case "denied":
      if (!status || status.maintenance) return MAINTENANCE;
      return { mode: "denied", title: "That account has no access", tabTitle: "No access · Jarvis Chat" };
    case "terms":
      // The server lets the owner in, so only the others wait for the end of maintenance.
      if (status?.maintenance && !owner) return MAINTENANCE;
      return {
        mode: "terms",
        title: "Before you start",
        copy: "This is a private test, and what you do here is recorded. Read what that means and agree to continue.",
        tabTitle: "Terms of use · Jarvis Chat",
      };
    case "error":
      return { mode: "error", title: "Jarvis Chat couldn’t load", tabTitle: "Jarvis Chat" };
  }
}
