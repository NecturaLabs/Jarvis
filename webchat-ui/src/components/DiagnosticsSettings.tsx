import * as React from "react";
import { Check, CircleHelp, CircleX, LoaderCircle, TriangleAlert } from "lucide-react";
import { DiagnosticsSkeleton } from "@/components/ui/skeleton";
import { NBSP, formatGiB, numberFormat } from "@/lib/api";
import { cn, keepUnits } from "@/lib/utils";
import type { ContextState, DiagnosticsData } from "@/types";

export interface DiagnosticsProps {
  data: DiagnosticsData | null;
  errorText: string;
  contextState: ContextState | null;
  compaction?: string;
}

function Fact({ label, value, bad, sub }: {
  label: string;
  value: React.ReactNode;
  bad?: boolean;
  sub?: string;
}) {
  return (
    <div className="fact">
      <dt>{label}</dt>
      <dd>
        <span className={cn("tabular-nums", bad && "font-medium text-error-text")}>{value}</span>
        {sub ? <span className="setting-about">{sub}</span> : null}
      </dd>
    </div>
  );
}

/** How hard a part of the machine works, in the three steps its bar is coloured by. */
export const loadOf = (percent: number) => (percent >= 90 ? "high" : percent >= 70 ? "mid" : "low");

/** Something that fills up: its share at a glance, and what it is out of beneath. Only a machine's bar takes a load's colour. */
function Meter({ label, percent, value, about, machine }: {
  label: string;
  /** Null when it could not be read; the bar is then left out. */
  percent: number | null;
  value?: string;
  about?: string;
  machine?: boolean;
}) {
  const share = percent === null ? null : Math.min(100, Math.max(0, percent));
  return (
    <div className="meter">
      <dt>{label}</dt>
      <dd>{value ?? (share === null ? "Not measured" : `${Math.round(share)}%`)}</dd>
      {share === null ? null : (
        <dd className="usage-track" aria-hidden="true"><span data-load={machine ? loadOf(share) : undefined} style={{ width: `${share}%` }} /></dd>
      )}
      {about ? <dd className="setting-about">{about}</dd> : null}
    </div>
  );
}

function Facts({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section>
      <h4 className="setting-group">{title}</h4>
      <dl className="m-0">{children}</dl>
    </section>
  );
}

const sentence = (words: string) => words.charAt(0).toUpperCase() + words.slice(1);

function listed(items: (string | false | undefined)[]) {
  const kept = items.filter((item): item is string => Boolean(item));
  return sentence(kept.length > 1 ? `${kept.slice(0, -1).join(", ")} and ${kept.at(-1)}` : kept.join(""));
}

const SERVICES: Record<DiagnosticsData["services"][number]["id"], string> = {
  web: "Jarvis Web", model: "AI model", search: "Web search", hearing: "Speech to text", voice: "Spoken replies", wake: "Wake word",
};
const STATES = {
  available: { word: "Available", Icon: Check },
  starting: { word: "Starting", Icon: LoaderCircle },
  backup: { word: "On backup", Icon: TriangleAlert },
  unavailable: { word: "Unavailable", Icon: CircleX },
  unknown: { word: "Unknown", Icon: CircleHelp },
};

/** What Jarvis Web runs on, and whether each part works. When Jarvis stops answering, only that is known. */
function Core({ services, stale }: { services: DiagnosticsData["services"]; stale: boolean }) {
  return (
    <section className="meters">
      <h4 className="setting-group">Core</h4>
      <dl className="services">
        {services.map(({ id, state }) => {
          const shown = !stale ? state : id === "web" ? "unavailable" : "unknown";
          const { word, Icon } = STATES[shown];
          return <div key={id}><dt>{SERVICES[id]}</dt><dd className="state" data-state={shown}><Icon aria-hidden="true" />{word}</dd></div>;
        })}
      </dl>
    </section>
  );
}

const percentOf = (part: { percent?: number | null }) => (typeof part.percent === "number" ? part.percent : null);
const shareOf = (used: number | null | undefined, total: number) => (typeof used === "number" ? (used / total) * 100 : null);
const heat = (part: { temp_c?: number | null }) => (typeof part.temp_c === "number" ? `${Math.round(part.temp_c)}${NBSP}°C` : "");
const memory = (used: number | null | undefined, total: number) =>
  typeof used === "number" ? `${formatGiB(used)} of ${formatGiB(total)}` : formatGiB(total);
const joined = (...parts: (string | undefined)[]) => parts.filter(Boolean).join(", ");

function Hardware({ cpu, ram, gpu }: NonNullable<DiagnosticsData["hardware"]>) {
  return (
    <section className="meters">
      <h4 className="setting-group">Hardware</h4>
      <dl>
        {cpu ? <Meter machine label="CPU" percent={percentOf(cpu)}
          about={joined(cpu.name, cpu.cores ? `${cpu.cores}${NBSP}cores` : "", heat(cpu))} /> : null}
        {ram?.total ? <Meter machine label="RAM" percent={shareOf(ram.used, ram.total)} about={memory(ram.used, ram.total)} /> : null}
        {gpu ? <Meter machine label="GPU" percent={percentOf(gpu)} about={joined(gpu.name, heat(gpu))} /> : null}
        {gpu?.vram_total ? <Meter machine label="VRAM" percent={shareOf(gpu.vram_used, gpu.vram_total)} about={memory(gpu.vram_used, gpu.vram_total)} /> : null}
      </dl>
    </section>
  );
}

export function DiagnosticsSettings({ data, errorText, contextState, compaction }: DiagnosticsProps) {
  if (!data) return errorText ? <p role="alert" className="text-sm text-error-text">{errorText}</p> : <DiagnosticsSkeleton />;
  const { context, services, hardware, recorded } = data;
  const used = contextState?.window ? contextState.used : null;
  return (
    <div className="settings-groups">
      <Core services={services} stale={Boolean(errorText)} />
      {hardware ? <Hardware {...hardware} /> : null}
      {context && used !== null ? (
        <section>
          <h4 className="setting-group">This chat</h4>
          <dl className="m-0"><Meter label="Context" percent={(used / context) * 100}
            value={`${contextState?.estimated && used > 0 ? "About " : ""}${numberFormat.format(used)} of ${numberFormat.format(context)}${NBSP}tokens`}
            about={compaction ? keepUnits(`Last compaction: ${compaction}`) : undefined} /></dl>
        </section>
      ) : null}
      <Facts title="About">
        <Fact label="Jarvis version" value={data.version} />
        <Fact label="Terms of use" value={`${data.terms}, accepted`} />
        <Fact label="Recorded" value={listed(["messages", recorded.images && "attached images", "replies", "steps", recorded.speech && "voice recordings", recorded.speech && "spoken replies"])} />
      </Facts>
    </div>
  );
}
