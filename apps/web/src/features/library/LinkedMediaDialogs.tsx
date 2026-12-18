import { useEffect, useRef, useState, type ReactNode } from "react";
import { errorMessage } from "../../backend/api.ts";
import type {
  LinkedAssetAvailability,
  LinkedArchivePreflightReport,
  LinkedReplaceAdoptScope,
  LinkedReplacePreview,
  LinkedImportRecord,
} from "../../backend/creationClient.ts";
import { useT } from "../../i18n/I18nProvider.tsx";
import { linkedStatusKey } from "./linkedMediaState.ts";

export interface LinkedModalDialogProps {
  open: boolean;
  label: string;
  busy?: boolean;
  onClose: () => void;
  children: ReactNode;
}

/** Native top-layer modal dialog shared by linked-media prompts. */
export function LinkedModalDialog({
  open,
  label,
  busy = false,
  onClose,
  children,
}: LinkedModalDialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
    return () => {
      if (dialog.open) dialog.close();
    };
  }, [open]);
  if (!open) return null;
  return (
    <dialog
      ref={ref}
      className="cw-project-dialog cw-linked-dialog"
      aria-label={label}
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onClose();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget && !busy) onClose();
      }}
    >
      <div className="cw-linked-dialog-body">{children}</div>
    </dialog>
  );
}

export interface DesktopImportChoiceDialogProps {
  open: boolean;
  onClose: () => void;
  onChooseCopy: () => void;
  onChooseLink: () => void;
}

export function DesktopImportChoiceDialog({
  open,
  onClose,
  onChooseCopy,
  onChooseLink,
}: DesktopImportChoiceDialogProps) {
  const t = useT();
  return (
    <LinkedModalDialog
      open={open}
      label={t("linkedMedia.importChoice.title")}
      onClose={onClose}
    >
      <h2>{t("linkedMedia.importChoice.title")}</h2>
      <p>{t("linkedMedia.importChoice.description")}</p>
      <div className="cw-linked-choices">
        <button
          type="button"
          className="cw-linked-choice"
          onClick={() => {
            onClose();
            onChooseCopy();
          }}
        >
          <div>{t("linkedMedia.importChoice.copyTitle")}</div>
          <div>{t("linkedMedia.importChoice.copyHint")}</div>
        </button>
        <button
          type="button"
          className="cw-linked-choice"
          onClick={() => {
            onClose();
            onChooseLink();
          }}
        >
          <div>{t("linkedMedia.importChoice.linkTitle")}</div>
          <div>{t("linkedMedia.importChoice.linkHint")}</div>
        </button>
      </div>
      <div className="cw-linked-actions">
        <button type="button" onClick={onClose}>
          {t("common.cancel")}
        </button>
      </div>
    </LinkedModalDialog>
  );
}

export interface LinkedArchivePreflightDialogProps {
  open: boolean;
  linkedAssets: LinkedArchivePreflightReport["linkedAssets"];
  unavailableAssets?: LinkedAssetAvailability[];
  activeImports?: LinkedImportRecord[];
  totalBytes: number;
  busy?: boolean;
  error?: string | null;
  onCancel: () => void;
  onRecheck?: () => void;
  onRelinkAsset?: (assetId: string, bindingVersion?: number | null) => Promise<boolean>;
  onRelinkFolder?: (assetIds: string[]) => Promise<unknown>;
  onReplaceAsset?: (assetId: string, availability?: string) => void;
  onConsolidateAndExport: () => void;
}

