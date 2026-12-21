// Shared by the pop-ups that add or change discs with a few quick fields
// (QuickDisc, AddSeveral and EditSeveral).

export interface Wish {
  tmdb_id: number;
  format: string | null;
  barcode: string | null;
  package: string | null;
  audience_rating: string | null;
  seen_in_cinema: string | null;
  disc_release_date: string | null;
  [key: string]: string | number | null;
}
export interface QuickOptions {
  values: Record<string, string[]>;
  defaults: Record<string, string | null>;
  wishes: Wish[];
}

export const CINEMA = ["Yes", "No", "Not Applicable"];
const BOARDS = /^(MPAA|BBFC|AOFLC|CMPRS|FSK|IFR)(.+)$/;
const MAIN_BOARDS = ["MPAA", "BBFC", "AOFLC"];

/** An audience rating is stored run together with its board ("MPAAPG-13"). */
export function ratingLabel(value: string): { board: string; label: string } {
  const m = BOARDS.exec(value);
  return { board: m && MAIN_BOARDS.includes(m[1]) ? m[1] : "Others", label: m ? `${m[1]} ${m[2]}` : value };
}

const bare = (code?: string | null) => (code ?? "").trim().replace(/^0+/, "");

/** Whether a disc is the one wished for; the server decides the same way
 *  (same_disc in routers/physical.py). */
export function sameDisc(wish: Pick<Wish, "format" | "barcode">, format?: string | null, barcode?: string | null): boolean {
  if (format && wish.format && format !== wish.format) return false;
  return !(bare(barcode) && bare(wish.barcode) && bare(barcode) !== bare(wish.barcode));
}

/** Today on this device, as a date field wants it. */
export function today(now = new Date()): string {
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
}

/** "1 film", "3 films". */
export const count = (n: number, word: string) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;

export function fillSelect(el: HTMLSelectElement, key: string, values: string[], on?: string | null, blank = "Choose") {
  // The server lists the most used first; stores are easier to find by name.
  if (key === "store") values = [...values].sort((a, b) => a.localeCompare(b, "en", { sensitivity: "base" }));
  el.replaceChildren(new Option(blank, ""));
  if (key !== "audience_rating") el.append(...values.map((v) => new Option(v, v)));
  else {
    for (const board of [...MAIN_BOARDS, "Others"]) {
      const mine = values.filter((v) => ratingLabel(v).board === board);
      if (!mine.length) continue;
      const group = document.createElement("optgroup");
      group.label = board;
      group.append(...mine.map((v) => new Option(ratingLabel(v).label, v)));
      el.append(group);
    }
  }
  el.value = on ?? "";
}

export async function quickOptions(tmdbIds: number[] = []): Promise<QuickOptions> {
  const res = await fetch(`/api/proxy/physical/quick-options?${new URLSearchParams(tmdbIds.map((id) => ["tmdb_id", String(id)]))}`);
  if (!res.ok) throw new Error("Couldn't load the options");
  return res.json();
}
