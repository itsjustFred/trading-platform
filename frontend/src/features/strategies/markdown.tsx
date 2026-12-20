import ReactMarkdown from "react-markdown";

import { strategyMarkdownComponents } from "./markdownComponents";

export function StrategyMarkdown({
  content,
  className,
}: {
  content: string | null | undefined;
  className?: string;
}) {
  if (!content?.trim()) return null;
  return (
    <div className={className}>
      <ReactMarkdown components={strategyMarkdownComponents}>{content}</ReactMarkdown>
    </div>
  );
}