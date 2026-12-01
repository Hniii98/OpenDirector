import assert from "node:assert/strict";
import test from "node:test";
import {
  createLinkedPreviewController,
  formatPreviewClock,
  type ClipRangeBounds,
  type LinkedPreviewSnapshot,
  type MediaPreviewPlayer,
} from "../src/canvas/linkedDraftController.ts";

class FakeVideoPlayer implements MediaPreviewPlayer {
  readyState = 0;
  duration = 30;
  paused = true;
  ended = false;
  seeking = false;
  private _currentTime = 0;
  private listeners = new Map<string, Set<() => void>>();
  readonly visitedTimes: number[] = [];

  constructor(duration = 30, initialReadyState = 0) {
    this.duration = duration;
    this.readyState = initialReadyState;
  }

  get currentTime(): number {
    return this._currentTime;
  }

  set currentTime(value: number) {
    const clamped = Math.max(0, Math.min(this.duration, value));
    this._currentTime = clamped;
    this.visitedTimes.push(clamped);
    if (clamped < this.duration) {
      this.ended = false;
    }
    this.seeking = true;
    this.emit("seeking");
    this.seeking = false;
    this.emit("timeupdate");
    this.emit("seeked");
  }

  play(): Promise<void> {
    if (this.ended && this._currentTime >= this.duration) {
      // Browser native play from ended restarts at 0 only when not pre-seeked;
      // clip replay pre-seeks to inPoint before calling play().
      this._currentTime = 0;
      this.visitedTimes.push(0);
    }
    this.ended = false;
    this.paused = false;
    this.emit("play");
    return Promise.resolve();
  }

  pause(): void {
    if (this.paused) return;
    this.paused = true;
    this.emit("pause");
  }

  loadMetadata(): void {
    this.readyState = 1;
    this.emit("loadedmetadata");
  }

  /** Simulate native media advancing to `nextTime` during playback. */
  advancePlaybackTo(nextTime: number): void {
    assert.equal(this.paused, false, "expected player to be playing");
    this._currentTime = Math.min(this.duration, Math.max(0, nextTime));
    this.visitedTimes.push(this._currentTime);
    this.emit("timeupdate");
  }

  /** Simulate natural media end (`pause` followed by `ended`, holding end frame). */
  reachNaturalEnd(finalTime = this.duration): void {
    this._currentTime = finalTime;
    this.visitedTimes.push(finalTime);
    this.paused = true;
    this.ended = true;
    this.emit("timeupdate");
    this.emit("pause");
    this.emit("ended");
  }

  /** Simulate user dragging or clicking the native <video controls> scrubber. */
  userSeekNativeControls(targetTime: number): void {
    this.emit("pointerdown");
    this.currentTime = targetTime;
  }

  /** Simulate user clicking the native <video controls> Play button. */
  userPlayNativeControls(): void {
    this.emit("pointerdown");
    void this.play();
  }

  listenerCount(): number {
    let total = 0;
    for (const set of this.listeners.values()) {
      total += set.size;
    }
    return total;
  }

  addEventListener(
    type: string,
    listener: () => void,
    options?: { once?: boolean },
  ): void {
    let bucket = this.listeners.get(type);
    if (!bucket) {
      bucket = new Set();
      this.listeners.set(type, bucket);
    }
    if (options?.once) {
      const wrapped = () => {
        bucket!.delete(wrapped);
        listener();
      };
      bucket.add(wrapped);
      return;
    }
    bucket.add(listener);
  }

  removeEventListener(type: string, listener: () => void): void {
    this.listeners.get(type)?.delete(listener);
  }

  private emit(type: string): void {
    const bucket = this.listeners.get(type);
    if (!bucket) return;
    for (const listener of [...bucket]) {
      listener();
    }
  }
}

