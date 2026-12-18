import { useCallback, useEffect, useRef, useState } from "react";
import {
  creationClient,
  type LinkedReadinessResponse,
} from "../../backend/creationClient.ts";
import { useT } from "../../i18n/I18nProvider.tsx";
import { LinkedModalDialog } from "./LinkedMediaDialogs.tsx";
import {
  evaluateReadinessGate,
  partitionReadinessItems,
  linkedStatusKey,
} from "./linkedMediaState.ts";
export type { ReadinessGateDecision } from "./linkedMediaState.ts";
export { evaluateReadinessGate } from "./linkedMediaState.ts";

function importFailureKey(status: string) {
  if (status === "interrupted")
    return "linkedMedia.status.interrupted" as const;
  if (status === "cancelled") return "linkedMedia.status.cancelled" as const;
  return "linkedMedia.status.failed" as const;
}

export interface LinkedReadinessDialogProps {
  open: boolean;
  initialCheck?: boolean;
  projectId: string;
  assetIds: string[];
  importIds?: string[];
  submitLabel?: string;
  onCancel: () => void;
  onSubmit: () => void;
  onRelinkAsset?: (
    assetId: string,
    bindingVersion?: number | null,
  ) => Promise<boolean>;
  onRelinkFolder?: (assetIds: string[]) => Promise<unknown>;
  onReplaceAsset?: (assetId: string, name: string, availability?: string) => void;
  onRetryImport?: (importId: string, reselect?: boolean) => Promise<void>;
}

