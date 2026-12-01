"use client";

import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { PostgresSslMode } from "@/lib/services/postgres";

interface PostgresConnectionStepProps {
  name: string;
  setName: (value: string) => void;
  host: string;
  setHost: (value: string) => void;
  port: string;
  setPort: (value: string) => void;
  database: string;
  setDatabase: (value: string) => void;
  user: string;
  setUser: (value: string) => void;
  password: string;
  setPassword: (value: string) => void;
  sslmode: PostgresSslMode;
  setSslmode: (value: PostgresSslMode) => void;
  loading: boolean;
  onConnect: (e: React.FormEvent<HTMLFormElement>) => void;
}

const SSL_MODES: PostgresSslMode[] = ["disable", "prefer", "require", "verify-ca", "verify-full"];

export function PostgresConnectionStep({
  name,
  setName,
  host,
  setHost,
  port,
  setPort,
  database,
  setDatabase,
  user,
  setUser,
  password,
  setPassword,
  sslmode,
  setSslmode,
  loading,
  onConnect,
}: PostgresConnectionStepProps) {
  return (
    <Card>
      <CardContent className="space-y-6 pt-6">
        <div className="border rounded-lg">
          <div className="w-full p-4 flex items-center gap-3">
            <div className="flex h-7 w-7 items-center justify-center rounded-full bg-emerald-600 text-white text-sm font-bold">
              1
            </div>
            <span className="font-semibold">Before you connect</span>
          </div>

          <div className="p-4 pt-0 space-y-3 text-sm border-t">
            <p className="text-muted-foreground pt-4">
              Aurora reads this database to answer questions and to run monitors. It opens read-only sessions and never changes data.
            </p>
            <p className="text-muted-foreground">
              Create a database user that can only read, and connect with that user.
            </p>
          </div>
        </div>

        <div className="border rounded-lg">
          <div className="w-full p-4 flex items-center gap-3">
            <div className="flex h-7 w-7 items-center justify-center rounded-full bg-emerald-600 text-white text-sm font-bold">
              2
            </div>
            <span className="font-semibold">Enter Database Details</span>
          </div>

          <div className="p-4 pt-0 space-y-4 text-sm border-t">
            <p className="text-muted-foreground pt-4">
              Aurora stores your credentials securely using Vault. Only encrypted references are persisted in the database.
            </p>

            <form className="space-y-4" onSubmit={onConnect}>
              <div className="space-y-2">
                <Label htmlFor="postgres-name">Name</Label>
                <Input
                  id="postgres-name"
                  type="text"
                  placeholder="Production database"
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  required
                />
              </div>

              <div className="grid md:grid-cols-3 gap-4">
                <div className="space-y-2 md:col-span-2">
                  <Label htmlFor="postgres-host">Host</Label>
                  <Input
                    id="postgres-host"
                    type="text"
                    placeholder="db.example.com"
                    value={host}
                    onChange={(event) => setHost(event.target.value)}
                    required
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="postgres-port">Port</Label>
                  <Input
                    id="postgres-port"
                    type="number"
                    min={1}
                    max={65535}
                    placeholder="5432"
                    value={port}
                    onChange={(event) => setPort(event.target.value)}
                    required
                  />
                </div>
              </div>

              <div className="space-y-2">
                <Label htmlFor="postgres-database">Database</Label>
                <Input
                  id="postgres-database"
                  type="text"
                  placeholder="app_production"
                  value={database}
                  onChange={(event) => setDatabase(event.target.value)}
                  required
                />
              </div>

              <div className="grid md:grid-cols-2 gap-4">
                <div className="space-y-2">
                  <Label htmlFor="postgres-user">User</Label>
                  <Input
                    id="postgres-user"
                    type="text"
                    placeholder="aurora_readonly"
                    autoComplete="off"
                    value={user}
                    onChange={(event) => setUser(event.target.value)}
                    required
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="postgres-password">Password</Label>
                  <Input
                    id="postgres-password"
                    type="password"
                    placeholder="Enter password"
                    autoComplete="off"
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                    required
                  />
                </div>
              </div>

              <div className="space-y-2">
                <Label htmlFor="postgres-sslmode">SSL mode</Label>
                <Select value={sslmode} onValueChange={(value) => setSslmode(value as PostgresSslMode)}>
                  <SelectTrigger id="postgres-sslmode" className="w-full md:w-64">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {SSL_MODES.map((mode) => (
                      <SelectItem key={mode} value={mode}>
                        {mode}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              <div className="pt-2">
                <Button type="submit" disabled={loading} className="w-full md:w-auto">
                  {loading ? "Connecting…" : "Connect PostgreSQL"}
                </Button>
              </div>
            </form>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
