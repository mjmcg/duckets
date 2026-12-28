import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";
import { resetPageNavigationForTests } from "../api/client";

const computerWidth = window.innerWidth;

// jsdom has no matchMedia. This one answers a width in rem from window.innerWidth, and no to
// anything else. A test sets innerWidth, then sends "resize" if the page is already drawn.
window.matchMedia = (media) => {
  const [, side, rem] = /^\(width (<|>=) ([\d.]+)rem\)$/.exec(media) ?? [];
  const list: Partial<MediaQueryList> = {
    media,
    get matches() {
      const narrower = window.innerWidth < Number(rem) * 16;
      return side === "<" ? narrower : side === ">=" ? !narrower : false;
    },
    addEventListener: (_type: string, changed: EventListenerOrEventListenerObject) =>
      window.addEventListener("resize", changed),
    removeEventListener: (_type: string, changed: EventListenerOrEventListenerObject) =>
      window.removeEventListener("resize", changed),
  };
  return list as MediaQueryList;
};

afterEach(() => {
  cleanup();
  resetPageNavigationForTests();
  window.innerWidth = computerWidth;
});