export function LinkedReadinessDialog({
  open,
  initialCheck = false,
  projectId,
  assetIds,
  importIds = [],
  submitLabel,
  onCancel,
  onSubmit,
  onRelinkAsset,
  onRelinkFolder,
  onReplaceAsset,
  onRetryImport,
}: LinkedReadinessDialogProps) {
  const t = useT();
  const [report, setReport] = useState<LinkedReadinessResponse | null>(null);
  const [error, setError] = useState("");
  const [checking, setChecking] = useState(false);
  const requestSeqRef = useRef(0);

  const runCheck = useCallback(
    async (recover?: () => Promise<unknown>) => {
      if (!open) return;
      const seq = ++requestSeqRef.current;
      setChecking(true);
      setError("");
      try {
        if (recover) {
          await recover();
          if (requestSeqRef.current !== seq) return;
        }
        const res = await creationClient(projectId).checkLinkedReadiness(
          assetIds,
          importIds,
        );
        if (requestSeqRef.current !== seq) return;
        setReport(res);
      } catch (reason) {
        if (requestSeqRef.current !== seq) return;
        setReport(null);
        setError(
          reason instanceof Error
            ? reason.message
            : t("linkedMedia.status.failed"),
        );
      } finally {
        if (requestSeqRef.current === seq) {
          setChecking(false);
        }
      }
    },
    [assetIds, importIds, open, projectId, t],
  );

  useEffect(() => {
    if (!open || initialCheck) {
      requestSeqRef.current += 1;
      setReport(null);
      setChecking(false);
      return;
    }
    setReport(null);
    void runCheck();
    return () => {
      requestSeqRef.current += 1;
    };
  }, [open, initialCheck, runCheck]);

  useEffect(() => {
    if (!open || !report) return;
    const gateNow = evaluateReadinessGate(report, false);
    if (gateNow.status !== "pending") return;
    const timer = window.setTimeout(() => {
      void runCheck();
    }, 600);
    return () => window.clearTimeout(timer);
  }, [open, report, runCheck]);

  if (!open) return null;
  const gate = evaluateReadinessGate(
    initialCheck ? null : report,
    initialCheck || checking,
  );
  const { failedAssets, pendingAssets, failedImports, pendingImports } =
    partitionReadinessItems(report);

  const handleCancel = () => {
    requestSeqRef.current += 1;
    onCancel();
  };

  return (
    <LinkedModalDialog
      open={open}
      label={t("linkedMedia.readiness.title")}
      onClose={handleCancel}
    >
      <h2>{t("linkedMedia.readiness.title")}</h2>
      <p>
        {error ||
          (gate.status === "ready"
            ? t("linkedMedia.readiness.readyHint")
            : gate.status === "failed"
              ? t("linkedMedia.readiness.failedHint")
              : t("linkedMedia.readiness.verifyingHint"))}
      </p>

      <div className="cw-linked-list">
        {failedAssets.map((item) => (
          <div key={item.assetId}>
            <div>
              <div>{item.name}</div>
              <div role="alert">{t(linkedStatusKey(item.availability))}</div>
              {item.availability === "access_denied" ? (
                <div>{t("linkedMedia.readiness.accessDeniedHint")}</div>
              ) : item.availability === "changed" ? (
                <div>{t("linkedMedia.readiness.changedHint")}</div>
              ) : null}
            </div>
            <div className="cw-linked-actions">
              {item.availability === "access_denied" ? (
                <button type="button" onClick={() => void runCheck()}>
                  {t("linkedMedia.actions.recheck")}
                </button>
              ) : null}
              {item.availability === "changed" && onReplaceAsset ? (
                <button
                  type="button"
                  disabled={checking}
                  onClick={() => onReplaceAsset(item.assetId, item.name, item.availability)}
                >
                  {t("linkedMedia.actions.replace")}
                </button>
              ) : null}
              {onRelinkAsset ? (
                <button
                  type="button"
                  disabled={checking}
                  onClick={() =>
                    void runCheck(() =>
                      onRelinkAsset(item.assetId, item.bindingVersion),
                    )
                  }
                >
                  {t("linkedMedia.actions.relink")}
                </button>
              ) : null}
            </div>
          </div>
        ))}
        {failedImports.map((imp) => (
          <div key={imp.importId}>
            <div>
              <div>{imp.relativePath}</div>
              <div role="alert">{t(importFailureKey(imp.status))}</div>
            </div>
            {onRetryImport ? (
              <div className="cw-linked-actions">
                <button
                  type="button"
                  disabled={checking}
                  onClick={() =>
                    void runCheck(() => onRetryImport(imp.importId, false))
                  }
                >
                  {t("linkedMedia.actions.retry")}
                </button>
                <button
                  type="button"
                  disabled={checking}
                  onClick={() =>
                    void runCheck(() => onRetryImport(imp.importId, true))
                  }
                >
                  {t("linkedMedia.actions.reselect")}
                </button>
              </div>
            ) : null}
          </div>
        ))}
        {[...pendingAssets, ...pendingImports].map((entry) => {
          const key = "assetId" in entry ? entry.assetId : entry.importId;
          const label = "name" in entry ? entry.name : entry.relativePath;
          return (
            <div key={key}>
              <span>{label}</span>
              <span>{t("linkedMedia.readiness.verifyingBadge")}</span>
            </div>
          );
        })}
      </div>

      <div className="cw-linked-actions">
        <div>
          {error && (
            <button type="button" onClick={() => void runCheck()}>
              {t("linkedMedia.actions.recheck")}
            </button>
          )}
          {failedAssets.length > 0 && onRelinkFolder ? (
            <button
              type="button"
              disabled={checking}
              onClick={() =>
                void runCheck(() =>
                  onRelinkFolder(failedAssets.map((a) => a.assetId)),
                )
              }
            >
              {t("linkedMedia.actions.folderRelink")}
            </button>
          ) : null}
        </div>
        <div className="cw-linked-actions">
          <button type="button" onClick={handleCancel}>
            {t("common.cancel")}
          </button>
          {!error && !gate.hideSubmit ? (
            <button
              type="button"
              disabled={gate.disableSubmit}
              className="cw-domain-primary"
              onClick={onSubmit}
            >
              {submitLabel ?? t("linkedMedia.readiness.submit")}
            </button>
          ) : null}
        </div>
      </div>
    </LinkedModalDialog>
  );
}
