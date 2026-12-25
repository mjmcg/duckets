import { expect, it } from "vitest";

// Tailwind drops a class it doesn't know without a word, so a name the theme no longer defines
// would leave plain text, or a field with no edge.
const COLORED =
  "bg|text|border(?:-[trblxyse])?|divide|outline|ring|ring-offset|shadow|fill|stroke|accent|caret|placeholder|decoration|from|via|to";
const PALETTE =
  "slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose";
const OLD = new RegExp(
  "(?<![\\w-])(?:" +
    `(?:${COLORED})-(?:surface|canvas|muted|border|subtle|black|white|(?:${PALETTE})-\\d+)` +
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
    "bg-surface hover:bg-subtle divide-border border-t-border text-muted bg-canvas/50 text-xs lg:text-2xl bg-red-600 text-white bg-ink/40";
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

it("gives every field an edge that shows", () => {
  const fields = screens.flatMap(([file, source]) =>
    [...source.matchAll(/<(?:input|select|textarea)\b.*?className="([^"]*)"/gs)].map(
      ([, names]) => `${file}: ${names}`,
    ),
  );
  expect(fields.length).toBeGreaterThan(0);
  const faint = fields.filter((field) => !/ border border-field-line bg-card /.test(field));
  expect(faint, `${faint.length} of ${fields.length} fields`).toEqual([]);
});
