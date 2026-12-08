"use client";

import { Button } from "@/components/ui/button";
import { useToast } from "@/hooks/use-toast";
import { copyToClipboard } from "@/lib/utils";

export function AccountWebhookUrls({ endpoints }: { endpoints: Array<{ account: string; url: string }> }) {
  const { toast } = useToast();
  return <div className="space-y-3">{endpoints.map(({ account, url }) => (
    <div key={account} className="space-y-1">
      <p className="text-sm font-medium">Webhook URL for {account}</p>
      <div className="flex items-center gap-2">
        <code className="flex-1 rounded border p-2 text-xs break-all">{url}</code>
        <Button variant="outline" size="sm" onClick={async () => {
          try {
            await copyToClipboard(url);
            toast({ title: "Webhook URL copied" });
          } catch {
            toast({ title: "Select the URL and copy it manually", variant: "destructive" });
          }
        }}>Copy URL</Button>
      </div>
    </div>
  ))}</div>;
}
