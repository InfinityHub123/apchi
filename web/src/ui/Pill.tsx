import type { ReactNode } from "react";

/**
 * Every state in this interface is a pill, and every pill is one of five tones.
 *
 * The tones are semantic, not decorative: green is a good or harmless state, amber is a cost
 * or a warning (above all, a restart), red is a failure or a destructive consequence, blue is
 * the Candidate or delivery in progress, and gray is neutral. A sixth tone, or a tone used for
 * emphasis, breaks the reading an Operator learned on the first screen.
 */
export type Tone = "g" | "a" | "r" | "b" | "x";

export function Pill({
  tone = "x",
  dot = false,
  xs = false,
  title,
  children,
}: {
  tone?: Tone;
  dot?: boolean;
  xs?: boolean;
  title?: string;
  children: ReactNode;
}) {
  return (
    <span className={`pill ${tone}${xs ? " pill--xs" : ""}`} title={title}>
      {dot && <span className="d" aria-hidden="true" />}
      {children}
    </span>
  );
}
