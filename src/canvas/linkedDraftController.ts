import type { TimelineClip, TimelineData } from "./model.ts";

export interface MediaRestoreTarget {
  readyState: number;
  currentTime: number;
  seeking: boolean;
  paused?: boolean;
  pause(): void;
  addEventListener(
    type: string,
    listener: () => void,
    options?: { once?: boolean },
  ): void;
  removeEventListener(type: string, listener: () => void): void;
}

export interface MediaPreviewPlayer extends MediaRestoreTarget {
  duration: number;
  paused: boolean;
  ended: boolean;
  play(): Promise<void> | void;
}


export interface ClipRangeBounds {
  inPoint: number;
  outPoint: number;
  sourceDuration?: number;
}

export interface LinkedPreviewSnapshot {
  clipTime: number;
  isClipPlaying: boolean;
}

export interface LinkedPreviewController {
  getSnapshot(): LinkedPreviewSnapshot | null;
  syncClip(nextClip: ClipRangeBounds | null): void;
  restoreToInPoint(inPoint: number): void;
  cancelPendingRestore(): void;
  toggleClipPlayback(): void;
  beginClipScrub(): void;
  scrubClipTo(clipOffsetSeconds: number): void;
  endClipScrub(): void;
  dispose(): void;
}

const RANGE_EPSILON = 1e-3;
const SEEK_MATCH_TOLERANCE = 0.5;

export type DraftTimelineScopeCheck =
  | { ok: true; clip: TimelineClip }
  | { ok: false; code: "singleClipRequired" | "unsupportedDraftEdits" };

/**
 * Validate that the edited timeline stays within Section 19's single-clip Draft
 * persistence scope, rejecting unsupported edits rather than silently dropping them.
 */
export function validateDraftTimelineScope(
  timeline: TimelineData,
  expectedSourceId: string,
): DraftTimelineScopeCheck {
  const visualTracks = timeline.tracks.filter((track) => track.kind === "visual");
  const visualClips = visualTracks.flatMap((track) => track.clips);
  if (
    visualClips.length !== 1 ||
    visualClips[0]!.resource.id !== expectedSourceId
  ) {
    return { ok: false, code: "singleClipRequired" };
  }
  const clip = visualClips[0]!;
  const hasOverlaysOrFonts = Boolean(
    timeline.overlays?.length || timeline.fonts?.length,
  );
  const hasTrackMute = visualTracks.some((track) => track.muted);
  const hasClipAdjustments =
    Math.abs(clip.speed - 1) > 1e-6 ||
    Math.abs(clip.volume - 1) > 1e-6 ||
    clip.muted;

  if (
    timeline.fps !== 30 ||
    timeline.tracks.length !== 1 ||
    timeline.importedAssets?.some((asset) => asset.id !== expectedSourceId) ||
    hasOverlaysOrFonts ||
    hasTrackMute ||
    hasClipAdjustments
  ) {
    return { ok: false, code: "unsupportedDraftEdits" };
  }
  return { ok: true, clip };
}

/**
 * Format media clock in MM:SS (or HH:MM:SS when >= 1 hour).
 * Adds 1ms tolerance before flooring so demuxed timestamps like 3.99999s render as 00:04.
 */
