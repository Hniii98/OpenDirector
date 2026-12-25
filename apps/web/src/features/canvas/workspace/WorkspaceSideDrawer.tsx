import { lazy, Suspense } from "react";

import { request as apiRequest, errorMessage } from "../../../backend/api.ts";
import { creationClient, objectVersion } from "../../../backend/creationClient.ts";
import { acknowledgeToolPlacement, cancelToolTask } from "../../../backend/tools.ts";
import { workspaceProjection } from "../../../backend/workspace";
import { studyImage } from "../../library/assets";
import { CreationAssetList } from "../../library/CreationAssetList.tsx";
import { AssetMedia } from "../../library/useAssetMedia.tsx";
import { CanvasIcon } from "../CanvasIcon";
import { LinkedMediaPanel } from "./LinkedMedia.tsx";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";
import { IconButton } from "./workspaceChrome.tsx";

const GenerationHistoryPanel = lazy(() =>
  import("../GenerationHistoryPanel").then((m) => ({
    default: m.GenerationHistoryPanel,
  })),
);

export interface WorkspaceSideDrawerProps {
  rt: WorkspaceRuntime;
  readOnly: boolean;
  onFinalizeDraft: (id: string, confirmed?: string) => Promise<void>;
  onRevealCanvasItem: (id: string) => void;
  onOpenVideoLimitSettings: () => void;
}