export function LinkedArchivePreflightDialog({
  open,
  linkedAssets,
  unavailableAssets = [],
  activeImports = [],
  totalBytes,
  busy = false,
  error = null,
  onCancel,
  onRecheck,
  onRelinkAsset,
  onRelinkFolder,
  onReplaceAsset,
  onConsolidateAndExport,
}: LinkedArchivePreflightDialogProps) {
  const t = useT();
  const [confirmed, setConfirmed] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  useEffect(() => {
    if (!open) {
      setConfirmed(false);
      setActionError(null);
    }
  }, [open]);
  const mb = (totalBytes / (1024 * 1024)).toFixed(1);
  const blocked = unavailableAssets.length > 0 || activeImports.length > 0;
  const relinkableIds = unavailableAssets
    .filter((a) => a.availability !== "verifying")
    .map((a) => a.assetId);
  return (
    <LinkedModalDialog
      open={open}
      label={t("linkedMedia.archivePreflight.title")}
      busy={busy}
      onClose={onCancel}
    >
      <h2>{t("linkedMedia.archivePreflight.title")}</h2>
      {blocked ? (
        <p role="alert">{t("linkedMedia.archivePreflight.blockedHint")}</p>
      ) : (
        <p>
          {t("linkedMedia.archivePreflight.description", {
            count: linkedAssets.length,
            sizeMb: mb,
          })}
        </p>
      )}
      {unavailableAssets.length > 0 ? (
        <ul className="cw-linked-list">
          {unavailableAssets.map((item) => (
            <li key={item.assetId}>
              <span>
                {item.name} — {t(linkedStatusKey(item.availability))}
              </span>
              <span className="cw-linked-actions">
                {item.availability === "changed" && onReplaceAsset ? (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => onReplaceAsset(item.assetId, item.availability)}
                  >
                    {t("linkedMedia.actions.replace")}
                  </button>
                ) : null}
                {item.availability !== "verifying" && onRelinkAsset ? (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => {
                      setActionError(null);
                      void onRelinkAsset(item.assetId, item.bindingVersion)
                        .then((ok) => {
                          if (ok) onRecheck?.();
                        })
                        .catch((err) => setActionError(errorMessage(err)));
                    }}
                  >
                    {t("linkedMedia.actions.relink")}
                  </button>
                ) : null}
              </span>
            </li>
          ))}
        </ul>
      ) : null}
      {activeImports.length > 0 ? (
        <>
          <p>{t("linkedMedia.archivePreflight.activeImportsHint")}</p>
          <ul className="cw-linked-list">
            {activeImports.map((imp) => (
              <li key={imp.importId}>
                <span>{imp.relativePath}</span>
                <span>{t("linkedMedia.readiness.verifyingBadge")}</span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {!blocked && linkedAssets.length > 0 ? (
        <>
          <ul className="cw-linked-list">
            {linkedAssets.map((item) => (
              <li key={item.assetId}>
                <span>{item.name}</span>
                <span>{(item.size / (1024 * 1024)).toFixed(1)} MB</span>
              </li>
            ))}
          </ul>
          <label className="cw-linked-confirm">
            <input
              type="checkbox"
              checked={confirmed}
              disabled={busy}
              onChange={(e) => setConfirmed(e.target.checked)}
            />
            <span>{t("linkedMedia.archivePreflight.confirmCheckbox")}</span>
          </label>
        </>
      ) : null}
      {actionError || error ? <p role="alert">{actionError || error}</p> : null}
      <div className="cw-linked-actions">
        {relinkableIds.length > 0 && onRelinkFolder ? (
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setActionError(null);
              void onRelinkFolder(relinkableIds)
                .then((res) => {
                  if (res) onRecheck?.();
                })
                .catch((err) => setActionError(errorMessage(err)));
            }}
          >
            {t("linkedMedia.actions.folderRelink")}
          </button>
        ) : null}
        {blocked && onRecheck ? (
          <button type="button" disabled={busy} onClick={onRecheck}>
            {t("linkedMedia.actions.recheck")}
          </button>
        ) : null}
        <button type="button" disabled={busy} onClick={onCancel}>
          {t("common.cancel")}
        </button>
        <button
          type="button"
          disabled={blocked || !confirmed || busy}
          className="cw-domain-primary"
          onClick={onConsolidateAndExport}
        >
          {busy
            ? t("linkedMedia.archivePreflight.consolidating")
            : t("linkedMedia.archivePreflight.consolidateAndExport")}
        </button>
      </div>
    </LinkedModalDialog>
  );
}

export interface LinkedReplaceDialogProps {
  open: boolean;
  assetId: string;
  assetName?: string;
  allowCurrentSource?: boolean;
  loadPreview: (assetId: string) => Promise<LinkedReplacePreview | null>;
  onExecuteReplace: (
    assetId: string,
    options: {
      useCurrentBinding?: boolean;
      expectedPreviewDigest: string;
      adoptScope: LinkedReplaceAdoptScope;
    },
  ) => Promise<Record<string, unknown> | null>;
  onClose: () => void;
  onReplaced?: () => void;
}

export function LinkedReplaceDialog({
  open,
  assetId,
  assetName,
  allowCurrentSource = false,
  loadPreview,
  onExecuteReplace,
  onClose,
  onReplaced,
}: LinkedReplaceDialogProps) {
  const t = useT();
  const [preview, setPreview] = useState<LinkedReplacePreview | null>(null);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [canvasIds, setCanvasIds] = useState<Set<string>>(new Set());
  const [refIds, setRefIds] = useState<Set<string>>(new Set());
  const [timelineIds, setTimelineIds] = useState<Set<string>>(new Set());

  useEffect(() => {
    if (!open) {
      setPreview(null);
      setError(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    void loadPreview(assetId)
      .then((res) => {
        if (cancelled || !res) return;
        setPreview(res);
        setCanvasIds(
          new Set(res.canvasItems.filter((i) => !i.locked).map((i) => i.itemId)),
        );
        setRefIds(new Set(res.pinnedReferences.map((r) => r.referenceId)));
        setTimelineIds(new Set(res.timelines.map((tl) => tl.documentId)));
      })
      .catch((err) => {
        if (!cancelled) setError(errorMessage(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [assetId, loadPreview, open]);

  const toggle = (
    setter: React.Dispatch<React.SetStateAction<Set<string>>>,
    id: string,
  ) => {
    setter((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const runReplace = async (useCurrentBinding: boolean) => {
    if (!preview || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const result = await onExecuteReplace(assetId, {
        useCurrentBinding,
        expectedPreviewDigest: preview.previewDigest,
        adoptScope: {
          canvasItemIds: [...canvasIds],
          referenceIds: [...refIds],
          timelineDocumentIds: [...timelineIds],
        },
      });
      if (!result) return;
      if (result.status === "registered_unadopted" && typeof result.message === "string") {
        setError(result.message);
        onReplaced?.();
        return;
      }
      onReplaced?.();
      onClose();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  const hasImpact = Boolean(
    preview &&
      (preview.canvasItems.length > 0 ||
        preview.pinnedReferences.length > 0 ||
        preview.timelines.length > 0),
  );
  const preservedJobs = preview?.preservedJobs?.length ?? 0;
  const preservedResults = preview?.preservedResults?.length ?? 0;

  return (
    <LinkedModalDialog
      open={open}
      label={t("linkedMedia.replace.title")}
      busy={submitting}
      onClose={onClose}
    >
      <h2>
        {t("linkedMedia.replace.title")}
        {assetName ? ` — ${assetName}` : ""}
      </h2>
      <p>{t("linkedMedia.replace.description")}</p>
      {loading ? <p>{t("linkedMedia.replace.loading")}</p> : null}
      {preview && !loading ? (
        <>
          {!hasImpact ? <p>{t("linkedMedia.replace.noImpact")}</p> : null}
          {preview.canvasItems.length > 0 ? (
            <div>
              <strong>{t("linkedMedia.replace.canvasItems")}</strong>
              <ul className="cw-linked-list">
                {preview.canvasItems.map((item) => (
                  <li key={item.itemId}>
                    <label className="cw-linked-confirm">
                      <input
                        type="checkbox"
                        disabled={item.locked || submitting}
                        checked={canvasIds.has(item.itemId)}
                        onChange={() => toggle(setCanvasIds, item.itemId)}
                      />
                      <span>{item.title}</span>
                    </label>
                    {item.locked ? (
                      <span>{t("linkedMedia.replace.lockedSkipped")}</span>
                    ) : null}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {preview.pinnedReferences.length > 0 ? (
            <div>
              <strong>{t("linkedMedia.replace.pinnedReferences")}</strong>
              <ul className="cw-linked-list">
                {preview.pinnedReferences.map((ref) => (
                  <li key={ref.referenceId}>
                    <label className="cw-linked-confirm">
                      <input
                        type="checkbox"
                        disabled={submitting}
                        checked={refIds.has(ref.referenceId)}
                        onChange={() => toggle(setRefIds, ref.referenceId)}
                      />
                      <span>{ref.role}</span>
                    </label>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {preview.timelines.length > 0 ? (
            <div>
              <strong>{t("linkedMedia.replace.timelines")}</strong>
              <ul className="cw-linked-list">
                {preview.timelines.map((tl) => (
                  <li key={tl.documentId}>
                    <label className="cw-linked-confirm">
                      <input
                        type="checkbox"
                        disabled={submitting}
                        checked={timelineIds.has(tl.documentId)}
                        onChange={() => toggle(setTimelineIds, tl.documentId)}
                      />
                      <span>{tl.title}</span>
                    </label>
                    <span>
                      {t("linkedMedia.replace.timelineClips", {
                        count: tl.clipCount,
                      })}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {preservedJobs > 0 || preservedResults > 0 ? (
            <p>
              {t("linkedMedia.replace.preservedNotice", {
                jobs: preservedJobs,
                results: preservedResults,
              })}
            </p>
          ) : null}
        </>
      ) : null}
      {error ? <p role="alert">{error}</p> : null}
      <div className="cw-linked-actions">
        <button type="button" disabled={submitting} onClick={onClose}>
          {t("common.cancel")}
        </button>
        {allowCurrentSource ? (
          <button
            type="button"
            disabled={!preview || loading || submitting}
            className="cw-domain-primary"
            onClick={() => void runReplace(true)}
          >
            {submitting
              ? t("linkedMedia.replace.replacing")
              : t("linkedMedia.replace.useCurrentFile")}
          </button>
        ) : null}
        <button
          type="button"
          disabled={!preview || loading || submitting}
          className={allowCurrentSource ? undefined : "cw-domain-primary"}
          onClick={() => void runReplace(false)}
        >
          {submitting
            ? t("linkedMedia.replace.replacing")
            : t("linkedMedia.replace.chooseNewFile")}
        </button>
      </div>
    </LinkedModalDialog>
  );
}
