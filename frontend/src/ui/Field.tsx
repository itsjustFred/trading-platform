import {
  forwardRef,
  useId,
  type InputHTMLAttributes,
  type ReactNode,
  type SelectHTMLAttributes,
  type TextareaHTMLAttributes,
} from "react";

import { cn } from "./cn";

const CONTROL =
  "h-8 w-full rounded-md border border-border bg-input/60 px-2.5 text-sm text-foreground placeholder:text-muted-foreground/70 " +
  "focus:border-primary focus:outline-none disabled:cursor-not-allowed disabled:opacity-50";

export const Input = forwardRef<HTMLInputElement, InputHTMLAttributes<HTMLInputElement>>(function Input(
  { className, ...rest },
  ref,
) {
  return <input ref={ref} className={cn(CONTROL, className)} {...rest} />;
});

export const Select = forwardRef<HTMLSelectElement, SelectHTMLAttributes<HTMLSelectElement>>(function Select(
  { className, children, ...rest },
  ref,
) {
  return (
    <select ref={ref} className={cn(CONTROL, "pr-7 cursor-pointer", className)} {...rest}>
      {children}
    </select>
  );
});

export const Textarea = forwardRef<HTMLTextAreaElement, TextareaHTMLAttributes<HTMLTextAreaElement>>(
  function Textarea({ className, ...rest }, ref) {
    return <textarea ref={ref} className={cn(CONTROL, "h-auto min-h-20 py-2 font-mono text-xs", className)} {...rest} />;
  },
);

/**
 * Label + control + help/error text. `children` receives the generated id so
 * the label is always associated with its control.
 */
export function Field({
  label,
  help,
  error,
  required,
  className,
  children,
}: {
  label: ReactNode;
  help?: ReactNode;
  error?: ReactNode;
  required?: boolean;
  className?: string;
  children: (id: string) => ReactNode;
}) {
  const id = useId();
  return (
    <div className={cn("flex min-w-0 flex-col gap-1", className)}>
      <label htmlFor={id} className="text-[11px] font-medium uppercase tracking-wider text-muted-foreground">
        {label}
        {required ? <span className="ml-0.5 text-destructive">*</span> : null}
      </label>
      {children(id)}
      {error ? (
        <p className="text-[11px] text-destructive">{error}</p>
      ) : help ? (
        <p className="text-[11px] leading-snug text-muted-foreground">{help}</p>
      ) : null}
    </div>
  );
}

/** Checkbox with an inline label and optional help line. */
export function Checkbox({
  label,
  help,
  className,
  ...rest
}: Omit<InputHTMLAttributes<HTMLInputElement>, "type"> & { label: ReactNode; help?: ReactNode }) {
  const id = useId();
  return (
    <div className={cn("flex items-start gap-2", className)}>
      <input id={id} type="checkbox" className="mt-0.5 h-4 w-4 cursor-pointer accent-[var(--color-primary)]" {...rest} />
      <label htmlFor={id} className="flex cursor-pointer flex-col text-sm">
        <span>{label}</span>
        {help ? <span className="text-[11px] leading-snug text-muted-foreground">{help}</span> : null}
      </label>
    </div>
  );
}

/** Group of fields with a heading, for long forms. */
export function FormSection({
  title,
  description,
  actions,
  children,
  className,
}: {
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={cn("flex flex-col gap-3 rounded-md border border-border bg-background/40 p-4", className)}>
      <div className="flex items-start justify-between gap-2">
        <div>
          <h4 className="text-xs font-semibold uppercase tracking-widest text-foreground">{title}</h4>
          {description ? <p className="mt-0.5 text-xs text-muted-foreground">{description}</p> : null}
        </div>
        {actions}
      </div>
      {children}
    </section>
  );
}
