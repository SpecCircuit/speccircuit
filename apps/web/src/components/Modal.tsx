import { Dialog } from "@mildford/ui";
import type { ReactNode } from "react";

interface ModalProps {
  title: string;
  open: boolean;
  onClose: () => void;
  children: ReactNode;
}

/** Preserves the control plane's modal API while delegating dialog behavior to Mildford. */
export function Modal({ title, open, onClose, children }: ModalProps) {
  return (
    <Dialog
      className="timeline-dialog"
      closeLabel="Close"
      onOpenChange={(nextOpen) => { if (!nextOpen) onClose(); }}
      isOpen={open}
      title={title}
    >
      {open ? children : null}
    </Dialog>
  );
}
