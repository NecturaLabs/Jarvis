import { artifact_category } from "@contracts/choices.json";
import { optionsOf } from "@/lib/choices";
import type { ArtifactCategory, ArtifactItem } from "@/types";

export type ArtifactOrder = "recent" | "name" | "size";

export const ARTIFACT_KINDS = optionsOf(artifact_category);

const names = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

export const artifactTitle = (item: Pick<ArtifactItem, "share" | "name">) => item.share.title || item.name;

/** The list as it is shown: what matches the words, in its title or file name, of one type or of all. */
export function artifactRows(items: readonly ArtifactItem[], query: string, category: ArtifactCategory | "", order: ArtifactOrder) {
  const term = query.trim().toLocaleLowerCase();
  return items
    .filter((item) => (!category || item.category === category)
      && (artifactTitle(item).toLocaleLowerCase().includes(term) || item.name.toLocaleLowerCase().includes(term)))
    .sort((a, b) => (order === "recent" ? b.mtime - a.mtime : order === "size" ? b.size - a.size : 0)
      || names.compare(artifactTitle(a), artifactTitle(b)));
}