test("saved clip playback walkthrough on a 30s source with a 3-12s clip", () => {
  const player = new FakeVideoPlayer(30, 0);
  const clip: ClipRangeBounds = { inPoint: 3, outPoint: 12, sourceDuration: 30 };
  const state: { latest: LinkedPreviewSnapshot | null } = { latest: null };
  const current = (): LinkedPreviewSnapshot => {
    assert.ok(state.latest);
    return state.latest;
  };

  const controller = createLinkedPreviewController(player, clip, (snapshot) => {
    state.latest = snapshot;
  });

  // Before metadata arrives, the clip clock starts at zero.
  controller.restoreToInPoint(clip.inPoint);
  assert.equal(formatPreviewClock(current().clipTime), "00:00");

  player.loadMetadata();
  assert.equal(player.paused, true);
  assert.equal(player.currentTime, 3);
  assert.equal(formatPreviewClock(player.currentTime), "00:03");
  assert.equal(formatPreviewClock(current().clipTime), "00:00");

  // Clear startup history so we can verify zero-jump never happens hereafter.
  player.visitedTimes.length = 0;

  // 2. Drag clip timeline to 4s while paused -> source seeks to 00:07 and stays paused
  controller.beginClipScrub();
  controller.scrubClipTo(4);
  controller.endClipScrub();
  assert.equal(player.paused, true);
  assert.equal(player.currentTime, 7);
  assert.equal(formatPreviewClock(player.currentTime), "00:07");
  assert.equal(formatPreviewClock(current().clipTime), "00:04");

  // 3. Click clip play inside range -> plays from 00:07 and pauses at out-point 00:12 (00:09 / 00:09)
  controller.toggleClipPlayback();
  assert.equal(player.paused, false);
  assert.equal(player.currentTime, 7);
  assert.equal(current().isClipPlaying, true);

  player.advancePlaybackTo(10);
  assert.equal(player.paused, false);
  assert.equal(formatPreviewClock(current().clipTime), "00:07");

  player.advancePlaybackTo(12.04);
  assert.equal(player.paused, true);
  assert.equal(player.currentTime, 12);
  assert.equal(formatPreviewClock(player.currentTime), "00:12");
  assert.equal(formatPreviewClock(current().clipTime), "00:09");

  // 4. Click clip play again at out-point -> jumps to in-point 00:03 and replays
  controller.toggleClipPlayback();
  assert.equal(player.paused, false);
  assert.equal(player.currentTime, 3);
  assert.equal(formatPreviewClock(current().clipTime), "00:00");
  assert.equal(
    player.visitedTimes.includes(0),
    false,
    "must never jump to 00:00 when inPoint is 3s",
  );

  // Native media events cannot lift the saved clip bounds.
  player.userSeekNativeControls(10);
  player.advancePlaybackTo(12.5);
  assert.equal(player.paused, true);
  assert.equal(player.currentTime, 12);
  player.userSeekNativeControls(20);
  assert.equal(player.currentTime, 12);
  assert.equal(
    player.visitedTimes.includes(0),
    false,
    "source and clip interactions must never jump to 00:00",
  );

  controller.dispose();
  assert.equal(player.listenerCount(), 0);
});

test("out-point equal to source end preserves final frame on ended and replays from saved in-point", () => {
  const player = new FakeVideoPlayer(30, 1);
  const clip: ClipRangeBounds = { inPoint: 6, outPoint: 30, sourceDuration: 30 };
  const state: { latest: LinkedPreviewSnapshot | null } = { latest: null };
  const current = (): LinkedPreviewSnapshot => {
    assert.ok(state.latest);
    return state.latest;
  };

  const controller = createLinkedPreviewController(player, clip, (snapshot) => {
    state.latest = snapshot;
  });

  controller.restoreToInPoint(clip.inPoint);
  assert.equal(player.currentTime, 6);
  assert.equal(player.paused, true);
  player.visitedTimes.length = 0;

  controller.toggleClipPlayback();
  assert.equal(player.paused, false);

  // Browser fires natural ended slightly before or at nominal duration (e.g. 29.97s)
  player.reachNaturalEnd(29.97);
  assert.equal(player.paused, true);
  assert.equal(player.ended, true);
  assert.equal(player.currentTime, 29.97);
  assert.equal(formatPreviewClock(current().clipTime), "00:24");
  assert.equal(player.visitedTimes.includes(0), false);

  // Clicking clip play again jumps to saved inPoint (6s), never 0s
  controller.toggleClipPlayback();
  assert.equal(player.paused, false);
  assert.equal(player.ended, false);
  assert.equal(player.currentTime, 6);
  assert.equal(formatPreviewClock(current().clipTime), "00:00");
  assert.equal(player.visitedTimes.includes(0), false);

  controller.dispose();
  assert.equal(player.listenerCount(), 0);
});

test("scrubbing while playing keeps the saved clip bounds", () => {
  const player = new FakeVideoPlayer(30, 1);
  const clip: ClipRangeBounds = { inPoint: 3, outPoint: 12, sourceDuration: 30 };
  const state: { latest: LinkedPreviewSnapshot | null } = { latest: null };
  const current = (): LinkedPreviewSnapshot => {
    assert.ok(state.latest);
    return state.latest;
  };

  const controller = createLinkedPreviewController(player, clip, (snapshot) => {
    state.latest = snapshot;
  });

  controller.restoreToInPoint(3);
  player.userPlayNativeControls();
  player.advancePlaybackTo(14);
  assert.equal(player.paused, true);
  assert.equal(player.currentTime, 12);

  controller.toggleClipPlayback();
  assert.equal(player.currentTime, 3);
  assert.equal(player.paused, false);

  // Dragging clip slider during clip playback continues playing from new offset and stops at 12s
  controller.beginClipScrub();
  controller.scrubClipTo(5);
  controller.endClipScrub();
  assert.equal(player.currentTime, 8);
  assert.equal(player.paused, false);

  player.advancePlaybackTo(12.02);
  assert.equal(player.paused, true);
  assert.equal(player.currentTime, 12);

  // Syncing an updated clip receipt updates bounds without resetting playhead to 0
  controller.syncClip({ inPoint: 5, outPoint: 16, sourceDuration: 30 });
  assert.equal(current().clipTime, 7);

  controller.dispose();
  assert.equal(player.listenerCount(), 0);
});

test("clock and duration formatters handle demuxer float jitter and long videos", () => {
  assert.equal(formatPreviewClock(0), "00:00");
  assert.equal(formatPreviewClock(3.99999), "00:04");
  assert.equal(formatPreviewClock(8.99999), "00:09");
  assert.equal(formatPreviewClock(3661), "01:01:01");
  assert.equal(formatPreviewClock(12, { forceHours: true }), "00:00:12");
});
