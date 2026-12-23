import { cn } from "./cn";

export type ButtonVariant = "primary" | "outline" | "ghost" | "danger" | "success";
export type ButtonSize = "sm" | "md" | "icon";

const VARIANT: Record<ButtonVariant, string> = {
  primary: "bg-primary text-primary-foreground hover:bg-primary/90 border border-transparent",
  outline: "border border-border bg-transparent text-foreground hover:bg-accent",
  ghost: "border border-transparent bg-transparent text-muted-foreground hover:bg-accent hover:text-foreground",
  danger: "border border-destructive/40 bg-destructive/15 text-destructive hover:bg-destructive/25",
  success: "border border-success/40 bg-success/15 text-success hover:bg-success/25",
};

const SIZE: Record<ButtonSize, string> = {
  sm: "h-8 px-3 text-xs gap-1.5",
  md: "h-9 px-4 text-sm gap-2",
  icon: "h-8 w-8 justify-center",
};

export function buttonClass(
  variant: ButtonVariant = "primary",
  size: ButtonSize = "sm",
  className?: string,
): string {
  return cn(
    "inline-flex items-center rounded-md font-medium whitespace-nowrap transition-colors",
    "disabled:pointer-events-none disabled:opacity-50 cursor-pointer",
    VARIANT[variant],
    SIZE[size],
    className,
  );
}

