/** Local MiniMax H3 runtime (managed ComfyUI + ModelScope weights). */
import { json, request } from "./api.ts";
import { localRecipePath, type InstallationSpace, type LocalDeployment } from "./localModels.ts";

export interface LocalH3InstallProgress {
  step?: string;
  artifact?: string;
  downloaded?: number;
  total?: number;
  percent?: number;
}

export interface LocalH3Capability {
  id: "t2v" | "i2v" | "flf2v" | "r2v";
  bytes: number;
  totalBytes: number;
  artifacts: string[];
}

export interface LocalH3Model {
  id: string;
  tier: string;
  kind: string;
  version: string;
  license: string;
  capabilities: LocalH3Capability[];
  totalBytes: number;
  commonArtifacts: string[];
  commonBytes: number;
  artifactBytes: Record<string, number>;
}

export interface LocalH3Catalog {
  models: LocalH3Model[];
}

export interface LocalH3Check {
  id: string;
  ok: boolean;
  detected: string;
  required: string;
}

export interface LocalH3Hardware {
  gpuProbe: "available" | "unknown" | "empty";
  ok: boolean;
  detected: {
    gpu: string | null;
    vramMb: number | null;
    driver: string | null;
    ramBytes: number;
    diskFreeBytes: number;
  };
  required: {
    vramMb: number;
    recommendedVramMb: number;
    ramBytes: number;
    recommendedRamBytes: number;
    driverMajor: number;
    diskBytes: number;
  };
  checks: LocalH3Check[];
  space: InstallationSpace;
}

export interface LocalH3Artifact {
  path: string;
  bytes: number;
  installed: boolean;
}

export interface LocalH3Status {
  installed: boolean;
  root: string;
  platform_ok: boolean;
  source_version: string | null;
  env_ready: boolean;
  weights_ready: boolean;
  weights_bytes: number;
  missing: string[];
  capabilities: Record<string, boolean>;
  artifacts: LocalH3Artifact[];
  running: boolean;
  port: number | null;
  configuredPort: number;
  pid: number | null;
  tier: string;
  license: string;
  totalBytes: number;
  modelsBytes: number;
  install: {
    running: boolean;
    error: string | null;
    progress: LocalH3InstallProgress | null;
  };
}

export interface LocalH3Setup {
  catalog: LocalH3Catalog;
  status: LocalH3Status;
}

export function localH3Setup(recipeId: string) {
  return request<LocalH3Setup>(`${localRecipePath(recipeId)}/setup`, { cache: "no-store" });
}

export function localH3Hardware(recipeId: string, capabilities: string[]) {
  return request<LocalH3Hardware>(
    `${localRecipePath(recipeId)}/hardware?capabilities=${encodeURIComponent(capabilities.join(","))}`,
    { cache: "no-store" },
  );
}

export function installLocalH3(recipeId: string, acceptLicense: boolean, capabilities: string[]) {
  return request<{ deployment: LocalDeployment | null }>(
    `${localRecipePath(recipeId)}/actions`,
    json("POST", { action: "deploy", acceptLicense, capabilities }),
  );
}

export function uninstallLocalH3(recipeId: string, params: {
  capabilities?: string[];
  models?: boolean;
  framework?: boolean;
}) {
  return request<{ deployment: LocalDeployment | null }>(
    `${localRecipePath(recipeId)}/actions`,
    json("POST", { action: "remove", deploymentId: recipeId, ...params }),
  );
}

export function setLocalH3Root(recipeId: string, path: string, move = true) {
  return request<LocalH3Status>(`${localRecipePath(recipeId)}/root`, json("PUT", { path, move }));
}

export function pickLocalH3Folder(recipeId: string) {
  return request<{ path: string | null }>(`${localRecipePath(recipeId)}/pick-folder`, json("POST", {}));
}
