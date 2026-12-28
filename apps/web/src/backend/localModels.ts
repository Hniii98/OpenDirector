import { useCallback, useEffect, useRef, useState } from "react";
import { errorMessage, json, request } from "./api.ts";

export function localRecipePath(id: string) {
  return `/local-models/recipes/${encodeURIComponent(id)}`;
}

export type LocalAction = "deploy" | "start" | "stop" | "restart" | "remove";
export type DeploymentState =
  | "preparing"
  | "downloading"
  | "starting"
  | "running"
  | "ready"
  | "stopping"
  | "stopped"
  | "failed";
export interface LocalRecipe {
  id: string;
  name: string;
  modelId: string;
  kind: "image" | "audio" | "video";
  operation: "image" | "tts" | "asr" | "music" | "video";
  downloadBytes: number | null;
  experimental: boolean;
  referenceAudio: boolean;
}
export interface LibraryModel {
  modelId: string;
  name: string;
  kind: LocalRecipe["kind"];
  recipes: {
    id: string;
    acceleration?: "available" | "missing";
    adapterBytes?: number;
    memoryProfile?: "bf16" | "int8" | "int8-lowvram";
    capabilities: string[];
    actions: LocalAction[];
    engine: string;
    setup: string;
    requirement: string;
    dependencies: string[];
    backend: string;
    license: string | null;
    platformSupported: boolean;
    experimental: boolean;
    referenceAudio: boolean;
    downloadBytes: number | null;
  }[];
}
export interface LocalDeployment {
  accelerated?: boolean | null;
  id: string;
  recipeId: string;
  configId: string | null;
  state: DeploymentState;
  errorCode: string | null;
  installed: boolean;
  revision: string | null;
  totalBytes: number | null;
  progress: {
    step?: string;
    percent?: number;
    phase?: string;
    phaseStartedAt?: number;
    artifact?: string;
    sourceHost?: string;
    fileHost?: string;
    completedBytes?: number;
    totalBytes?: number;
    bytesPerSecond?: number | null;
    sampledAt?: number;
    completed?: number;
    total?: number;
    unit?: string;
  } | null;
}
export interface LocalFramework {
  id: string;
  engine: string;
  backend: string;
  name: string;
  version?: string | null;
  requirement: string;
  supported: boolean;
  installed: boolean;
  installing: boolean;
  state: string;
  progress?: LocalDeployment["progress"];
  error?: string | null;
  directory?: string | null;
}
interface DeviceMemory {
  gpuName: string | null;
  totalBytes: number;
  usedBytes: number | null;
}

export function useDeviceMemory(enabled: boolean) {
  const [memory, setMemory] = useState<DeviceMemory | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let timer: ReturnType<typeof setTimeout>;
    let pending: AbortController | undefined;
    async function sample() {
      const controller = new AbortController();
      pending = controller;
      const signal = controller.signal;
      const next = await request<DeviceMemory | null>("/local-models/memory", {
        signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
        cache: "no-store",
      }).catch(() => null);
      if (signal.aborted) return;
      setMemory(previous => next ?? (previous && { ...previous, usedBytes: null }));
      timer = setTimeout(sample, 3000);
    }
    function stop() {
      clearTimeout(timer);
      pending?.abort();
    }
    function sync() {
      stop();
      if (!document.hidden) void sample();
    }
    sync();
    document.addEventListener("visibilitychange", sync);
    return () => {
      stop();
      document.removeEventListener("visibilitychange", sync);
    };
  }, [enabled]);
  return memory;
}

export interface LocalModelsSnapshot {
  revision: number;
  catalogRevision: number;
  device: {
    supported: boolean;
    platform: string;
    arch: string;
    os?: string;
    memoryBytes: number | null;
    gpuName?: string;
    vramBytes?: number;
    runtimeFreeBytes: number;
    weightsFreeBytes: number;
  };
  directory: string;
  modelCacheDirectory: string;
  runtime: {
    id: string;
    state: string;
    shared: boolean;
    progress?: LocalDeployment["progress"];
    error?: string | null;
    directory?: string | null;
  };
  library?: LibraryModel[];
  directories?: Record<
    string,
    { weights: string; runtime: string; logs: string }
  >;
  recipes: LocalRecipe[];
  deployments: LocalDeployment[];
  frameworks?: LocalFramework[];
}
export function deploymentBusy(state: DeploymentState) {
  return ["preparing", "downloading", "starting", "stopping"].includes(state);
}

