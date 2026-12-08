"use client";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useToast } from "@/hooks/use-toast";
import { copyToClipboard } from "@/lib/utils";

export function WebhookSigningKey({ signingKey, instruction }: { signingKey: string; instruction: string }) {
  const { toast } = useToast();
  return (
    <div className="space-y-2">
      <label className="block text-sm">
        {instruction}
        <Input type="password" readOnly value={signingKey} autoComplete="off" />
      </label>
      <Button type="button" variant="outline" size="sm" onClick={async () => {
        try {
          await copyToClipboard(signingKey);
          toast({ title: "Signing key copied" });
        } catch {
          toast({ title: "Select the signing key and copy it manually", variant: "destructive" });
        }
      }}>Copy signing key</Button>
    </div>
  );
}
