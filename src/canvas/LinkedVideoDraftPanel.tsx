import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "../backend/api.ts";
import { useI18n } from "../i18n/I18nProvider.tsx";
import type { DesktopLinkedVideoSource } from "../desktop.ts";
import {
  getLinkedDraft,
  linkedSourceContentUrl,
  saveLinkedDraft,
  type LinkedClipDraft,
  type LinkedDraftView,
  type LinkedSourceAvailability,
} from "../backend/linkedDraftClient.ts";
import { CanvasIcon } from "./CanvasIcon.tsx";
import { EditorModal } from "./EditorModal.tsx";
import {
  createLinkedPreviewController,
  formatPreviewClock,
  validateDraftTimelineScope,
  type ClipRangeBounds,
  type LinkedPreviewController,
  type LinkedPreviewSnapshot,
} from "./linkedDraftController.ts";
import { TimelineEditor } from "./TimelineEditor.tsx";
import type { CanvasNode, CanvasResource, TimelineData } from "./model.ts";

export interface LinkedVideoDraftPanelProps {
  projectId: string;
  readOnly: boolean;
  onRequestEdit?: () => void;
  initialDraft: LinkedDraftView | null;
  onDraftChange: (next: LinkedDraftView) => void;
  onClose: () => void;
}

function buildAdapterNode(
  source: DesktopLinkedVideoSource,
  savedClip: LinkedClipDraft | null,
  fallbackIds: { timelineId: string; clipId: string },
  streamUrl: string,
): CanvasNode {
  const matchingClip =
    savedClip && savedClip.sourceId === source.sourceId ? savedClip : null;
  const timelineId = matchingClip?.timelineId ?? fallbackIds.timelineId;
  const clipId = matchingClip?.clipId ?? fallbackIds.clipId;
  const duration = matchingClip?.durationSeconds ?? source.durationSeconds;
  const inPoint = matchingClip?.inPoint ?? 0;
  const outPoint = matchingClip?.outPoint ?? duration;

  const resource: CanvasResource = {
    id: source.sourceId,
    kind: "video",
    title: source.title,
    src: streamUrl,
    mimeType: source.mimeType,
    byteSize: source.size,
    durationSeconds: duration,
  };

  const timeline: TimelineData = {
    fps: 30,
    width: source.width ?? 1920,
    height: source.height ?? 1080,
    importedAssets: [resource],
    tracks: [
      {
        id: "visual",
        kind: "visual",
        title: "",
        muted: false,
        clips: [
          {
            id: clipId,
            resource,
            inPoint,
            outPoint,
            speed: 1,
            volume: 1,
            muted: false,
          },
        ],
      },
    ],
  };

  return {
    id: timelineId,
    type: "timeline",
    position: { x: 0, y: 0 },
    width: 360,
    height: 240,
    data: {
      kind: "timeline",
      title: source.title,
      prompt: "",
      timeline,
    },
  };
}