export function useLocalModels(onCatalogChanged: () => Promise<void>) {
  const [snapshot, setSnapshot] = useState<LocalModelsSnapshot | null>(null);
  const [error, setError] = useState("");
  const current = useRef<LocalModelsSnapshot | null>(null);
  const changed = useRef(onCatalogChanged);
  changed.current = onCatalogChanged;
  const alive = useRef(true);
  const requestId = useRef(0);
  const libraryOpen = useRef(false);
  const refresh = useCallback(async () => {
    const serial = ++requestId.current;
    try {
      const next = await request<LocalModelsSnapshot>(
        libraryOpen.current ? "/local-models?library=true" : "/local-models",
      );
      if (!alive.current || serial !== requestId.current) return;
      const previous = current.current;
      current.current = next;
      setSnapshot(next);
      setError("");
      if (previous && next.catalogRevision !== previous.catalogRevision)
        await changed.current();
    } catch (failure) {
      if (alive.current && serial === requestId.current)
        setError(errorMessage(failure));
    }
  }, []);
  useEffect(() => {
    alive.current = true;
    let timer: ReturnType<typeof setTimeout>;
    let disposed = false;
    const poll = async () => {
      await refresh();
      if (!disposed)
        timer = setTimeout(
          poll,
          current.current?.deployments.some((item) =>
            deploymentBusy(item.state),
          ) || current.current?.frameworks?.some((item) => item.installing)
            ? 1000
            : 5000,
        );
    };
    void poll();
    return () => {
      disposed = true;
      alive.current = false;
      requestId.current++;
      clearTimeout(timer);
    };
  }, [refresh]);
  const watchLibrary = useCallback(() => {
    libraryOpen.current = true;
    void refresh();
    return () => {
      libraryOpen.current = false;
    };
  }, [refresh]);
  const act = async (path: string, options: RequestInit) => {
    try {
      setError("");
      await request(path, options);
      await refresh();
      await changed.current();
    } catch (failure) {
      if (alive.current) setError(errorMessage(failure));
      throw failure;
    }
  };
  return {
    snapshot,
    watchLibrary,
    execute: (
      recipe: string,
      action: LocalAction,
      deploymentId?: string,
      accelerated?: boolean,
      acceptLicense?: boolean,
    ) =>
      act(
        `${localRecipePath(recipe)}/actions`,
        json("POST", { action, deploymentId, accelerated, acceptLicense }),
      ),
    error,
    refresh,
    start: (id: string) => act(`/local-models/${id}/start`, { method: "POST" }),
    installFramework: (id: string) =>
      act(`/local-models/frameworks/${encodeURIComponent(id)}/install`, {
        method: "POST",
      }),
    removeFramework: (id: string) =>
      act(`/local-models/frameworks/${encodeURIComponent(id)}/remove`, {
        method: "POST",
      }),
  };
}

export type LocalModelsClient = ReturnType<typeof useLocalModels>;

export interface CachedWeight {
  modelId: string;
  revision: string;
  bytes: number;
  complete: boolean;
  inUse: boolean;
  cleanupAvailable: boolean;
  recipeIds: string[];
  path: string;
}

export function cachedWeights() {
  return request<CachedWeight[]>("/local-models/weights");
}

export function deleteWeights({ modelId, revision }: CachedWeight) {
  return request<void>(
    "/local-models/weights/remove",
    json("POST", { modelId, revision, confirm: true }),
  );
}

export interface InstallationSpaceVolume {
  volume: string;
  freeBytes: number;
  newDownloadBytes: number;
  longTermBytes: number;
  installPeakBytes: number;
  cachedBytes: number;
  deficitBytes: number;
}

export interface InstallationSpaceRuntime {
  ready: boolean;
  state: "ready" | "partial" | "missing";
  cachedBytes: number;
  remainingDownloadBytes: number;
  reserveBytes: number;
  longTermBytes: number;
}

export interface InstallationSpace {
  capabilities: string[];
  installedCapabilities: string[];
  verifiedArtifacts: string[];
  runtime: InstallationSpaceRuntime;
  volumes: InstallationSpaceVolume[];
  totals: {
    newDownloadBytes: number;
    longTermBytes: number;
    installPeakBytes: number;
    cachedBytes: number;
    deficitBytes: number;
  };
  ok: boolean;
}

export function useInstallationSpace(id: string | undefined, accelerated: boolean) {
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<{ key: string; plan: InstallationSpace | null }>();
  const key = id ? [id, accelerated, revision].join(":") : "";
  useEffect(() => {
    if (!id) {
      setResult(undefined);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    void request<InstallationSpace>(`${localRecipePath(id)}/space?accelerated=${accelerated}`, {
      signal, cache: "no-store",
    }).catch(() => null).then(plan => {
      if (!signal.aborted) setResult({ key, plan });
    });
    return () => controller.abort();
  }, [key, id, accelerated]);
  const plan = result?.key === key ? result.plan : undefined;
  return {
    plan,
    blocked: Boolean(id && (!plan || !plan.ok)),
    recheck: () => setRevision(value => value + 1),
  };
}