export function formatPreviewClock(
  seconds: number,
  options?: { forceHours?: boolean; subSecond?: boolean },
): string {
  const safe = Number.isFinite(seconds) ? Math.max(0, seconds) : 0;
  if (options?.subSecond) {
    const tenths = Math.round(safe * 10) / 10;
    const mins = Math.floor(tenths / 60);
    const rem = (tenths - mins * 60).toFixed(1).padStart(4, "0");
    return `${String(mins).padStart(2, "0")}:${rem}`;
  }
  const whole = Math.floor(safe + RANGE_EPSILON);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const secs = whole % 60;
  if (hours > 0 || options?.forceHours) {
    return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function deriveLinkedPreviewSnapshot(input: {
  clip: ClipRangeBounds;
  sourceTime: number;
  paused: boolean;
  ended: boolean;
  mediaDuration?: number;
}): LinkedPreviewSnapshot {
  const inPoint = Math.max(0, input.clip.inPoint);
  const outPoint = Math.max(inPoint, input.clip.outPoint);
  const clipDuration = Math.max(0, outPoint - inPoint);
  const rawTime = Number.isFinite(input.sourceTime)
    ? Math.max(0, input.sourceTime)
    : 0;
  const effectiveMediaDuration =
    Number.isFinite(input.mediaDuration) && (input.mediaDuration ?? 0) > 0
      ? input.mediaDuration!
      : input.clip.sourceDuration;

  const endedAtClipTail =
    input.ended &&
    effectiveMediaDuration !== undefined &&
    outPoint >= effectiveMediaDuration - 0.25 &&
    rawTime >= inPoint - RANGE_EPSILON;

  const effectiveSourceTime = endedAtClipTail ? Math.max(rawTime, outPoint) : rawTime;
  return {
    clipTime: Math.min(clipDuration, Math.max(0, effectiveSourceTime - inPoint)),
    isClipPlaying: !input.paused && !input.ended,
  };
}

/**
 * Pause player once ready, seek to saved `inPoint`, confirm arrival on `seeked`,
 * keep playback paused, and detach all listeners after this single restoration.
 */
export function bindOneShotInPointRestore(
  player: MediaRestoreTarget,
  inPoint: number,
  onComplete?: () => void,
  onBeforeProgrammaticSeek?: (target: number) => void,
): () => void {
  const target = Math.max(0, inPoint);
  let disposed = false;
  let retries = 0;

  const finish = (completed: boolean) => {
    if (disposed) return;
    disposed = true;
    player.removeEventListener("loadedmetadata", onMetadata);
    player.removeEventListener("canplay", onCanPlay);
    player.removeEventListener("seeked", onSeeked);
    player.removeEventListener("pointerdown", onUserControl);
    player.removeEventListener("keydown", onUserControl);
    player.removeEventListener("play", onUserControl);
    if (completed) {
      onComplete?.();
    }
  };

  const cleanup = () => finish(false);
  const onUserControl = () => finish(true);

  const onSeeked = () => {
    if (disposed) return;
    if (Math.abs(player.currentTime - target) <= 0.25) {
      player.pause();
      finish(true);
    }
  };

  const performSeek = () => {
    if (disposed || player.readyState < 1) return;
    player.pause();
    if (Math.abs(player.currentTime - target) <= 0.05 && !player.seeking) {
      player.pause();
      finish(true);
      return;
    }
    onBeforeProgrammaticSeek?.(target);
    player.currentTime = target;
  };

  const onMetadata = () => {
    performSeek();
  };

  const onCanPlay = () => {
    if (disposed) return;
    if (Math.abs(player.currentTime - target) <= 0.25 && !player.seeking) {
      player.pause();
      finish(true);
      return;
    }
    if (retries < 2) {
      retries += 1;
      performSeek();
    }
  };

  player.addEventListener("pointerdown", onUserControl);
  player.addEventListener("keydown", onUserControl);
  player.addEventListener("play", onUserControl);
  player.addEventListener("seeked", onSeeked);
  player.addEventListener("canplay", onCanPlay);

  if (player.readyState >= 1) {
    performSeek();
  } else {
    player.addEventListener("loadedmetadata", onMetadata);
  }

  return cleanup;
}

function replayBoundaryEpsilon(clip: ClipRangeBounds): number {
  const duration = Math.max(0, clip.outPoint - clip.inPoint);
  return Math.min(0.05, duration * 0.25);
}

/**
 * Keep saved-clip playback within its source bounds using the media clock.
 */
export function createLinkedPreviewController(
  player: MediaPreviewPlayer,
  initialClip: ClipRangeBounds | null,
  onChange?: (snapshot: LinkedPreviewSnapshot | null) => void,
): LinkedPreviewController {
  let clip: ClipRangeBounds | null = initialClip;
  let disposed = false;
  let scrubbing = false;
  let resumeClipAfterScrub = false;
  let pendingProgrammaticPlay = false;
  let programmaticSeek: { active: boolean; target: number } = {
    active: false,
    target: 0,
  };
  let deferredSeekTarget: number | null = null;
  let pendingRestore: { inPoint: number; cleanup: () => void } | null = null;

  const clampTargetTime = (targetSeconds: number): number => {
    const nonNegative = Math.max(0, targetSeconds);
    if (Number.isFinite(player.duration) && player.duration > 0) {
      return Math.min(nonNegative, player.duration);
    }
    if (clip?.sourceDuration && Number.isFinite(clip.sourceDuration)) {
      return Math.min(nonNegative, clip.sourceDuration);
    }
    return nonNegative;
  };

  const computeSnapshot = (): LinkedPreviewSnapshot | null => {
    if (!clip || clip.outPoint <= clip.inPoint) {
      return null;
    }
    const waitingInitialRestore = pendingRestore !== null;
    const effectiveSourceTime = waitingInitialRestore
      ? pendingRestore!.inPoint
      : deferredSeekTarget !== null && player.readyState < 1
        ? deferredSeekTarget
        : player.currentTime;
    return deriveLinkedPreviewSnapshot({
      clip,
      sourceTime: effectiveSourceTime,
      paused: waitingInitialRestore ? true : Boolean(player.paused),
      ended: waitingInitialRestore ? false : Boolean(player.ended),
      mediaDuration: player.duration,
    });
  };

  const emit = () => {
    if (disposed) return;
    onChange?.(computeSnapshot());
  };

  const cancelPendingRestore = () => {
    if (!pendingRestore) return;
    const current = pendingRestore;
    pendingRestore = null;
    current.cleanup();
  };

  const programmaticSeekTo = (targetSeconds: number) => {
    const clamped = clampTargetTime(targetSeconds);
    if (player.readyState < 1) {
      deferredSeekTarget = clamped;
      return;
    }
    deferredSeekTarget = null;
    if (Math.abs(player.currentTime - clamped) > 1e-4) {
      programmaticSeek = { active: true, target: clamped };
      player.currentTime = clamped;
    } else if (!player.seeking) {
      programmaticSeek = { active: false, target: clamped };
    }
  };

  const requestProgrammaticPlay = () => {
    pendingProgrammaticPlay = true;
    try {
      const maybePromise = player.play();
      if (maybePromise && typeof maybePromise.catch === "function") {
        maybePromise.catch(() => {
          pendingProgrammaticPlay = false;
          emit();
        });
      }
    } catch {
      pendingProgrammaticPlay = false;
    }
  };

  const pauseAtOutPoint = (activeClip: ClipRangeBounds) => {
    pendingProgrammaticPlay = false;
    player.pause();
    if (player.currentTime > activeClip.outPoint + 1e-4) {
      programmaticSeekTo(activeClip.outPoint);
    }
    emit();
  };

  const onPlay = () => {
    if (disposed) return;
    if (pendingProgrammaticPlay) {
      pendingProgrammaticPlay = false;
    } else {
      cancelPendingRestore();
    }
    emit();
  };

  const onPause = () => {
    if (disposed) return;
    emit();
  };

  const onEnded = () => {
    if (disposed) return;
    pendingProgrammaticPlay = false;
    emit();
  };

  const onSeeking = () => {
    if (disposed) return;
    const matchesProgrammatic =
      programmaticSeek.active &&
      Math.abs(player.currentTime - programmaticSeek.target) <=
        SEEK_MATCH_TOLERANCE;
    if (!matchesProgrammatic) {
      programmaticSeek = { active: false, target: 0 };
      deferredSeekTarget = null;
      cancelPendingRestore();
      if (clip) {
        programmaticSeekTo(Math.min(clip.outPoint, Math.max(clip.inPoint, player.currentTime)));
      }
    }
    emit();
  };

  const onSeeked = () => {
    if (disposed) return;
    if (!player.seeking) {
      programmaticSeek = { active: false, target: 0 };
    }
    if (
      !scrubbing &&
      clip &&
      !player.paused &&
      player.currentTime >= clip.outPoint
    ) {
      pauseAtOutPoint(clip);
      return;
    }
    emit();
  };

  const onTimeUpdate = () => {
    if (disposed) return;
    if (
      !scrubbing &&
      clip &&
      !player.paused &&
      player.currentTime >= clip.outPoint
    ) {
      pauseAtOutPoint(clip);
      return;
    }
    emit();
  };

  const onLoadedMetadata = () => {
    if (disposed) return;
    if (deferredSeekTarget !== null && player.readyState >= 1) {
      const target = deferredSeekTarget;
      deferredSeekTarget = null;
      programmaticSeekTo(target);
    }
    emit();
  };

  const events: ReadonlyArray<[string, () => void]> = [
    ["play", onPlay],
    ["pause", onPause],
    ["ended", onEnded],
    ["seeking", onSeeking],
    ["seeked", onSeeked],
    ["timeupdate", onTimeUpdate],
    ["loadedmetadata", onLoadedMetadata],
    ["durationchange", onLoadedMetadata],
  ];

  for (const [type, listener] of events) {
    player.addEventListener(type, listener);
  }

  return {
    getSnapshot: computeSnapshot,

    syncClip(nextClip: ClipRangeBounds | null) {
      if (disposed) return;
      clip = nextClip && nextClip.outPoint > nextClip.inPoint ? nextClip : null;
      if (!clip) {
        scrubbing = false;
        resumeClipAfterScrub = false;
      } else if (
        !scrubbing &&
        !player.paused &&
        player.currentTime >= clip.outPoint
      ) {
        pauseAtOutPoint(clip);
        return;
      }
      emit();
    },

    restoreToInPoint(inPoint: number) {
      if (disposed) return;
      cancelPendingRestore();
      scrubbing = false;
      resumeClipAfterScrub = false;
      pendingProgrammaticPlay = false;
      deferredSeekTarget = null;
      const target = Math.max(0, inPoint);
      let restoreCompleted = false;
      const cleanup = bindOneShotInPointRestore(
        player,
        target,
        () => {
          restoreCompleted = true;
          pendingRestore = null;
          emit();
        },
        (seekTarget) => {
          programmaticSeek = { active: true, target: clampTargetTime(seekTarget) };
        },
      );
      if (!restoreCompleted) {
        pendingRestore = { inPoint: target, cleanup };
      }
      emit();
    },

    cancelPendingRestore,

    toggleClipPlayback() {
      if (disposed || !clip || clip.outPoint <= clip.inPoint) return;
      cancelPendingRestore();
      if (!player.paused && !player.ended) {
        pendingProgrammaticPlay = false;
        player.pause();
        emit();
        return;
      }

      const endEps = replayBoundaryEpsilon(clip);
      const shouldRestartAtInPoint =
        player.ended ||
        player.currentTime < clip.inPoint - RANGE_EPSILON ||
        player.currentTime >= clip.outPoint - endEps;

      if (shouldRestartAtInPoint) {
        programmaticSeekTo(clip.inPoint);
      }
      if (player.paused || player.ended) {
        requestProgrammaticPlay();
      }
      emit();
    },

    beginClipScrub() {
      if (disposed || !clip || clip.outPoint <= clip.inPoint) return;
      cancelPendingRestore();
      scrubbing = true;
      resumeClipAfterScrub = !player.paused && !player.ended;
      },

    scrubClipTo(clipOffsetSeconds: number) {
      if (disposed || !clip || clip.outPoint <= clip.inPoint) return;
      cancelPendingRestore();
      const clipDuration = Math.max(0, clip.outPoint - clip.inPoint);
      const clampedOffset = Math.min(
        clipDuration,
        Math.max(0, Number.isFinite(clipOffsetSeconds) ? clipOffsetSeconds : 0),
      );
      const targetSourceTime = clip.inPoint + clampedOffset;

      if (!scrubbing) {
        const wasPlaying = !player.paused && !player.ended;
        if (wasPlaying) {
          const endEps = replayBoundaryEpsilon(clip);
          if (targetSourceTime >= clip.outPoint - endEps) {
            programmaticSeekTo(clip.outPoint);
            pauseAtOutPoint(clip);
            return;
          }
        }
        programmaticSeekTo(targetSourceTime);
        emit();
        return;
      }

      if (!resumeClipAfterScrub && !player.paused) {
        player.pause();
      }
      programmaticSeekTo(targetSourceTime);
      emit();
    },

    endClipScrub() {
      if (!scrubbing || disposed) return;
      scrubbing = false;
      const shouldResume = resumeClipAfterScrub;
      resumeClipAfterScrub = false;
      if (shouldResume && clip && clip.outPoint > clip.inPoint) {
        const endEps = replayBoundaryEpsilon(clip);
        const currentTarget =
          deferredSeekTarget !== null ? deferredSeekTarget : player.currentTime;
        if (currentTarget >= clip.outPoint - endEps) {
          pauseAtOutPoint(clip);
          return;
        }
        if (player.paused || player.ended) {
          requestProgrammaticPlay();
        }
      }
      emit();
    },

    dispose() {
      if (disposed) return;
      disposed = true;
      cancelPendingRestore();
      deferredSeekTarget = null;
      pendingProgrammaticPlay = false;
      programmaticSeek = { active: false, target: 0 };
      for (const [type, listener] of events) {
        player.removeEventListener(type, listener);
      }
    },
  };
}
