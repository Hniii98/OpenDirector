import { useEffect, useState } from "react";
import { coverRead, sessionFetch } from "../../backend/api";
import { creationPath } from "../../backend/creationClient";

export function CanvasCover({ projectId }: { projectId: string }) {
  const [cover, setCover] = useState<{ id: string; src: string }>();

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let url: string | undefined;
    void coverRead(async () => {
      const response = await sessionFetch(`${creationPath(projectId)}/cover`, { signal });
      if (response.status !== 200 || !response.headers.get("Content-Type")?.startsWith("image/")) return;
      const blob = await response.blob();
      if (signal.aborted) return;
      url = URL.createObjectURL(blob);
      setCover({ id: projectId, src: url });
    }, signal).catch(() => undefined);
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [projectId]);

  if (cover?.id !== projectId) return null;
  return <img className="od-canvas-cover" src={cover.src} alt="" draggable={false}
    decoding="async" onError={() => setCover(undefined)} />;
}