export function LinkedVideoDraftPanel({
  projectId,
  readOnly,
  onRequestEdit,
  initialDraft,
  onDraftChange,
  onClose,
}: LinkedVideoDraftPanelProps) {
  const { t } = useI18n();
  const [draft, setDraft] = useState<LinkedDraftView | null>(initialDraft);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [editingSession, setEditingSession] = useState<{
    node: CanvasNode;
    source: DesktopLinkedVideoSource;
  } | null>(null);
  const [reloadSeq, setReloadSeq] = useState(0);
  const [videoElement, setVideoElement] = useState<HTMLVideoElement | null>(null);
  const [timelineSnapshot, setTimelineSnapshot] =
    useState<LinkedPreviewSnapshot | null>(null);

  const mountedRef = useRef(true);
  const checkAbortRef = useRef<AbortController | null>(null);
  const controllerRef = useRef<LinkedPreviewController | null>(null);
  const appliedRestoreKeyRef = useRef<string | null>(null);

  const fallbackIdsRef = useRef<{
    sourceId: string;
    timelineId: string;
    clipId: string;
  } | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      checkAbortRef.current?.abort();
      controllerRef.current?.dispose();
      controllerRef.current = null;
      appliedRestoreKeyRef.current = null;
    };
  }, []);

  const savedClip = draft?.clip ?? null;
  const activeSource = draft?.source ?? null;
  const activeClip =
    savedClip &&
    activeSource &&
    savedClip.sourceId === activeSource.sourceId &&
    savedClip.outPoint > savedClip.inPoint
      ? savedClip
      : null;
  const availability: LinkedSourceAvailability = draft?.availability ?? "unbound";
  const statusReason = draft?.reason;

  const activeClipBounds = useMemo<ClipRangeBounds | null>(() => {
    if (!activeClip) return null;
    return {
      inPoint: activeClip.inPoint,
      outPoint: activeClip.outPoint,
      sourceDuration: activeSource?.durationSeconds ?? activeClip.durationSeconds,
    };
  }, [
    activeClip?.inPoint,
    activeClip?.outPoint,
    activeClip?.durationSeconds,
    activeSource?.durationSeconds,
  ]);

  const activeClipBoundsRef = useRef<ClipRangeBounds | null>(activeClipBounds);
  activeClipBoundsRef.current = activeClipBounds;

  useEffect(() => {
    if (!videoElement) {
      controllerRef.current?.dispose();
      controllerRef.current = null;
      appliedRestoreKeyRef.current = null;
      setTimelineSnapshot(null);
      return;
    }

    const controller = createLinkedPreviewController(
      videoElement,
      activeClipBoundsRef.current,
      (nextSnapshot) => {
        if (mountedRef.current) {
          setTimelineSnapshot(nextSnapshot);
        }
      },
    );
    controllerRef.current = controller;
    setTimelineSnapshot(controller.getSnapshot());

    return () => {
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
      appliedRestoreKeyRef.current = null;
    };
  }, [videoElement]);

  const restoreKey = activeClip
    ? `${activeClip.sourceId}:${activeClip.revision}:${activeClip.inPoint}:${activeClip.outPoint}`
    : null;

  useEffect(() => {
    const controller = controllerRef.current;
    if (!controller || !videoElement) return;
    controller.syncClip(activeClipBounds);

    if (activeClip && restoreKey) {
      if (appliedRestoreKeyRef.current !== restoreKey) {
        appliedRestoreKeyRef.current = restoreKey;
        controller.restoreToInPoint(activeClip.inPoint);
      }
    } else {
      appliedRestoreKeyRef.current = null;
      controller.cancelPendingRestore();
    }
  }, [videoElement, activeClip, activeClipBounds, restoreKey]);

  const getStableIds = (sourceId: string) => {
    if (!fallbackIdsRef.current || fallbackIdsRef.current.sourceId !== sourceId) {
      fallbackIdsRef.current = {
        sourceId,
        timelineId: `tl-${sourceId.slice(0, 8)}`,
        clipId: `clip-${crypto.randomUUID().slice(0, 8)}`,
      };
    }
    return fallbackIdsRef.current;
  };

  const recheckSource = useCallback(
    async (forceReload = false, targetSourceId?: string) => {
      checkAbortRef.current?.abort();
      const controller = new AbortController();
      checkAbortRef.current = controller;
      setBusy(true);
      setError("");
      try {
        const latest = await getLinkedDraft(projectId, {
          sourceId: targetSourceId,
          signal: controller.signal,
        });
        if (!mountedRef.current || controller.signal.aborted) return;
        setDraft(latest);
        if (forceReload) {
          setReloadSeq((seq) => seq + 1);
        }
        onDraftChange(latest);
      } catch (reason) {
        if (!mountedRef.current || controller.signal.aborted) return;
        setError(reason instanceof Error ? reason.message : String(reason));
      } finally {
        if (mountedRef.current && checkAbortRef.current === controller) {
          setBusy(false);
        }
      }
    },
    [projectId, onDraftChange],
  );

  useEffect(() => {
    void recheckSource(false);
  }, [recheckSource]);

  const pickVideo = async () => {
    if (!window.opendirectorDesktop?.pickLinkedVideo || savedClip || busy || readOnly) return;
    setBusy(true);
    setError("");
    try {
      const picked = await window.opendirectorDesktop.pickLinkedVideo(projectId);
      if (!mountedRef.current || !picked) return;
      if (!picked.ok) {
        setError(picked.message);
        return;
      }
      controllerRef.current?.cancelPendingRestore();
      const nextView: LinkedDraftView = {
        projectId,
        source: picked.source,
        availability: "online",
        clip: null,
      };
      setDraft(nextView);
      setReloadSeq((seq) => seq + 1);
      onDraftChange(nextView);
    } catch (reason) {
      if (!mountedRef.current) return;
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (mountedRef.current) {
        setBusy(false);
      }
    };
  };

  const openTimelineEditor = async () => {
    if (!activeSource || busy || readOnly) return;
    const targetSourceId = activeSource.sourceId;
    checkAbortRef.current?.abort();
    const controller = new AbortController();
    checkAbortRef.current = controller;
    setBusy(true);
    setError("");
    try {
      const checked = await getLinkedDraft(projectId, {
        sourceId: targetSourceId,
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted) return;

      setDraft(checked);
      onDraftChange(checked);
      if (checked.availability === "online" && checked.source?.sourceId === targetSourceId) {
        controllerRef.current?.cancelPendingRestore();
        const node = buildAdapterNode(
          checked.source,
          checked.clip ?? null,
          getStableIds(checked.source.sourceId),
          linkedSourceContentUrl(projectId, targetSourceId, reloadSeq),
        );
        setEditingSession({ node, source: checked.source });
      }
    } catch (reason) {
      if (!mountedRef.current || controller.signal.aborted) return;
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (mountedRef.current && checkAbortRef.current === controller) {
        setBusy(false);
      }
    }
  };

  if (editingSession) {
    const sessionSource = editingSession.source;
    return (
      <TimelineEditor
        node={editingSession.node}
        readOnly={readOnly}
        resources={editingSession.node.data.timeline?.importedAssets ?? []}
        onClose={() => {
          setEditingSession(null);
        }}
        onRender={() => false}
        onApply={async (nextTimeline) => {
          if (readOnly) {
            throw new Error(t("linkedDraft.error.readOnly"));
          }
          const scope = validateDraftTimelineScope(
            nextTimeline,
            sessionSource.sourceId,
          );
          if (!scope.ok) {
            throw new Error(
              t(
                scope.code === "singleClipRequired"
                  ? "linkedDraft.error.singleClipRequired"
                  : "linkedDraft.error.unsupportedDraftEdits",
              ),
            );
          }
          const { clip } = scope;
          const expectedRevision = draft?.clip?.revision ?? 0;
          try {
            const saved = await saveLinkedDraft(projectId, {
              timelineId: editingSession.node.id,
              clipId: clip.id,
              sourceId: sessionSource.sourceId,
              title: sessionSource.title,
              durationSeconds: sessionSource.durationSeconds,
              start: 0,
              inPoint: clip.inPoint,
              outPoint: Math.min(clip.outPoint, sessionSource.durationSeconds),
              expectedRevision,
            });
            setDraft(saved);
            onDraftChange(saved);
            return true;
          } catch (reason) {
            if (
              reason instanceof ApiError &&
              reason.code.startsWith("linked_source_")
            ) {
              throw new Error(
                t("linkedDraft.error.saveRestoreSource", {
                  detail: reason.message,
                }),
              );
            }
            throw reason;
          }
        }}
      />
    );
  }

  const statusLabel =
    availability === "online"
      ? t("linkedDraft.status.online")
      : availability === "offline"
        ? t("linkedDraft.status.offline")
        : availability === "modified"
          ? t("linkedDraft.status.modified")
          : t("linkedDraft.status.unbound");

  const streamUrl =
    activeSource && availability === "online"
      ? linkedSourceContentUrl(projectId, activeSource.sourceId, reloadSeq)
      : undefined;

  const savedClipOffline = Boolean(savedClip && availability !== "online");
  const hasAnySourceOrClip = Boolean(activeSource || savedClip);
  const canEdit = Boolean(streamUrl);

  const clipDuration = activeClip ? activeClip.outPoint - activeClip.inPoint : 0;
  const clipTime = Math.min(clipDuration, timelineSnapshot?.clipTime ?? 0);
  const clockOptions = { forceHours: clipDuration >= 3600, subSecond: clipDuration < 1 };
  const clipTimeReadout = t("linkedDraft.clipTimeline.timeReadout", {
    current: formatPreviewClock(clipTime, clockOptions),
    total: formatPreviewClock(clipDuration, clockOptions),
  });
  const clipPlaying = timelineSnapshot?.isClipPlaying ?? false;

  return (
    <EditorModal
      title={t("linkedDraft.modal.title")}
      subtitle={t("linkedDraft.modal.subtitle")}
      onClose={onClose}
      error={error}
      actions={
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          {!savedClip && (
            <button type="button" onClick={() => void pickVideo()} disabled={busy || readOnly}>
              {t("linkedDraft.action.pickVideo")}
            </button>
          )}
          {hasAnySourceOrClip && (
            <button
              type="button"
              onClick={() => void recheckSource(true, savedClip?.sourceId ?? activeSource?.sourceId)}
              disabled={busy}
            >
              {t("linkedDraft.action.recheckOriginal")}
            </button>
          )}
        </div>
      }
      onApply={canEdit ? () => void openTimelineEditor() : undefined}
      applyLabel={t(savedClip ? "linkedDraft.action.editInTimeline" : "linkedDraft.action.addToTimeline")}
      disabled={busy || readOnly}
    >
      <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <span
            style={{
              padding: "4px 10px",
              borderRadius: 999,
              fontSize: 12,
              fontWeight: 600,
              background:
                availability === "online"
                  ? "rgba(34, 197, 94, 0.16)"
                  : "rgba(239, 68, 68, 0.16)",
            }}
          >
            {statusLabel}
          </span>

        </div>

        {readOnly && (
          <div
            role="status"
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              padding: "10px 12px",
              borderRadius: 8,
              background: "rgba(245, 158, 11, 0.14)",
              fontSize: 13,
              lineHeight: 1.5,
            }}
          >
            <span>{t("linkedDraft.error.readOnly")}</span>
            {onRequestEdit && (
              <button type="button" onClick={onRequestEdit}>
                {t("canvas.workspace.preview.request")}
              </button>
            )}
          </div>
        )}

        {statusReason && availability !== "online" && (
          <div
            role="status"
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 6,
              padding: "10px 12px",
              borderRadius: 8,
              background: "rgba(245, 158, 11, 0.14)",
              fontSize: 13,
              lineHeight: 1.5,
            }}
          >
            <span>{statusReason}</span>
            {savedClipOffline && savedClip && (
              <span>
                {t("linkedDraft.hint.recheckOriginal", {
                  inPoint: savedClip.inPoint.toFixed(2),
                })}
              </span>
            )}
          </div>
        )}

        {hasAnySourceOrClip ? (
          <div>
            <strong>{activeSource?.title ?? savedClip?.title}</strong>
            {savedClip && !streamUrl && (
              <p>{t("linkedDraft.meta.trimValue", {
                inPoint: savedClip.inPoint.toFixed(2),
                outPoint: savedClip.outPoint.toFixed(2),
                clipDuration: (savedClip.outPoint - savedClip.inPoint).toFixed(2),
              })}</p>
            )}
            {!savedClip && <p>{t("linkedDraft.meta.unsavedHint")}</p>}
          </div>
        ) : (
          <p>{t("linkedDraft.empty.hint")}</p>
        )}

        {streamUrl && activeSource && (
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <video
              key={`${activeSource.sourceId}:${reloadSeq}`}
              ref={setVideoElement}
              src={streamUrl}
              controls={!activeClip}
              disablePictureInPicture={Boolean(activeClip)}
              disableRemotePlayback={Boolean(activeClip)}
              preload="metadata"
              aria-label={t(activeClip ? "linkedDraft.clipTimeline.aria" : "linkedDraft.sourceTimeline.aria")}
              style={{
                width: "100%",
                maxHeight: 380,
                borderRadius: 8,
                background: "#000",
              }}
            />

            {activeClip && (
              <section aria-label={t("linkedDraft.clipTimeline.aria")}>
                <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                  <button
                    type="button"
                    aria-label={t(clipPlaying ? "linkedDraft.clipTimeline.pauseAria" : "linkedDraft.clipTimeline.playAria")}
                    onClick={() => controllerRef.current?.toggleClipPlayback()}
                  >
                    <CanvasIcon name={clipPlaying ? "pause" : "play"} size={14} />
                  </button>
                  <input
                    type="range"
                    min={0}
                    max={clipDuration}
                    step="any"
                    value={clipTime}
                    aria-label={t("linkedDraft.clipTimeline.scrubberAria")}
                    aria-valuetext={clipTimeReadout}
                    onPointerDown={() => controllerRef.current?.beginClipScrub()}
                    onChange={(event) => controllerRef.current?.scrubClipTo(event.currentTarget.valueAsNumber)}
                    onPointerUp={() => controllerRef.current?.endClipScrub()}
                    onPointerCancel={() => controllerRef.current?.endClipScrub()}
                    onLostPointerCapture={() => controllerRef.current?.endClipScrub()}
                    onBlur={() => controllerRef.current?.endClipScrub()}
                    style={{ flex: 1, minWidth: 0 }}
                  />
                  <span style={{ fontVariantNumeric: "tabular-nums" }}>
                    {clipTimeReadout}
                  </span>
                </div>
                <p>
                  {t("linkedDraft.clipTimeline.rangeSummary", {
                    inTime: formatPreviewClock(activeClip.inPoint, { forceHours: activeClip.outPoint >= 3600 }),
                    outTime: formatPreviewClock(activeClip.outPoint, { forceHours: activeClip.outPoint >= 3600 }),
                  })}
                </p>
              </section>
            )}
          </div>
        )}
      </div>
    </EditorModal>
  );
}