export function WorkspaceSideDrawer({
  rt,
  readOnly,
  onFinalizeDraft,
  onRevealCanvasItem,
  onOpenVideoLimitSettings,
}: WorkspaceSideDrawerProps) {
  const {
    addNode,
    assetListAnchor,
    backendCatalog,
    center,
    command,
    doc,
    flow,
    historyRef,
    jobs,
    notify,
    openFilePicker,
    panel,
    persist,
    readJobs,
    recoverServiceTask,
    referenceEdges,
    referenceTarget,
    revealResults,
    selectAndFocus,
    setHistory,
    setJobs,
    setLibraryOpen,
    setPanel,
    setSelected,
    syncServiceResults,
    t,
  } = rt;

  if (!panel) return null;

  if (panel === "search") {
    return (
      <CreationAssetList
        key={`assets:${doc.id}`}
        projectId={doc.id}
        anchor={assetListAnchor.current}
        onClose={() => setPanel(null)}
        actions={{
          kind: "canvas",
          position: center(),
          onLocate: (id) => {
            void workspaceProjection(doc.id)
              .read()
              .then((next) => {
                if (historyRef.current.present.id !== next.id) return;
                const projection = workspaceProjection(next.id);
                projection.baseline = next;
                projection.basis = creationClient(next.id).snapshot;
                setHistory((history) => ({ ...history, present: next }));
                setSelected([id]);
                requestAnimationFrame(
                  () =>
                    void flow.fitView({
                      nodes: [{ id }],
                      padding: 0.7,
                      maxZoom: 1,
                      duration: 200,
                    }),
                );
              })
              .catch((error) => notify(errorMessage(error)));
          },
        }}
      />
    );
  }

  const panelTitle = {
    assets: t(rt.linkedMedia.enabled ? "canvas.linked.linked" : "canvas.workspace.panel.assets"),
    search: t("canvas.workspace.panel.search"),
    history: t("canvas.workspace.toolbar.history"),
  }[panel];

  return (
    <aside
      className={`cw-side-panel ${panel === "assets" ? "from-left" : ""}`}
      aria-label={panelTitle}
    >
      <div className="cw-panel-heading">
        <h2>{panelTitle}</h2>
        <IconButton
          name="close"
          label={t("canvas.workspace.panel.close")}
          onClick={() => {
            setPanel(null);
            referenceTarget.current = null;
          }}
        />
      </div>
      {panel === "assets" && (
        <>
          <p className="cw-panel-note">
            {referenceTarget.current
              ? t("canvas.workspace.panel.referenceHint")
              : t("canvas.workspace.panel.assetsHint")}
          </p>
          <button
            className="cw-wide-button"
            disabled={readOnly}
            onClick={() => openFilePicker()}
          >
            <CanvasIcon name="upload" />
            {rt.linkedMedia.enabled
              ? t(rt.linkedMedia.copy ? "canvas.linked.copy" : "canvas.linked.link")
              : t("canvas.rail.uploadLocal")}
          </button>
          {rt.linkedMedia.enabled && <LinkedMediaPanel key={doc.id} rt={rt} readOnly={readOnly} />}
          <h3>{t("canvas.workspace.panel.canvasAssets")}</h3>
          <div className="cw-asset-grid">
            {[...doc.nodes, ...(doc.hiddenNodes ?? [])]
              .filter((n) => n.data.src)
              .map((n) => (
                <button
                  key={n.id}
                  onClick={() => {
                    if (
                      referenceTarget.current &&
                      referenceTarget.current !== n.id &&
                      doc.nodes.some(
                        (item) => item.id === referenceTarget.current,
                      )
                    ) {
                      const linked = referenceEdges(
                        [n.id],
                        referenceTarget.current,
                      );
                      if (linked.issue) {
                        notify(linked.issue);
                        return;
                      }
                      command({ type: "batch", commands: linked.commands });
                      referenceTarget.current = null;
                      setPanel(null);
                    } else selectAndFocus(n);
                  }}
                >
                  {n.type === "image" ? (
                    <AssetMedia
                      as="img"
                      src={n.data.src}
                      alt={n.data.title}
                    />
                  ) : (
                    <CanvasIcon name={n.type} size={34} />
                  )}
                  <span>{n.data.title}</span>
                </button>
              ))}
          </div>
          <button
            className="cw-wide-button"
            onClick={() => setLibraryOpen(true)}
          >
            <CanvasIcon name="folder" />
            {t("canvas.workspace.panel.openLibrary")}
          </button>
          <h3>{t("canvas.workspace.panel.samples")}</h3>
          <div className="cw-asset-grid">
            {[
              t("canvas.workspace.sample.mountain"),
              t("canvas.workspace.sample.dusk"),
              t("canvas.workspace.sample.lake"),
            ].map((title, i) => (
              <button
                key={title}
                onClick={() => {
                  const target = referenceTarget.current;
                  const n = addNode("image", undefined, {
                    title,
                    mediaRole: "asset",
                    src: studyImage(i, title),
                    assetState: "ready",
                    mimeType: "image/svg+xml",
                  });
                  if (
                    n &&
                    target &&
                    doc.nodes.some((item) => item.id === target)
                  ) {
                    const linked = referenceEdges([n.id], target, [n]);
                    if (linked.issue) notify(linked.issue);
                    else
                      command({
                        type: "batch",
                        commands: linked.commands,
                      });
                    setSelected([target]);
                    referenceTarget.current = null;
                  }
                }}
              >
                <img src={studyImage(i, title)} alt={title} />
                <span>{title}</span>
              </button>
            ))}
          </div>
          <small className="cw-panel-note">
            {t("canvas.workspace.panel.samplesNote")}
          </small>
        </>
      )}
      {panel === "history" && (
        <Suspense fallback={null}>
          <GenerationHistoryPanel
            key={doc.id}
            jobs={jobs}
            authoritative={true}
            readOnly={readOnly}
            onRestoreConfiguration={
              readOnly
                ? undefined
                : async (entry, referencePolicy) => {
                    try {
                      if (!(await persist(historyRef.current.present))) return;
                      const client = creationClient(doc.id);
                      const job = client.snapshot.jobs.find(
                        (job) => job.id === entry.taskId,
                      );
                      if (!job)
                        throw new Error(
                          t("canvas.workspace.error.originalTaskMissing"),
                        );
                      const spec = client.snapshot.generationSpecs.find(
                        (spec) => spec.id === job.inputSnapshot.spec.id,
                      )!;
                      const history = await apiRequest<{
                        jobs: {
                          job: { id: string };
                          configurationCommandId: string | null;
                        }[];
                      }>(
                        `/creation/projects/${doc.id}/specs/${spec.id}/versions`,
                      );
                      const commandId = history.jobs.find(
                        (item) => item.job.id === job.id,
                      )?.configurationCommandId;
                      if (!commandId)
                        throw new Error(
                          t("canvas.workspace.error.configHistoryMissing"),
                        );
                      await client.command(
                        "generationSpec.restore",
                        { specId: spec.id, commandId, referencePolicy },
                        [
                          {
                            objectType: "generation_spec",
                            id: spec.id,
                            revision: spec.revision,
                          },
                          ...client.snapshot.references
                            .filter((ref) => ref.targetSpecId === spec.id)
                            .map((ref) => ({
                              objectType: "reference" as const,
                              id: ref.id,
                              revision: ref.revision,
                            })),
                        ],
                      );
                      notify(t("canvas.workspace.toast.configRestored"));
                    } catch (error) {
                      notify(errorMessage(error));
                    }
                  }
            }
            onSync={
              backendCatalog.connected
                ? () => void syncServiceResults()
                : undefined
            }
            onVideoLimitSettings={
              backendCatalog.connected ? onOpenVideoLimitSettings : undefined
            }
            onTaskAction={
              backendCatalog.connected
                ? async (job, action) => {
                    if (!job.taskId) return;
                    try {
                      if (action === "finalize") {
                        return onFinalizeDraft(job.taskId);
                      }
                      if (job.tool) {
                        if (action === "cancel")
                          await cancelToolTask(doc.id, job.taskId);
                        setJobs(await readJobs());
                        return;
                      }
                      if (action === "recover") await recoverServiceTask(job);
                      else
                        await creationClient(doc.id).control(
                          job.taskId,
                          action,
                        );
                    } catch (error) {
                      notify(errorMessage(error));
                    }
                  }
                : undefined
            }
            onLocate={(id) => onRevealCanvasItem(id)}
            onRestore={(entries, requests = false) => {
              if (readOnly) return;
              void (async () => {
                const toolEntries = entries.filter((entry) => entry.tool);
                if (toolEntries.length && !requests) {
                  if (!(await persist(historyRef.current.present))) return;
                  const adoptedIds: string[] = [];
                  for (const entry of toolEntries)
                    if (entry.taskId) {
                      const placed = await acknowledgeToolPlacement(
                        doc.id,
                        entry.taskId,
                        "placed",
                        "explicit",
                      );
                      adoptedIds.push(
                        ...placed.outputs.flatMap(
                          (output) => output.canvasItemId ?? [],
                        ),
                      );
                    }
                  await creationClient(doc.id).refresh();
                  setSelected(adoptedIds);
                  revealResults(adoptedIds);
                  setJobs(await readJobs());
                  entries = entries.filter((entry) => !entry.tool);
                  if (!entries.length) return;
                }
                void (async () => {
                  if (requests) {
                    notify(t("canvas.workspace.toast.useRestoreConfig"));
                    return;
                  }
                  if (!(await persist(historyRef.current.present))) return;
                  const client = creationClient(doc.id);
                  await client.refresh();
                  const results = client.snapshot.results.filter((result) =>
                    entries.some((entry) => entry.taskId === result.jobId),
                  );
                  if (
                    new Set(results.map((result) => result.specId)).size !==
                    results.length
                  ) {
                    notify(t("canvas.workspace.toast.oneResultPerSpec"));
                    return;
                  }
                  const specs = client.snapshot.generationSpecs.filter((spec) =>
                    results.some((result) => result.specId === spec.id),
                  );
                  const items = client.snapshot.canvasItems.filter(
                    (item) =>
                      item.binding.role === "generation" &&
                      specs.some(
                        (spec) =>
                          item.binding.role === "generation" &&
                          item.binding.objectRef.id === spec.id,
                      ),
                  );
                  await client.batch(
                    results.map((result) => ({
                      type: "result.select",
                      payload: {
                        specId: result.specId,
                        resultId: result.id,
                      },
                    })),
                    [
                      ...specs.map((spec) =>
                        objectVersion("generation_spec", spec),
                      ),
                      ...items.map((item) =>
                        objectVersion("canvas_item", item),
                      ),
                    ],
                  );
                })().catch((error) => notify(errorMessage(error)));
              })().catch((error) => notify(errorMessage(error)));
            }}
          />
        </Suspense>
      )}
    </aside>
  );
}
