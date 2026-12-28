import { render } from "@testing-library/react";
import { createElement, Fragment } from "react";
import { expect, it, vi } from "vitest";
import { ListField, TextField } from "../components/ui/field";

// Tailwind drops a class it doesn't know without a word, so a name the theme no longer defines
// would leave plain text, or a field with no edge.
const COLORED =
  "bg|text|border(?:-[trblxyse])?|divide|outline|ring|ring-offset|shadow|fill|stroke|accent|caret|placeholder|decoration|from|via|to";
const PALETTE =
  "slate|gray|zinc|neutral|stone|mauve|olive|mist|taupe|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose";
const OLD = new RegExp(
  "(?<![\\w-])(?:" +
    `(?:${COLORED})-(?:surface|canvas|muted|border|subtle|black|white)` +
    `|[a-z][a-z-]*-(?:${PALETTE})-\\d+` +
    "|text-(?:xs|sm|base|lg|[2-9]?xl)" +
    "|bg-ink" + // still a color, but nearly white in dark mode, under a main button's white words
    ")(?![\\w-])",
  "g",
);

const oldClasses = (source: string) => source.match(OLD) ?? [];

const screens = Object.entries(
  import.meta.glob<string>(["../**/*.tsx", "!../**/*.test.tsx"], {
    query: "?raw",
    import: "default",
    eager: true,
  }),
);

it("knows an old class name from a new one", () => {
  const old =
    "bg-surface hover:bg-subtle divide-border border-t-border text-muted bg-canvas/50 text-xs lg:text-2xl bg-red-600 inset-ring-red-600 text-shadow-red-600 drop-shadow-red-600 text-white bg-ink/40";
  expect(oldClasses(old)).toHaveLength(old.split(" ").length);
  expect(
    oldClasses("text-ink-muted bg-accent-subtle border border-b border-line text-small text-ink"),
  ).toEqual([]);
});

it("uses only the theme's class names in every screen", () => {
  expect(screens.map(([file]) => file)).toContain("../auth/SignIn.tsx");
  const found = screens.flatMap(([file, source]) =>
    oldClasses(source).map((name) => `${file}: ${name}`),
  );
  expect(found, `${found.length} old class names`).toEqual([]);
});

it("light stays light where a browser darkens pages by itself", async () => {
  // Read from the disk: Vitest empties a CSS file that's imported, even as text.
  const { readFileSync } = await vi.importActual<{
    readFileSync: (path: string, encoding: "utf8") => string;
  }>("node:fs");
  const theme = readFileSync("src/theme/duckets-theme.css", "utf8");
  const schemes = [...theme.matchAll(/^\s*color-scheme:\s*([^;]+);/gm)].map(([, value]) => value);
  expect(schemes).toEqual(["light only", "dark"]);
});

// A border class that sets anything but a width above 0 or a line style: no edge, or another color.
const OTHER_EDGE = /(?<![\w-])border-(?!(?:[a-z]{1,2}-)?[1-9]|(?:solid|dashed|dotted|double)\b)/;

// The shared field's edge also changes color while it's typed in, and while it's wrong.
const EDGES = ["border-field-line", "focus:border-focus-ring", "aria-invalid:border-danger"];

const hasEdge = (names: string[]) =>
  ["border", "border-field-line", "bg-card"].every((name) => names.includes(name)) &&
  !names.some((name) => !EDGES.includes(name) && OTHER_EDGE.test(name));

it("knows a field with an edge from one without", () => {
  const edge = ["border", "bg-card", ...EDGES];
  expect(hasEdge(edge)).toBe(true);
  for (const name of ["border", "border-field-line", "bg-card"]) {
    expect(hasEdge(edge.filter((other) => other !== name)), `without ${name}`).toBe(false);
  }
  for (const name of [
    "border-0",
    "border-none",
    "border-transparent",
    "border-line",
    "focus:border-transparent",
    "focus:border-line",
    "aria-invalid:border-line",
    "hover:border-danger",
  ]) {
    expect(hasEdge([...edge, name]), `with ${name}`).toBe(false);
  }
});

const SHARED = "../components/ui/field.tsx";
const rawFields = (source: string) => [
  ...source.matchAll(/<(?:input|select|textarea)\b(?:[^<]*?\sclassName="([^"]*)")?/g),
];

// A radio button fills its label, which has the edge. The chosen one's edge is the accent.
const radioEdge = (source: string, field: RegExpMatchArray) => {
  const [tag = ""] = /^<input\b[^<]*?type="radio"[^<]*?\/>/.exec(source.slice(field.index)) ?? [];
  if (!tag) return undefined;
  const before = source.slice(0, field.index);
  const label = before.slice(before.lastIndexOf("<label"));
  return (/^<label\b[^<]*?\sclassName="([^"]*)"/.exec(label)?.[1] ?? "").replace(
    /(?<!\S)has-checked:border-accent(?!\S)/,
    "",
  );
};

it("looks for a radio button's edge on its label, and no other field's", () => {
  const edge = "border border-field-line bg-card";
  const read = (source: string) => radioEdge(source, rawFields(source)[0]);
  expect(read(`<label className="${edge}"><input type="radio" /></label>`)).toBe(edge);
  expect(read(`<label className="${edge}">A</label><label><input type="radio" /></label>`)).toBe("");
  expect(read(`<label className="${edge}"><input type="checkbox" /></label>`)).toBeUndefined();
});

it("gives every field an edge that shows", () => {
  // Every field is read, and only its own tag: one without plain-text classes has none here.
  const fields = screens
    .filter(([file]) => file !== SHARED)
    .flatMap(([file, source]) =>
      rawFields(source).map((field) => ({
        file,
        classes: radioEdge(source, field) ?? field[1] ?? "",
      })),
    );
  const faint = fields.filter(({ classes }) => !hasEdge(classes.split(/\s+/)));
  expect(faint, `${faint.length} of ${fields.length} fields`).toEqual([]);
});

it("gives the shared fields the same edge", () => {
  const { container } = render(
    createElement(
      Fragment,
      null,
      createElement(TextField, {
        id: "text",
        label: "Text",
        error: "Wrong",
        clearError: () => undefined,
      }),
      createElement(ListField, { id: "list", label: "List" }),
    ),
  );
  const fields = [...container.querySelectorAll("input, select, textarea")];
  // One for every tag in the file, so a new kind of field can't be missed.
  const source = screens.find(([file]) => file === SHARED)![1];
  expect(fields).toHaveLength(rawFields(source).length);
  expect(fields.filter((field) => !hasEdge([...field.classList]))).toEqual([]);
});
