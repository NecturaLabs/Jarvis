import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { WhitelistView } from "../src/components/Dialogs";
import type { AccessEntry } from "../src/types";

const entry: AccessEntry = {
  provider:"google", id:"a".repeat(64), label:"Alex", avatar:"", owner:false, active:true,
  invited_at:null, joined_at:null, last_seen_at:null, last_activity_at:null, last_activity:"",
  linked_providers:["google","discord"],
};

function directory(entries: AccessEntry[]) {
  return renderToStaticMarkup(<WhitelistView data={{entries, providers:{google:true, discord:true}}}
    loading={false} refreshing={false} recentLabels={{}} statusText="" statusTone=""
    onRefresh={()=>{}} onDismissStatus={()=>{}} onAllow={async()=>false} onRevoke={async()=>false} />);
}

test("the directory leads with people and defers IDs, removal and the approval form", () => {
  const html=directory([entry]);
  expect(html).toContain("Add person");
  expect(html).toContain('aria-label="Actions for Alex"');
  expect(html).toContain("Members");
  expect(html).not.toContain("Last activity");
  expect(html).not.toContain("Google email hash");
  expect(html).toContain('aria-expanded="false"');
  expect(html).toContain("Alex");
  expect(html).toContain("Google");
  expect(html).toContain("Discord");
  expect(html).not.toContain("sha256:");
  expect(html).not.toContain('id="whitelist-account"');
  expect(html).not.toContain("Revoke access for Alex");
  expect(html).not.toContain('role="dialog"');
});

test("unnamed pending invitations are distinguishable in their own group", () => {
  const html=directory(["3412", "7589"].map(suffix=>({...entry,id:"b".repeat(60)+suffix,
    label:"",active:false,linked_providers:[]})));
  expect(html).toContain("Pending invites");
  expect(html).not.toContain("Awaiting sign-in");
  expect(html).not.toContain("Not yet");
  expect(html).toContain("3412");
  expect(html).toContain("7589");
  expect(html).not.toContain("bbbbbbbb");
});
