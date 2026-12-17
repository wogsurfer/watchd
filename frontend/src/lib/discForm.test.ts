import { describe, expect, it } from "vitest";
import { count, ratingLabel, sameDisc, today } from "./collection/discForm";

describe("disc pop-ups", () => {
  it("splits the ratings board from the rating", () => {
    expect(ratingLabel("MPAAPG-13")).toEqual({ board: "MPAA", label: "MPAA PG-13" });
    expect(ratingLabel("AOFLCMA15+")).toEqual({ board: "AOFLC", label: "AOFLC MA15+" });
    expect(ratingLabel("FSK18")).toEqual({ board: "Others", label: "FSK 18" });
    expect(ratingLabel("Exempt")).toEqual({ board: "Others", label: "Exempt" });
  });

  it("matches a wish by format and barcode", () => {
    const wish = { format: "Blu-ray", barcode: "0883929123456" };
    expect(sameDisc(wish, "Blu-ray")).toBe(true);
    expect(sameDisc(wish, "", "883929123456")).toBe(true);
    expect(sameDisc(wish, "4K UHD")).toBe(false);
    expect(sameDisc(wish, "Blu-ray", "111")).toBe(false);
  });

  it("uses the device's own date and plain plurals", () => {
    expect(today(new Date(2026, 0, 5, 23, 59))).toBe("2026-01-05");
    expect([count(1, "disc"), count(1200, "disc")]).toEqual(["1 disc", "1,200 discs"]);
  });
});
