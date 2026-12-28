import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { errorMessage, sessionId } from "../../../backend/api.ts";
import { creationClient } from "../../../backend/creationClient.ts";
import {
  type EditingState, type EditHandoffNotice, claimIdleProject, confirmEditHandoff, getEditingState,
  installEditingState, isHandoffLocked, lockHandoff, readEditingState, takeEditingOwnership,
} from "../../../backend/editSession.ts";
import { activeBackendProjectId, serializeSessionChange } from "../../../backend/projects.ts";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";
import { handoffKeptMessage, prepareWorkspaceHandoff, workspaceBusy } from "./editHandoff.ts";
import { workspaceProjection } from "../../../backend/workspace.ts";
import { editVersions, type FirstEdit } from "./firstEdit.ts";
import { isLanWorkspace } from "./workspaceHost.ts";
import "./edit-session.css";

const OWNER_RELOAD_GRACE_MS = 2000;
const HANDOFF_LIFETIME_MS = 30_000;

export function useEditSession(rt: WorkspaceRuntime) {
  const { doc, ready, switching } = rt;
  const [working, setWorking] = useState(false);
  const [handoffBusy, setHandoffBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef(false);
  const intent = useRef<AbortController | null>(null);
  const lastHandoff = useRef<string | undefined>(undefined);
  const current = useRef(rt);
  current.current = rt;

  useEffect(() => {
    if (!ready || switching) return;
    let stopped = false;
    const controller = new AbortController();
    let pushVersion = 0;
    const client = creationClient(doc.id);
    let hidden = false;
    let waiting = getEditingState(doc.id)?.mode === "preview";
    let claimTimer: number | undefined;
    const cancelClaim = () => {
      window.clearTimeout(claimTimer);
      claimTimer = undefined;
    };
    const active = () => !stopped && !hidden && activeBackendProjectId() === doc.id;
    const canClaim = () => active() && !isHandoffLocked(doc.id) && document.visibilityState === "visible" && document.hasFocus()
      && getEditingState(doc.id)?.available;
    const claim = () => {
      claimTimer = undefined;
      if (!waiting || !canClaim()) return;
      void run(() => serializeSessionChange(async () => {
        if (!waiting || !canClaim()) return;
        waiting = false;
        try {
          const response = await claimIdleProject(doc.id);
          if (active()) apply(response);
          waiting = response.mode === "preview";
        } finally {
          client.restartSubscription();
        }
      }));
    };
    const scheduleClaim = () => {
      if (waiting && canClaim() && claimTimer === undefined)
        claimTimer = window.setTimeout(claim, OWNER_RELOAD_GRACE_MS);
    };
    const apply = (state: EditingState) => {
      installEditingState(doc.id, state);
      if (state.mode === "edit") waiting = false;
      if (state.available) scheduleClaim();
      else cancelClaim();
    };
    const unlisten = client.listenEditSession((state) => {
      pushVersion++;
      if (active() && !pending.current) apply(state);
    });
    const onFocus = () => {
      waiting = getEditingState(doc.id)?.mode === "preview";
      scheduleClaim();
    };
    const onPageHide = () => {
      intent.current?.abort();
      hidden = true;
      cancelClaim();
    };
    const handleHandoff = async (notice: EditHandoffNotice) => {
      if (notice.status !== "pending" || notice.fromSession !== sessionId ||
          !active() || lastHandoff.current === notice.id || isHandoffLocked(doc.id) ||
          getEditingState(doc.id)?.mode !== "edit") return;
      lastHandoff.current = notice.id;
      const ownsSession = () => active() && notice.fromSession === sessionId;
      const expires = performance.now() + HANDOFF_LIFETIME_MS;
      const busy = workspaceBusy(current.current);
      const release = busy ? undefined : lockHandoff(doc.id);
      try {
        if (release) flushSync(() => setHandoffBusy(true));
        const result = busy
          ? { ok: false, reason: "busy" } as const
          : await prepareWorkspaceHandoff(current.current);
        if (!ownsSession() || getEditingState(doc.id)?.mode !== "edit") return;
        const version = pushVersion;
        const state = await confirmEditHandoff(doc.id, notice.id, result.ok, result.ok ? "" : result.reason);
        if (!ownsSession()) return;
        if (state.mode === "preview" || version === pushVersion) apply(state);
        if (!result.ok) current.current.notify(handoffKeptMessage(result.reason));
      } catch {
        if (!ownsSession()) return;
        const version = pushVersion;
        let state = await confirmEditHandoff(doc.id, notice.id, false, "canceled").catch(() => undefined);
        if (!state) {
          if (release) await new Promise(resolve => setTimeout(resolve, Math.max(0, expires - performance.now())));
          if (!ownsSession()) return;
          state = await readEditingState(doc.id, { signal: AbortSignal.timeout(5000) }).catch(() => undefined);
        }
        if (!ownsSession() || (version !== pushVersion && state?.mode === "edit")) return;
        apply(state ?? { mode: "preview" });
        if (!state) client.restartSubscription();
        if (state?.mode === "edit") current.current.notify(handoffKeptMessage("rejected"));
      } finally {
        if (release) {
          release();
          setHandoffBusy(false);
        }
      }
    };
    let handoffs = Promise.resolve();
    const unlistenHandoff = client.listenEditHandoff((notice) => {
      handoffs = handoffs.then(() => handleHandoff(notice));
    });
    const onPageShow = (event: PageTransitionEvent) => {
      hidden = false;
      if (!event.persisted || !active() || pending.current) return;
      void serializeSessionChange(async () => {
        if (!active() || pending.current) return;
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]);
        const version = pushVersion;
        const previous = getEditingState(doc.id);
        const state = await readEditingState(doc.id, { signal });
        if (active() && !pending.current &&
            pushVersion === version && getEditingState(doc.id) === previous) {
          apply(state);
        }
      }).catch(() => {});
    };
    window.addEventListener("focus", onFocus);
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      intent.current?.abort();
      stopped = true;
      cancelClaim();
      controller.abort();
      unlisten();
      window.removeEventListener("focus", onFocus);
      window.removeEventListener("pagehide", onPageHide);
      unlistenHandoff();
      window.removeEventListener("pageshow", onPageShow);
    };
  }, [doc.id, ready, switching]);

  const run = async (operation: () => Promise<void>) => {
    if (pending.current) return;
    pending.current = true;
    setWorking(true);
    setError("");
    try {
      await operation();
    } catch (error) {
      setError(errorMessage(error));
    } finally {
      pending.current = false;
      setWorking(false);
    }
  };

  const firstEdit = useCallback<FirstEdit>((ids, apply, settled, validate) => {
    if (pending.current || !ready || switching || rt.switchPending.current || isHandoffLocked(doc.id)) return false;
    const basis = workspaceProjection(doc.id).basis;
    const versions = basis && editVersions(basis, ids);
    if (!versions) return false;
    const installed = rt.projectInstallVersion.current;
    const controller = new AbortController();
    intent.current = controller;
    const cancel = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      controller.abort();
    };
    window.addEventListener("keydown", cancel, true);
    const active = () => rt.mounted.current && activeBackendProjectId() === doc.id &&
      !rt.switchPending.current && rt.projectInstallVersion.current === installed;
    void run(() => serializeSessionChange(async () => {
      const client = creationClient(doc.id);
      const { signal } = controller;
      try {
        if (signal.aborted || !active() || getEditingState(doc.id)?.mode !== "preview") return;
        const state = await takeEditingOwnership(doc.id, signal);
        if (!active() || state.mode !== "edit") return;
        if (ids.length || validate) await client.readSnapshotForVersion();
        const confirmed = await readEditingState(doc.id, { signal: AbortSignal.timeout(5000) });
        if (!active()) return;
        flushSync(() => {
          setWorking(false);
          installEditingState(doc.id, confirmed);
        });
        if (signal.aborted || !active() || getEditingState(doc.id)?.mode !== "edit" || isHandoffLocked(doc.id)) return;
        if ((ids.length && editVersions(client.snapshot, ids) !== versions) ||
            (validate && !validate(basis, client.snapshot))) {
          current.current.notify(rt.t("canvas.workspace.handoff.changed"), { error: true });
          return;
        }
        apply(current.current);
      } catch (error) {
        if (active()) {
          const state = await readEditingState(doc.id, { signal: AbortSignal.timeout(5000) }).catch(() => undefined);
          if (active() && state) installEditingState(doc.id, state);
          if (!signal.aborted && active()) {
            if (state?.mode === "edit") current.current.notify(errorMessage(error), { error: true });
            else throw error;
          }
        }
      } finally {
        window.removeEventListener("keydown", cancel, true);
        settled?.();
        intent.current = null;
        client.restartSubscription();
      }
    }));
    return true;
  }, [doc.id, ready, switching, rt]);

  rt.firstEdit = ready && !switching && getEditingState(doc.id)?.mode === "preview" &&
    !window.opendirectorDesktop && !isLanWorkspace() ? firstEdit : undefined;

  return {
    cancel: intent.current ? () => intent.current?.abort() : undefined,
    working: working || handoffBusy,
    handoffBusy,
    error,
    request: () => run(() => serializeSessionChange(async () => {
      if (activeBackendProjectId() !== doc.id) return;
      try {
        installEditingState(doc.id, await takeEditingOwnership(doc.id));
      } finally {
        creationClient(doc.id).restartSubscription();
      }
    })),
  };
}

export type EditSession = ReturnType<typeof useEditSession>;
