import { Moon, Settings, Sun } from "lucide-react";
import { PAGE_TITLES } from "../hooks/usePage";
import type { EnvStatus, Page } from "../types";
import { Button, StatusDot } from "./ui";

const NAV: Page[] = ["dashboard", "history", "logs"];

interface HeaderProps {
  page: Page;
  env: EnvStatus | undefined;
  dark: boolean;
  onToggleTheme: () => void;
  onOpenSettings: () => void;
}

export function Header({ page, env, dark, onToggleTheme, onOpenSettings }: HeaderProps) {
  const geminiText = !env ? "Checking Gemini…" : env.gemini_configured ? "Gemini ready" : "Set Gemini key";
  const ThemeIcon = dark ? Sun : Moon;

  return (
    <header className="z-20 border-b border-line bg-surface md:sticky md:top-0">
      <div className="mx-auto flex max-w-6xl flex-wrap items-center gap-x-6 px-4 sm:px-6">
        <a href="#dashboard" aria-label="AutoApply dashboard" className="flex h-14 items-center text-base font-semibold">
          AutoApply
        </a>

        <nav aria-label="Main" className="order-last flex w-full gap-1 pb-2 md:order-none md:w-auto md:pb-0">
          {NAV.map((target) => (
            <a
              key={target}
              href={`#${target}`}
              aria-current={target === page ? "page" : undefined}
              className="flex flex-1 items-center justify-center rounded-md px-2.5 py-1.5 text-[13px] font-medium whitespace-nowrap text-muted transition-colors hover:text-fg aria-[current=page]:bg-fg/6 aria-[current=page]:text-fg md:flex-none"
            >
              {PAGE_TITLES[target]}
            </a>
          ))}
        </nav>

        <div className="ml-auto flex items-center gap-1">
          <button
            type="button"
            aria-haspopup="dialog"
            title="Gemini settings"
            onClick={onOpenSettings}
            className="inline-flex h-8 items-center gap-2 rounded-md px-2.5 text-[13px] font-medium text-muted transition-colors hover:bg-fg/6 hover:text-fg"
          >
            <StatusDot tone={!env ? "idle" : env.gemini_configured ? "green" : "amber"} />
            <span className="max-[419px]:sr-only">{geminiText}</span>
            <Settings aria-hidden className="size-4" />
            <span className="sr-only">Gemini settings</span>
          </button>
          <Button
            variant="ghost"
            size="icon"
            aria-label={dark ? "Switch to light theme" : "Switch to dark theme"}
            onClick={onToggleTheme}
          >
            <ThemeIcon aria-hidden className="size-4" />
          </Button>
        </div>
      </div>
    </header>
  );
}
