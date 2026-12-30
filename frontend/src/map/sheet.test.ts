import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("./map", () => ({ map: { on: vi.fn(), invalidateSize: vi.fn() } }));

import { initSheet, snapTo } from "./sheet";

describe("mobile sheet", () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div id="dock"><div id="sheet"><button id="sheet-handle"></button><div id="sheet-scroll"></div></div>
      <aside id="panel"></aside><div id="route-bar"></div></div>`;
    window.matchMedia = vi.fn(() => ({ matches: true, addEventListener: vi.fn() })) as never;
    window.innerHeight = 640;
    initSheet();
  });

  it("pads the bottom by the top offset so the scroll region stays on screen", () => {
    const sheet = document.getElementById("sheet")!;
    expect(document.getElementById("panel")!.parentElement!.id).toBe("sheet-scroll");
    snapTo("half");
    expect(sheet.style.paddingBottom).toBe("332.8px");
    expect(sheet.style.transform).toBe("translateY(332.8px)");
  });
});
