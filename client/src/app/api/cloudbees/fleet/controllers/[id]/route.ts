import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest } from "next/server";
import { forwardRequest } from "@/lib/backend-proxy";

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ id: string }> }
) {
  const { id } = await context.params;
  if (!isSafePathSegment(id)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  return forwardRequest(
    request,
    "DELETE",
    `/cloudbees/fleet/controllers/${encodeURIComponent(id)}`,
    "remove fleet controller",
  );
}
