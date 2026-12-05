import { X } from "lucide-react";
import { useEffect, useRef } from "react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { findInitialFocusTarget } from "../../lib/dialog-focus-core.js";

export function Dialog({
  open,
  title,
  onClose,
  closeOnBackdrop = true,
  dismissable = true,
  initialFocusSelector,
  footer,
  children,
}: {
  open: boolean;
  title: ReactNode;
  onClose?: () => void;
  closeOnBackdrop?: boolean;
  dismissable?: boolean;
  /** CSS selector (inside the dialog) of the element to focus on open; defaults to the first control. */
  initialFocusSelector?: string;
  footer?: ReactNode;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const dialogRef = useRef<HTMLDivElement>(null);
  // Only dialogs with an explicit initial focus target use the latest-handler ref, so a re-rendering
  // parent cannot re-run the effect and pull focus back. Others keep the original onClose dependency.
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const useCloseRef = Boolean(initialFocusSelector);
  const effectClose = useCloseRef ? undefined : onClose;
  const previouslyFocused = useRef<HTMLElement | null>(null);

  useEffect(() => {
    if (!open) return;
    previouslyFocused.current = document.activeElement as HTMLElement | null;

    function handleKey(event: KeyboardEvent) {
      if (event.key === "Escape" && dismissable) {
        event.preventDefault();
        (useCloseRef ? onCloseRef.current : effectClose)?.();
      }
      if (event.key === "Tab" && dialogRef.current) {
        const focusables = dialogRef.current.querySelectorAll<HTMLElement>(
          'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
        );
        if (focusables.length === 0) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    }

    document.addEventListener("keydown", handleKey);
    const id = window.setTimeout(() => {
      const first = findInitialFocusTarget(dialogRef.current, initialFocusSelector);
      first?.focus();
    }, 30);

    return () => {
      document.removeEventListener("keydown", handleKey);
      window.clearTimeout(id);
      previouslyFocused.current?.focus?.();
    };
  }, [open, effectClose, dismissable, useCloseRef, initialFocusSelector]);

  if (!open) return null;

  return (
    <div
      className="dialog-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && closeOnBackdrop && dismissable) {
          onClose?.();
        }
      }}
      role="presentation"
    >
      <div
        ref={dialogRef}
        className="dialog"
        role="dialog"
        aria-modal="true"
        aria-label={typeof title === "string" ? title : undefined}
      >
        <header className="dialog-hd">
          <strong>{title}</strong>
          {dismissable ? (
            <button type="button" className="btn-ghost btn-icon btn" onClick={onClose} aria-label={t("client.dialog.close")}>
              <X size={16} />
            </button>
          ) : null}
        </header>
        <div className="dialog-bd">{children}</div>
        {footer ? <footer className="dialog-ft">{footer}</footer> : null}
      </div>
    </div>
  );
}
