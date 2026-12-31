"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { AlertTriangle, Loader2, Pencil, Plus, RotateCw, Trash2, UserRound } from "lucide-react";
import { useToast } from "@/hooks/use-toast";

// One of the signed-in person's own notes (server: services/memory/personal.py).
interface PersonalEntry {
  id: string;
  title: string;
  description: string | null;
  last_edited_by: string | null;
  updated_at: string | null;
}

// Mirror the limits in the server module; the server enforces them.
const MAX_CONTENT = 50_000;
const MAX_TITLE = 500;
const MAX_DESCRIPTION = 500;

// Characters as the server counts them (code points): an emoji is one, not two.
const chars = (text: string) => Array.from(text).length;
const API = "/api/proxy/memory/personal";

interface Draft {
  // Null while adding a new entry.
  id: string | null;
  title: string;
  description: string;
  content: string;
}

// The server's refusal: its message, and the code that says which rule it was.
async function errorOf(res: Response, fallback: string): Promise<{ message: string; code?: string }> {
  try {
    const data = await res.json();
    return { message: data.error || fallback, code: data.code };
  } catch {
    return { message: fallback };
  }
}

function formatDate(value: string | null): string {
  if (!value) return "";
  return new Date(value).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

/** The signed-in person's own memory: only they see it, whatever their role. */
export function PersonalMemoryCard() {
  const { toast } = useToast();
  const [entries, setEntries] = useState<PersonalEntry[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [isOpening, setIsOpening] = useState<string | null>(null);
  const [isSaving, setIsSaving] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  // The note the person asked to delete, until they confirm or cancel.
  const [confirmDelete, setConfirmDelete] = useState<PersonalEntry | null>(null);
  // The title the server refused as already taken; cleared once the title changes.
  const [takenTitle, setTakenTitle] = useState<string | null>(null);

  // Only the newest list load and the newest open may change the page: an
  // older answer that arrives late would bring back a deleted note or replace
  // a draft the person has since started.
  const loadRun = useRef(0);
  const openRun = useRef(0);

  const load = useCallback(async () => {
    const run = ++loadRun.current;
    setLoadFailed(false);
    try {
      const res = await fetch(API, { cache: "no-store" });
      if (!res.ok) throw new Error("Failed to load personal memory");
      const data = await res.json();
      if (run === loadRun.current) setEntries(data.entries || []);
    } catch (error) {
      console.error("Error loading personal memory:", error);
      if (run === loadRun.current) setLoadFailed(true);
    } finally {
      if (run === loadRun.current) setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const fail = (title: string, error: unknown) =>
    toast({
      title,
      description: error instanceof Error ? error.message : "An error occurred",
      variant: "destructive",
    });

  const openEntry = async (entry: PersonalEntry) => {
    const run = ++openRun.current;
    setIsOpening(entry.id);
    try {
      const res = await fetch(`${API}/${entry.id}`, { cache: "no-store" });
      if (!res.ok) throw new Error((await errorOf(res, "Failed to open the note")).message);
      const full = await res.json();
      if (run !== openRun.current) return;
      openDraft({
        id: entry.id,
        title: full.title,
        description: full.description || "",
        content: full.content || "",
      });
    } catch (error) {
      if (run === openRun.current) fail("Could not open the note", error);
    } finally {
      if (run === openRun.current) setIsOpening(null);
    }
  };

  const save = async () => {
    if (!draft) return;
    setIsSaving(true);
    try {
      const res = await fetch(draft.id ? `${API}/${draft.id}` : API, {
        method: draft.id ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: draft.title.trim(),
          description: draft.description.trim(),
          content: draft.content.trim(),
        }),
      });
      if (!res.ok) {
        const refusal = await errorOf(res, "Failed to save the note");
        if (refusal.code === "conflict") {
          // Shown under the Title field, where it can be fixed.
          setTakenTitle(draft.title.trim());
          return;
        }
        throw new Error(refusal.message);
      }
      toast({ title: draft.id ? "Note saved" : "Note added" });
      setDraft(null);
      await load();
    } catch (error) {
      fail("Could not save", error);
    } finally {
      setIsSaving(false);
    }
  };

  const remove = async (entry: PersonalEntry) => {
    setConfirmDelete(null);
    setDeletingId(entry.id);
    try {
      const res = await fetch(`${API}/${entry.id}`, { method: "DELETE" });
      if (!res.ok) throw new Error((await errorOf(res, "Failed to delete the note")).message);
      toast({ title: "Note deleted", description: `"${entry.title}" has been removed.` });
      await load();
    } catch (error) {
      fail("Delete failed", error);
    } finally {
      setDeletingId(null);
    }
  };

  const tooLong = chars(draft?.content.trim() ?? "") > MAX_CONTENT;
  const titleTooLong = chars(draft?.title.trim() ?? "") > MAX_TITLE;
  const descriptionTooLong = chars(draft?.description.trim() ?? "") > MAX_DESCRIPTION;
  const titleTaken = !!draft && takenTitle !== null && draft.title.trim() === takenTitle;
  const canSave =
    !!draft && !!draft.title.trim() && !!draft.content.trim() && !tooLong && !titleTooLong &&
    !descriptionTooLong && !titleTaken && !isSaving;
  const openDraft = (next: Draft | null) => {
    // A note still being fetched must not land on top of this draft.
    if (!next?.id) {
      openRun.current += 1;
      setIsOpening(null);
    }
    setTakenTitle(null);
    setDraft(next);
  };

  let body: ReactNode;
  if (isLoading) {
    body = (
      <div className="flex items-center justify-center py-6">
        <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
      </div>
    );
  } else if (loadFailed) {
    body = (
      <div className="flex items-center justify-between rounded-lg border border-destructive/40 p-4">
        <p className="flex items-center gap-2 text-sm text-destructive">
          <AlertTriangle className="h-4 w-4 flex-shrink-0" />
          Your notes could not be loaded. They are still saved.
        </p>
        <Button
          variant="outline"
          size="sm"
          onClick={() => {
            setIsLoading(true);
            load();
          }}
        >
          <RotateCw className="mr-2 h-4 w-4" />
          Retry
        </Button>
      </div>
    );
  } else if (entries.length === 0) {
    body = (
      <div className="rounded-lg border border-dashed p-6 text-center">
        <p className="text-sm text-muted-foreground">
          Nothing here yet. Try telling Aurora &ldquo;remember that I prefer short answers&rdquo;.
        </p>
      </div>
    );
  } else {
    body = (
      <div className="space-y-2">
        {entries.map((entry) => (
          <div key={entry.id} className="flex items-center justify-between rounded-lg border p-3">
            <div className="min-w-0">
              <p className="font-medium truncate">{entry.title}</p>
              <div className="flex items-center gap-2 text-xs text-muted-foreground">
                {entry.description && (
                  <>
                    <span className="truncate max-w-[320px]">{entry.description}</span>
                    <span aria-hidden="true">·</span>
                  </>
                )}
                <span>
                  Edited {formatDate(entry.updated_at)}
                  {entry.last_edited_by && ` by ${entry.last_edited_by === "agent" ? "Aurora" : "you"}`}
                </span>
              </div>
            </div>
            <div className="flex items-center gap-2 flex-shrink-0">
              <Button
                variant="ghost"
                size="icon"
                onClick={() => openEntry(entry)}
                disabled={isOpening === entry.id}
                title="Edit note"
                aria-label={`Edit ${entry.title}`}
              >
                {isOpening === entry.id ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <Pencil className="h-4 w-4 text-muted-foreground hover:text-primary" />
                )}
              </Button>
              <Button
                variant="ghost"
                size="icon"
                onClick={() => setConfirmDelete(entry)}
                disabled={deletingId === entry.id}
                title="Delete note"
                aria-label={`Delete ${entry.title}`}
              >
                {deletingId === entry.id ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <Trash2 className="h-4 w-4 text-muted-foreground hover:text-destructive" />
                )}
              </Button>
            </div>
          </div>
        ))}
      </div>
    );
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="min-w-0 flex-1 basis-64">
            <div className="flex items-center gap-2">
              <UserRound className="h-5 w-5 shrink-0 text-primary" />
              <CardTitle>My memory</CardTitle>
            </div>
            <CardDescription className="mt-1.5">
              Notes Aurora keeps about you: how you like answers, your role, what you are working on.
              They stay out of your organization&apos;s memory, and Aurora uses them only in chats you
              start here in Aurora, not in Slack or in incident chats. What Aurora quotes from them in a chat is part of that chat.
            </CardDescription>
          </div>
          <Button
            variant="outline"
            size="sm"
            className="flex-shrink-0"
            // Until the list has loaded, a new note could repeat a title it would have shown.
            disabled={isLoading || loadFailed}
            onClick={() => openDraft({ id: null, title: "", description: "", content: "" })}
          >
            <Plus className="mr-2 h-4 w-4" />
            New note
          </Button>
        </div>
      </CardHeader>
      <CardContent>{body}</CardContent>

      <Dialog open={draft !== null} onOpenChange={(open) => !open && !isSaving && openDraft(null)}>
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle>{draft?.id ? "Edit note" : "New note"}</DialogTitle>
            <DialogDescription>
              Only you can open your notes here. Do not put passwords or tokens in them.
            </DialogDescription>
          </DialogHeader>
          {draft && (
            <div className="space-y-4">
              <div className="space-y-1.5">
                <Label htmlFor="personal-note-title">Title</Label>
                <Input
                  id="personal-note-title"
                  placeholder="e.g. How I like answers"
                  value={draft.title}
                  disabled={isSaving}
                  aria-invalid={titleTaken || titleTooLong}
                  onChange={(e) => setDraft({ ...draft, title: e.target.value })}
                />
                {titleTooLong && (
                  <p className="text-sm text-destructive">A title holds at most {MAX_TITLE} characters.</p>
                )}
                {titleTaken && (
                  <p className="text-sm text-destructive">
                    You already have a note with this title. Choose another, or edit that note.
                  </p>
                )}
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="personal-note-description">Description (optional)</Label>
                <Input
                  id="personal-note-description"
                  placeholder="One line, shown in the list"
                  value={draft.description}
                  disabled={isSaving}
                  aria-invalid={descriptionTooLong}
                  onChange={(e) => setDraft({ ...draft, description: e.target.value })}
                />
                {descriptionTooLong && (
                  <p className="text-sm text-destructive">
                    A description holds at most {MAX_DESCRIPTION} characters.
                  </p>
                )}
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="personal-note-content">Content</Label>
                <Textarea
                  id="personal-note-content"
                  placeholder="What should Aurora remember about you?"
                  className="min-h-[220px] text-sm"
                  value={draft.content}
                  disabled={isSaving}
                  onChange={(e) => setDraft({ ...draft, content: e.target.value })}
                />
                {tooLong && (
                  <p className="text-sm text-destructive">
                    A note holds at most {MAX_CONTENT.toLocaleString()} characters.
                  </p>
                )}
              </div>
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => openDraft(null)} disabled={isSaving}>
              Cancel
            </Button>
            <Button onClick={save} disabled={!canSave}>
              {isSaving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              Save
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={confirmDelete !== null} onOpenChange={(open) => !open && setConfirmDelete(null)}>
        <DialogContent className="max-w-md max-h-[85vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>Delete this note?</DialogTitle>
            <DialogDescription className="break-words [overflow-wrap:anywhere]">
              &ldquo;{confirmDelete?.title}&rdquo; will be removed from your memory. This cannot be undone.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmDelete(null)}>
              Cancel
            </Button>
            <Button variant="destructive" onClick={() => confirmDelete && remove(confirmDelete)}>
              Delete
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
