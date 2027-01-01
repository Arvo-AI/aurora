"use client";

import { useEffect, useState } from "react";

/** Which Monitoring the install runs: the server's MONITORING_VERSION. */
export type MonitoringVersion = "actions" | "legacy" | "off";
const VERSIONS: readonly string[] = ["actions", "legacy", "off"];
// The server's default: what is assumed when it does not say, or the read failed.
const DEFAULT_VERSION: MonitoringVersion = "actions";

// One request per page load, shared by every component that asks.
let pending: Promise<boolean> | null = null;
// The answer once it has arrived, so a component mounted later starts with it
// and does not render the "not known yet" layout for a frame first.
let known: boolean | undefined;
let knownVersion: MonitoringVersion | undefined;
let knownAutoMonitors = false;

function load(): Promise<boolean> {
  pending ??= fetch("/api/detection/status", { credentials: "include" })
    .then((res) => {
      // A failed read is not an answer: throw so it is retried, not cached as "off".
      if (!res.ok) throw new Error(`status ${res.status}`);
      return res.json();
    })
    .then((data) => {
      known = Boolean(data?.enabled);
      knownAutoMonitors = data?.auto_monitors === true;
      knownVersion = VERSIONS.includes(data?.version) ? (data.version as MonitoringVersion) : DEFAULT_VERSION;
      return known;
    })
    .catch(() => {
      // Not cached: a failed read is retried on the next mount. Until then, assume on,
      // which is the server's default: one dropped request must not hide Monitoring.
      pending = null;
      return true;
    });
  return pending;
}

/** Whether detection checks are turned on for this install. Undefined until known. */
export function useDetectionEnabled(): boolean | undefined {
  const [enabled, setEnabled] = useState(() => known);
  useEffect(() => {
    let cancelled = false;
    load()
      .then((value) => {
        if (!cancelled) setEnabled(value);
      })
      .catch(() => {
        // load() resolves on failure too; nothing to do if it ever rejects.
      });
    return () => {
      cancelled = true;
    };
  }, []);
  return enabled;
}

/** Which Monitoring page this install shows. Undefined until known. */
export function useMonitoringVersion(): MonitoringVersion | undefined {
  const [version, setVersion] = useState(() => knownVersion);
  useEffect(() => {
    let cancelled = false;
    load()
      .then(() => {
        if (!cancelled) setVersion(knownVersion ?? DEFAULT_VERSION);
      })
      .catch(() => {
        // load() resolves on failure too; nothing to do if it ever rejects.
      });
    return () => {
      cancelled = true;
    };
  }, []);
  return version;
}

/** Whether Aurora makes monitors by itself after discovery on this install. False until known. */
export function useAutoMonitorsEnabled(): boolean {
  const [on, setOn] = useState(() => knownAutoMonitors);
  useEffect(() => {
    let cancelled = false;
    load()
      .then(() => {
        if (!cancelled) setOn(knownAutoMonitors);
      })
      .catch(() => {
        // load() resolves on failure too; nothing to do if it ever rejects.
      });
    return () => {
      cancelled = true;
    };
  }, []);
  return on;
}
