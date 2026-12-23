import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { strategyMarkdownComponents } from "./markdownComponents";

// GitHub-flavoured markdown: strategy docs use pipe tables.
const REMARK_PLUGINS = [remarkGfm];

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
      <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={strategyMarkdownComponents}>{content}</ReactMarkdown>
    </div>
  );
}