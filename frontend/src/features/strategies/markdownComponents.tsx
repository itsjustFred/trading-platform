import type { JSX } from "react";

type MarkdownProps<T extends keyof JSX.IntrinsicElements> = React.ComponentProps<T> & {
  node?: unknown;
};

function withoutNode<T extends object>(props: T): Omit<T, "node"> {
  const entries = Object.entries(props).filter(([key]) => key !== "node");
  return Object.fromEntries(entries) as Omit<T, "node">;
}

const prose = "text-[13px] leading-relaxed text-muted-foreground";

// Explicit components are clearer than a dynamic tag for the small heading set.
const h2 = ({ children, ...props }: MarkdownProps<"h1">) => (
  <h2 className="mt-4 mb-2 text-base" {...withoutNode(props)}>
    {children}
  </h2>
);
const h3 = ({ children, ...props }: MarkdownProps<"h1">) => (
  <h3 className="mt-3.5 mb-1.5 text-sm" {...withoutNode(props)}>
    {children}
  </h3>
);
const h4 = ({ children, ...props }: MarkdownProps<"h1">) => (
  <h4 className="mt-3 mb-1 text-[13px]" {...withoutNode(props)}>
    {children}
  </h4>
);
const h5 = ({ children, ...props }: MarkdownProps<"h1">) => (
  <h5 className="mt-2 mb-1 text-xs" {...withoutNode(props)}>
    {children}
  </h5>
);
const h6 = ({ children, ...props }: MarkdownProps<"h1">) => (
  <h6 className="mt-2 mb-1 text-xs" {...withoutNode(props)}>
    {children}
  </h6>
);

export const strategyMarkdownComponents = {
  h1: h2,
  h2: h3,
  h3: h4,
  h4: h5,
  h5,
  h6,
  p: ({ children, ...props }: MarkdownProps<"p">) => (
    <p className={`my-2 ${prose}`} {...withoutNode(props)}>
      {children}
    </p>
  ),
  ul: ({ children, ...props }: MarkdownProps<"ul">) => (
    <ul className="my-2 list-disc pl-5 space-y-1" {...withoutNode(props)}>
      {children}
    </ul>
  ),
  ol: ({ children, ...props }: MarkdownProps<"ol">) => (
    <ol className="my-2 list-decimal pl-5 space-y-1" {...withoutNode(props)}>
      {children}
    </ol>
  ),
  li: ({ children, ...props }: MarkdownProps<"li">) => (
    <li className={prose} {...withoutNode(props)}>
      {children}
    </li>
  ),
  a: ({ children, ...props }: MarkdownProps<"a">) => (
    <a
      target="_blank"
      rel="noreferrer"
      className="text-primary underline-offset-2 hover:underline"
      {...withoutNode(props)}
    >
      {children}
    </a>
  ),
  blockquote: ({ children, ...props }: MarkdownProps<"blockquote">) => (
    <blockquote
      className="my-3 border-l-2 border-primary/40 bg-primary/5 py-1 pl-3 text-[13px] text-muted-foreground"
      {...withoutNode(props)}
    >
      {children}
    </blockquote>
  ),
  pre: ({ children, ...props }: MarkdownProps<"pre">) => (
    <pre
      className="my-3 overflow-x-auto rounded-md border border-border bg-muted/40 p-3 font-mono text-[11px] leading-relaxed"
      {...withoutNode(props)}
    >
      {children}
    </pre>
  ),
  code: ({ inline, className, children, ...props }: MarkdownProps<"code"> & { inline?: boolean }) =>
    inline ? (
      <code
        className="rounded bg-muted/40 px-1 py-0.5 font-mono text-[11px]"
        {...withoutNode(props)}
      >
        {children}
      </code>
    ) : (
      <code className={className} {...withoutNode(props)}>
        {children}
      </code>
    ),
  table: ({ children, ...props }: MarkdownProps<"table">) => (
    <div className="my-3 overflow-x-auto">
      <table className="w-full border-collapse text-xs" {...withoutNode(props)}>
        {children}
      </table>
    </div>
  ),
  th: ({ children, ...props }: MarkdownProps<"th">) => (
    <th
      className="border border-border bg-muted/40 px-2 py-1 text-left font-medium"
      {...withoutNode(props)}
    >
      {children}
    </th>
  ),
  td: ({ children, ...props }: MarkdownProps<"td">) => (
    <td className="border border-border px-2 py-1 align-top" {...withoutNode(props)}>
      {children}
    </td>
  ),
  hr: ({ ...props }: MarkdownProps<"hr">) => <hr className="my-3 border-border" {...withoutNode(props)} />,
};

