/** Serialize saves, replacing only an unstarted automatic save at the tail.
 * Explicit saves are barriers: work before them cannot absorb later edits. */
export interface SaveQueueEntryOptions {
  automatic?: boolean;
  isCurrent?: () => boolean;
}

export class SaveQueue<T> {
  private tail = Promise.resolve(true);
  private queued = 0;
  private saving?: { value: T };
  private idleMerging = false;
  private pending?: {
    value: T;
    key?: string;
    automatic: boolean;
    isCurrent?: () => boolean;
    promise: Promise<boolean>;
  };

  private readonly save: (value: T) => Promise<boolean>;
  constructor(save: (value: T) => Promise<boolean>) {
    this.save = save;
  }

  get busy() {
    return this.queued > 0 || this.idleMerging;
  }

  get inFlight() {
    return this.saving !== undefined || this.idleMerging;
  }

  get activeSave() {
    return this.saving?.value;
  }

  get hasQueuedSave() {
    return this.queued > 0;
  }

  runWhenIdle(merge: () => void | Promise<void>): boolean {
    if (this.busy) return false;
    this.idleMerging = true;
    this.tail = this.tail.then(merge)
      .then(() => true, () => false)
      .finally(() => { this.idleMerging = false; });
    return true;
  }

  enqueue(
    value: T,
    key?: string,
    options: SaveQueueEntryOptions = {},
  ): Promise<boolean> {
    if (key !== undefined && this.pending?.key === key) {
      this.pending.value = value;
      this.pending.automatic = options.automatic ?? false;
      this.pending.isCurrent = options.isCurrent;
      return this.pending.promise;
    }
    this.queued += 1;
    const task: {
      value: T;
      key?: string;
      automatic: boolean;
      isCurrent?: () => boolean;
      promise: Promise<boolean>;
    } = {
      value,
      key,
      automatic: options.automatic ?? false,
      isCurrent: options.isCurrent,
      promise: this.tail
        .then(async () => {
          if (this.pending === task) this.pending = undefined;
          if (task.automatic && task.isCurrent && !task.isCurrent()) return true;
          this.saving = task;
          try {
            return await this.save(task.value);
          } finally {
            this.saving = undefined;
          }
        })
        .finally(() => {
          this.queued -= 1;
        }),
    };
    this.pending = key === undefined ? undefined : task;
    // A failure must not block the next explicit save or a project switch.
    this.tail = task.promise.catch(() => false);
    return task.promise;
  }

  wait() {
    return this.tail;
  }
}
