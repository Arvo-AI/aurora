"use client";

import { WebhookAlertSourceSetup } from "@/components/connectors/WebhookAlertSourceSetup";
import { WEBHOOK_ALERT_SOURCES } from "@/lib/webhook-alert-sources";

export default function RailwayAuthPage() {
  return <WebhookAlertSourceSetup source={WEBHOOK_ALERT_SOURCES.railway} />;
}
