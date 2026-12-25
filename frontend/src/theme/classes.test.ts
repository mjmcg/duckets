import { expect, it } from "vitest";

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

// A border class that sets anything but a width above 0 or a line style: no edge, or another color.
const OTHER_EDGE = /(?<![\w-])border-(?!(?:[a-z]{1,2}-)?[1-9]|(?:solid|dashed|dotted|double)\b)/;

const hasEdge = (names: string[]) =>
  ["border", "border-field-line", "bg-card"].every((name) => names.includes(name)) &&
  !names.some((name) => name !== "border-field-line" && OTHER_EDGE.test(name));

it("gives every field an edge that shows", () => {
  // Every field is read, and only its own tag: one without plain-text classes has none here.
  const fields = screens.flatMap(([file, source]) =>
    [
      ...source.matchAll(/<(?:input|select|textarea)\b(?:[^<]*?\sclassName="([^"]*)")?/g),
    ].map(([, classes = ""]) => ({ file, classes })),
  );
  expect(fields.length).toBeGreaterThan(0);
  const faint = fields.filter(({ classes }) => !hasEdge(classes.split(/\s+/)));
  expect(faint, `${faint.length} of ${fields.length} fields`).toEqual([]);
});
