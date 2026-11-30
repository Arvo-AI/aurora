"use client";

import { useRef, useState, type ChangeEvent } from "react";
import { useToast } from "@/hooks/use-toast";

const ALLOWED_TYPES = [".md", ".txt", ".pdf"];
const MAX_BYTES = 50 * 1024 * 1024;

/** Why a file cannot be uploaded, or null when it can. */
function problemWith(file: File): { title: string; description: string } | null {
  const dotIndex = file.name.lastIndexOf(".");
  const ext = dotIndex === -1 ? "" : file.name.toLowerCase().slice(dotIndex);
  if (!ALLOWED_TYPES.includes(ext)) {
    return { title: "Invalid file type", description: `"${file.name}" is not supported. Use: ${ALLOWED_TYPES.join(", ")}` };
  }
  if (file.size > MAX_BYTES) {
    return { title: "File too large", description: `"${file.name}" exceeds 50MB limit` };
  }
  return null;
}

/** Send one file; returns an error message, or null when it was stored. */
async function uploadOne(file: File): Promise<string | null> {
  const formData = new FormData();
  formData.append("file", file);
  formData.append("category", "context");
  try {
    const res = await fetch("/api/proxy/memory/upload", { method: "POST", body: formData });
    if (res.ok) return null;
    const text = await res.text();
    try {
      return JSON.parse(text).error || `Failed to upload "${file.name}"`;
    } catch {
      return `Failed to upload "${file.name}"`;
    }
  } catch (error) {
    return error instanceof Error ? error.message : `Failed to upload "${file.name}"`;
  }
}

/**
 * Upload files into memory, as Context entries. Shared by Settings → Memory and
 * Activity → Memory: spread `inputProps` on a hidden file input and call `open`
 * from a button.
 */
export function useMemoryUpload(onUploaded: () => void | Promise<void>) {
  const { toast } = useToast();
  const [isUploading, setIsUploading] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  const onChange = async (event: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(event.target.files ?? []);
    if (files.length === 0) return;

    // Validate all files first: one bad file stops the whole batch.
    const problem = files.map(problemWith).find(Boolean);
    if (problem) {
      toast({ ...problem, variant: "destructive" });
      return;
    }

    setIsUploading(true);
    // One at a time, in the order chosen: two files with the same title must not race.
    const errors: string[] = [];
    for (const file of files) {
      const error = await uploadOne(file);
      if (error) errors.push(error);
    }
    const successCount = files.length - errors.length;

    if (successCount > 0) {
      toast({
        title: successCount === 1 ? "File uploaded" : `${successCount} files uploaded`,
        description: successCount === 1 && files.length === 1
          ? `"${files[0].name}" has been added to memory.`
          : `${successCount} file(s) have been added to memory.`,
      });
      await onUploaded();
    }
    if (errors.length > 0) {
      toast({ title: "Some uploads failed", description: errors.at(-1), variant: "destructive" });
    }

    setIsUploading(false);
    if (inputRef.current) inputRef.current.value = "";
  };

  return {
    isUploading,
    open: () => inputRef.current?.click(),
    inputProps: { ref: inputRef, type: "file" as const, accept: ALLOWED_TYPES.join(","), multiple: true, onChange, className: "hidden" },
  };
}
