import { createContext, useContext } from 'react';

// The context and hook live apart from <DialogProvider> (DialogContext.tsx) so that
// file only exports a component, which React Fast Refresh needs to hot-reload it.

export interface ChoiceOption {
  label: string;
  value: string;
  danger?: boolean;
}

export interface DialogContextType {
  showAlert: (message: string) => Promise<void>;
  showConfirm: (message: string) => Promise<boolean>;
  showPrompt: (message: string, defaultValue?: string) => Promise<string | null>;
  showChoice: (message: string, choices: ChoiceOption[]) => Promise<string | null>;
}

export const DialogContext = createContext<DialogContextType | undefined>(undefined);

export const useDialog = () => {
  const context = useContext(DialogContext);
  if (!context) throw new Error("useDialog must be used within DialogProvider");
  return context;
};
