// Empty in the frame, whose top bar has the title.
export function Placeholder({ title }: { title?: string }) {
  if (!title) return null;
  return <h1 className="text-headline font-semibold tracking-tight">{title}</h1>;
}
