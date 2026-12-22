import * as React from "react";
import { DiagnosticsSkeleton } from "@/components/ui/skeleton";
import { NBSP, describeTimings, formatDiskQuota, formatDiskSize, formatGiB, numberFormat } from "@/lib/api";
import { cn } from "@/lib/utils";
import type { ContextState, DiagnosticsData } from "@/types";

export interface DiagnosticsProps {
  data: DiagnosticsData | null;
  errorText: string;
  contextState: ContextState | null;
  compaction?: string;
}

function Fact({ label, value, bad, sub, meter }: {
  label: string;
  value: React.ReactNode;
  bad?: boolean;
  sub?: string;
  meter?: { value: number; max: number } | null;
}) {
  const share = meter && meter.max > 0 ? Math.min(100, Math.round((meter.value / meter.max) * 100)) : null;
  return (
    <div className="fact">
      <dt>{label}</dt>
      <dd>
        <span className={cn("tabular-nums", bad && "font-medium text-error-text")}>{value}</span>
        {sub ? <span className="setting-about">{sub}</span> : null}
        {share !== null ? <span className="usage-track" aria-hidden="true"><span style={{ width: `${share}%` }} /></span> : null}
      </dd>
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

const sentence = (words: string) => (words ? words[0].toUpperCase() + words.slice(1) : "Unknown");

function listed(items: (string | false | undefined)[]) {
  const kept = items.filter((item): item is string => Boolean(item));
  return sentence(kept.length > 1 ? `${kept.slice(0, -1).join(", ")} and ${kept.at(-1)}` : kept.join(""));
}

/** A processor: how busy it is and how warm. Busy is normal while Jarvis replies, so it is never an alarm. */
function busyWords(part: { percent?: number | null; temp_c?: number | null; name?: string }, digits = 0) {
  if (typeof part.percent !== "number") return part.name || "Available";
  const heat = typeof part.temp_c === "number" ? `, ${Math.round(part.temp_c)}${NBSP}°C` : "";
  return `${part.percent.toFixed(digits)}%${heat}`;
}

export function DiagnosticsSettings({ data, errorText, contextState, compaction }: DiagnosticsProps) {
  if (!data) return errorText ? <p role="alert" className="text-sm text-error-text">{errorText}</p> : <DiagnosticsSkeleton />;
  const { model, line, speech, hardware, workspace, recorded } = data;
  const cpu = hardware?.cpu;
  const gpu = hardware?.gpu;
  const ram = hardware?.ram;
  const vram = gpu?.vram_total ? { used: gpu.vram_used, total: gpu.vram_total } : null;
  const memory = (used: number | null | undefined, total: number) =>
    typeof used === "number" ? `${formatGiB(used)} of ${formatGiB(total)}` : formatGiB(total);
  const cores = [cpu?.cores ? `${cpu.cores}${NBSP}cores` : "", cpu?.threads ? `${cpu.threads}${NBSP}threads` : ""].filter(Boolean).join(", ");
  return (
    <div className="settings-groups">
      <Facts title="Model">
        <Fact label="Name" value={model.reachable ? model.name || "Unknown" : "The model server isn’t answering"} bad={!model.reachable} />
        {model.reachable ? <Fact label="State" bad={model.state === "failed"} value={`${sentence(model.state)}, answered in ${model.latency_ms ?? 0}${NBSP}ms`} /> : null}
        <Fact label="Requests" value={`${line.running} of ${line.slots} running, ${line.waiting} waiting`}
          sub={line.mine_running ? "Yours is running." : line.place ? `Yours is number ${line.place} in line.` : undefined} />
        {line.last?.reply_s !== undefined ? <Fact label="Your last reply" value={describeTimings(line.last)} /> : null}
        {model.context ? (
          <Fact label="Context" value={contextState?.window
            ? `${contextState.estimated && contextState.used > 0 ? "about " : ""}${numberFormat.format(contextState.used)} of ${numberFormat.format(model.context)} tokens`
            : `${numberFormat.format(model.context)} tokens`}
            sub={compaction ? `Last compaction: ${compaction}` : undefined}
            meter={contextState?.window ? { value: contextState.used, max: model.context } : null} />
        ) : null}
        <Fact label="Reads images" value={model.vision ? "Yes" : "No"} />
      </Facts>
      <Facts title="Speech">
        <Fact label="Listening" value={speech.transcribe ? speech.transcribe_model || "Available" : "Unavailable"} bad={!speech.transcribe}
          sub={speech.transcribe && speech.transcribe_fallback ? `Fallback: ${speech.transcribe_fallback}` : undefined} />
        <Fact label="Speaking" value={speech.speak ? "Available" : "Unavailable"} bad={!speech.speak} />
      </Facts>
      {hardware || workspace ? (
        <Facts title="Hardware">
          {cpu ? <Fact label="CPU" value={busyWords(cpu, 1)} sub={[typeof cpu.percent === "number" ? cpu.name : "", cores].filter(Boolean).join(", ")}
            meter={typeof cpu.percent === "number" ? { value: cpu.percent, max: 100 } : null} /> : null}
          {ram?.total ? <Fact label="RAM" value={memory(ram.used, ram.total)} meter={typeof ram.used === "number" ? { value: ram.used, max: ram.total } : null} /> : null}
          {gpu ? <Fact label="GPU" value={busyWords(gpu)} sub={typeof gpu.percent === "number" ? gpu.name || undefined : undefined}
            meter={typeof gpu.percent === "number" ? { value: gpu.percent, max: 100 } : null} /> : null}
          {vram ? <Fact label="VRAM" value={memory(vram.used, vram.total)} meter={typeof vram.used === "number" ? { value: vram.used, max: vram.total } : null} /> : null}
          {workspace ? <Fact label="Your files" value={workspace.used === null ? formatDiskSize(workspace.size) : formatDiskQuota(workspace.used, workspace.size, " of ")}
            meter={workspace.used === null ? null : { value: workspace.used, max: workspace.size }} /> : null}
        </Facts>
      ) : null}
      <Facts title="About">
        <Fact label="Kept on the server" value={listed(["messages", recorded.images && "attached images", "replies", "steps", recorded.speech && "voice recordings", recorded.speech && "spoken replies"])} />
        <Fact label="Terms of use" value={`Version ${data.terms}, accepted`} />
        <Fact label="Jarvis version" value={data.version} />
      </Facts>
    </div>
  );
}
