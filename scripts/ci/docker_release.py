import ast
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

IMAGE = "ghcr.io/thinkflowlab/opendirector"
REPO = "ThinkFlowLab/OpenDirector"
RUNNERS = {"linux/amd64": "ubuntu-latest", "linux/arm64": "ubuntu-24.04-arm"}
PLATFORMS = tuple(RUNNERS)
VERSION = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
INDEX_MEDIA_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
MANIFEST_MEDIA_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def git_file(revision, path):
    return subprocess.check_output(["git", "show", f"{revision}:{path}"]).decode("utf-8")


def run(*args, cwd=None):
    subprocess.run(args, check=True, cwd=cwd)


def sha256_digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def template(tag, source=None):
    if not VERSION.fullmatch(tag):
        raise ValueError("Expected an application release tag")
    content = Path("docker-compose.yml").read_bytes().decode("utf-8") if source is None else source
    if content.count(IMAGE + ":latest") != 1:
        raise ValueError("Unexpected Compose image")
    return content.replace(IMAGE + ":latest", IMAGE + ":" + tag)


def supported_platforms(revision):
    tree = ast.parse(git_file(revision, "scripts/ci/docker_release.py"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "RUNNERS" for t in node.targets):
            value = tuple(ast.literal_eval(node.value))
            if not value or any(p not in RUNNERS for p in value):
                raise ValueError("Unsupported Docker platform list")
            return value
    return ("linux/amd64",)


def inspect_raw(ref, *, anonymous=False):
    command = ["skopeo", "inspect", "--raw", *(["--no-creds"] if anonymous else []), "docker://" + ref]
    result = subprocess.run(command, capture_output=True)
    if result.returncode == 0:
        return result.stdout
    error = result.stderr.decode()
    if "manifest unknown" in error.lower() or "name unknown" in error.lower():
        return None
    raise RuntimeError(error)


def digest(ref, *, anonymous=False):
    raw = inspect_raw(ref, anonymous=anonymous)
    return sha256_digest(raw) if raw is not None else None


def manifest_platforms(ref, raw, *, anonymous=False):
    data = json.loads(raw)
    media_type = data.get("mediaType", "")
    if media_type in INDEX_MEDIA_TYPES or "manifests" in data:
        if media_type and media_type not in INDEX_MEDIA_TYPES:
            raise ValueError("Unsupported manifest index media type")
        entries = {}
        for item in data.get("manifests", []):
            annotations = item.get("annotations") or {}
            platform = item.get("platform") or {}
            os_name, arch = platform.get("os"), platform.get("architecture")
            if annotations.get("vnd.docker.reference.type") == "attestation-manifest" or (
                os_name == "unknown" and arch == "unknown"
            ):
                continue
            item_digest = item.get("digest") or ""
            key = f"{os_name}/{arch}"
            if not os_name or not arch or key in entries or not DIGEST_RE.fullmatch(item_digest):
                raise ValueError("Invalid manifest index entry")
            entries[key] = item_digest
        if not entries:
            raise ValueError("Empty manifest index")
        return entries
    if media_type and media_type not in MANIFEST_MEDIA_TYPES:
        raise ValueError("Unsupported image manifest media type")
    command = ["skopeo", "inspect", "--config", *(["--no-creds"] if anonymous else []), "docker://" + ref]
    config = json.loads(output(*command))
    os_name, arch = config.get("os"), config.get("architecture")
    if not os_name or not arch:
        raise ValueError("Missing platform in image config")
    return {f"{os_name}/{arch}": sha256_digest(raw)}


def newest_stable(tag, releases):
    versions = [r["tag_name"] for r in releases if not r["draft"] and not r["prerelease"]
                and VERSION.fullmatch(r["tag_name"])]
    return tag == max(versions, key=lambda t: tuple(map(int, t[1:].split("."))), default=None)


def read_release(tag):
    release = json.loads(output("gh", "api", f"repos/{REPO}/releases/tags/{tag}"))
    if release["draft"] or release["tag_name"] != tag:
        raise ValueError("Expected a published release")
    return {key: release[key] for key in ("id", "prerelease", "body")}


def recorded_digest(release):
    markers = re.findall(r"<!-- docker-digest: (.*?) -->", release["body"] or "")
    if len(markers) > 1:
        raise ValueError("Multiple Docker digests in release notes")
    return markers[0] if markers else None


def verify_release_template(tag, revision, directory):
    expected = template(tag, source=git_file(revision, "docker-compose.yml"))
    run("gh", "release", "download", tag, "-p", "docker-compose.yml", "-D", str(directory), "--clobber")
    if (directory / "docker-compose.yml").read_bytes().decode("utf-8") != expected:
        raise ValueError("Release template differs from the tagged source")


def record_digest(tag, initial, current, directory, platforms=PLATFORMS):
    latest = read_release(tag)
    if latest["id"] != initial["id"]:
        raise ValueError("Release replaced during publication")
    recorded = recorded_digest(latest)
    if recorded is not None:
        if recorded != current:
            raise ValueError("Published digest mismatch")
        return latest
    if recorded_digest(initial) is not None:
        raise ValueError("Docker digest removed during publication, review notes and retry")
    body = (latest["body"] or "") + (
        f"\n\n### Docker ({', '.join(platforms)})\n\n`{IMAGE}:{tag}` · `{current}`\n\n"
        "Download `docker-compose.yml` and run `docker compose up -d`.\n"
        f"<!-- docker-digest: {current} -->\n"
    )
    payload = directory / "notes.json"
    payload.write_text(json.dumps({"body": body}), encoding="utf-8")
    if read_release(tag) != latest:
        raise ValueError("Release changed before update, review notes and retry")
    run("gh", "api", "--silent", "--method", "PATCH", f"repos/{REPO}/releases/{latest['id']}",
        "--input", str(payload))
    saved = read_release(tag)
    if saved["id"] != initial["id"] or saved["body"] != body:
        raise ValueError("Release changed after update, review notes and retry")
    return saved


def resolve_tag_revision(tag):
    if not VERSION.fullmatch(tag):
        raise ValueError("Expected an application release tag")
    revision = output("git", "rev-parse", f"refs/tags/{tag}^{{commit}}")
    run("git", "merge-base", "--is-ancestor", revision, "HEAD")
    return revision


def prepare(tag, directory):
    orchestrator_sha = output("git", "rev-parse", "HEAD")
    revision = resolve_tag_revision(tag)
    release = read_release(tag)
    verify_release_template(tag, revision, directory)
    platforms = supported_platforms(revision)
    raw = inspect_raw(IMAGE + ":" + tag)
    before = sha256_digest(raw) if raw is not None else None
    recorded = recorded_digest(release)
    if recorded is not None and recorded != before:
        raise ValueError("Published digest mismatch")
    before_manifests = {}
    if before is not None:
        before_manifests = manifest_platforms(IMAGE + "@" + before, raw)
        if set(before_manifests) != set(platforms):
            raise ValueError("Published manifest platforms mismatch")
    return {
        "orchestrator_sha": orchestrator_sha,
        "revision": revision,
        "before": before or "",
        "release_id": str(release["id"]),
        "recorded": recorded or "",
        "matrix": {
            "include": [
                {
                    "platform": p,
                    "arch": p.split("/", 1)[1],
                    "runner": RUNNERS[p],
                    "existing_digest": before_manifests.get(p, ""),
                }
                for p in platforms
            ]
        },
    }


def _runtime_config(config):
    cfg = config or {}
    return {
        "User": cfg.get("User") or "",
        "WorkingDir": cfg.get("WorkingDir") or "",
        "Entrypoint": list(cfg.get("Entrypoint") or []),
        "Cmd": list(cfg.get("Cmd") or []),
        "Env": list(cfg.get("Env") or []),
        "ExposedPorts": sorted((cfg.get("ExposedPorts") or {}).keys()),
        "Volumes": sorted((cfg.get("Volumes") or {}).keys()),
        "StopSignal": cfg.get("StopSignal") or "",
        "StopTimeout": cfg.get("StopTimeout"),
        "Shell": list(cfg.get("Shell") or []),
        "OnBuild": list(cfg.get("OnBuild") or []),
        "ArgsEscaped": bool(cfg.get("ArgsEscaped")),
        "Healthcheck": cfg.get("Healthcheck"),
        "Labels": dict(cfg.get("Labels") or {}),
    }


def _check_image_metadata(os_name, arch, config, expected_platform, revision, expected_runtime_config=None):
    expected_os, expected_arch = expected_platform.split("/", 1)
    if (os_name, arch) != (expected_os, expected_arch):
        raise ValueError("Image platform mismatch")
    runtime = _runtime_config(config)
    labels = runtime["Labels"]
    if labels.get("org.opencontainers.image.revision") != revision:
        raise ValueError("Image revision mismatch")
    if labels.get("org.opencontainers.image.source") != "https://github.com/" + REPO:
        raise ValueError("Image source label mismatch")
    healthcheck = runtime["Healthcheck"]
    if not isinstance(healthcheck, dict) or not healthcheck.get("Test"):
        raise ValueError("Missing image healthcheck")
    if expected_runtime_config is not None and runtime != expected_runtime_config:
        raise ValueError("Image runtime config mismatch")
    return runtime


def build(tag, platform, revision, source_dir, out_dir, existing_digest=None):
    if not VERSION.fullmatch(tag):
        raise ValueError("Expected an application release tag")
    if platform not in RUNNERS:
        raise ValueError("Unsupported Docker platform")
    arch = platform.split("/", 1)[1]
    source_path, out_path = Path(source_dir), Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    local = f"opendirector:release-test-{arch}"
    if existing_digest:
        pinned = IMAGE + "@" + existing_digest
        run("docker", "pull", "--platform", platform, pinned)
        run("docker", "tag", pinned, local)
    else:
        run(
            "docker", "build", "--platform", platform,
            "--label", "org.opencontainers.image.revision=" + revision,
            "--label", "org.opencontainers.image.source=https://github.com/" + REPO,
            "-t", local, str(source_path),
        )
    info = json.loads(output("docker", "image", "inspect", local))[0]
    runtime_config = _check_image_metadata(info["Os"], info["Architecture"], info.get("Config"), platform, revision)
    layers = (info.get("RootFS") or {}).get("Layers") or []
    if not layers:
        raise ValueError("Missing image rootfs layers")
    smoke_script = str(Path("scripts/ci/docker_smoke.sh").resolve())
    run("env", "-u", "GH_TOKEN", "OPENDIRECTOR_IMAGE=" + local, "bash", smoke_script, cwd=source_path)
    receipt = {
        "platform": platform,
        "revision": revision,
        "rootfs_layers": layers,
        "runtime_config": runtime_config,
        "existing_digest": existing_digest or None,
    }
    (out_path / f"receipt-{arch}.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    if not existing_digest:
        run("docker", "save", "-o", str(out_path / f"image-{arch}.tar"), local)
    return receipt


def _load_receipts(artifacts_dir, platforms, revision, before):
    receipts = {}
    for platform in platforms:
        arch = platform.split("/", 1)[1]
        path = Path(artifacts_dir) / f"receipt-{arch}.json"
        if not path.is_file():
            raise ValueError(f"Missing verified receipt for {platform}")
        receipt = json.loads(path.read_text(encoding="utf-8"))
        runtime_config = receipt.get("runtime_config")
        healthcheck = runtime_config.get("Healthcheck") if isinstance(runtime_config, dict) else None
        if (
            receipt.get("platform") != platform
            or receipt.get("revision") != revision
            or not receipt.get("rootfs_layers")
            or not isinstance(runtime_config, dict)
            or set(runtime_config) != set(_runtime_config(None))
            or not isinstance(healthcheck, dict)
            or not healthcheck.get("Test")
            or bool(receipt.get("existing_digest")) != bool(before)
        ):
            raise ValueError(f"Invalid verified receipt for {platform}")
        receipts[platform] = receipt
    return receipts


def _assemble_and_push(ref, platforms, revision, artifacts_dir, receipts, directory):
    layout = directory / "oci-layout"
    blobs = layout / "blobs" / "sha256"
    descriptors = []
    expected_arch_digests = {}
    for platform in platforms:
        os_name, arch = platform.split("/", 1)
        tar_path = Path(artifacts_dir) / f"image-{arch}.tar"
        if not tar_path.is_file():
            raise ValueError(f"Missing tested image archive for {platform}")
        run("skopeo", "copy", "--format", "v2s2", f"docker-archive:{tar_path}", f"oci:{layout}:{arch}")
        index_data = json.loads((layout / "index.json").read_text(encoding="utf-8"))
        matches = [
            item for item in index_data.get("manifests", [])
            if (item.get("annotations") or {}).get("org.opencontainers.image.ref.name") == arch
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected one image manifest for {platform}")
        entry = matches[0]
        manifest_digest = entry["digest"]
        manifest_bytes = (blobs / manifest_digest.split(":", 1)[1]).read_bytes()
        if sha256_digest(manifest_bytes) != manifest_digest:
            raise ValueError(f"Corrupted manifest blob for {platform}")
        manifest = json.loads(manifest_bytes)
        config_digest = manifest["config"]["digest"]
        config_bytes = (blobs / config_digest.split(":", 1)[1]).read_bytes()
        if sha256_digest(config_bytes) != config_digest:
            raise ValueError(f"Corrupted config blob for {platform}")
        config = json.loads(config_bytes)
        _check_image_metadata(
            config.get("os"), config.get("architecture"), config.get("config"),
            platform, revision, expected_runtime_config=receipts[platform]["runtime_config"],
        )
        if (config.get("rootfs") or {}).get("diff_ids") != receipts[platform]["rootfs_layers"]:
            raise ValueError(f"Image layers differ from tested image for {platform}")
        expected_arch_digests[platform] = manifest_digest
        descriptors.append({
            "mediaType": manifest.get("mediaType") or entry["mediaType"],
            "digest": manifest_digest,
            "size": len(manifest_bytes),
            "platform": {"os": os_name, "architecture": arch},
        })
    index_bytes = json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": descriptors,
    }).encode("utf-8")
    expected_digest = sha256_digest(index_bytes)
    (blobs / expected_digest.split(":", 1)[1]).write_bytes(index_bytes)
    (layout / "index.json").write_text(json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [{
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "digest": expected_digest,
            "size": len(index_bytes),
            "annotations": {"org.opencontainers.image.ref.name": "release"},
        }],
    }), encoding="utf-8")
    run("skopeo", "copy", "--all", "--preserve-digests", f"oci:{layout}:release", "docker://" + ref)
    return expected_digest, expected_arch_digests


def publish(tag, revision, artifacts_dir, directory, before=None, release_id=None, initial_recorded=None):
    before = before or None
    initial_recorded = initial_recorded or None
    release = read_release(tag)
    if release_id is not None and release["id"] != int(release_id):
        raise ValueError("Release replaced during publication")
    verify_release_template(tag, revision, directory)
    platforms = supported_platforms(revision)
    ref = IMAGE + ":" + tag
    recorded = recorded_digest(release)
    if initial_recorded is not None:
        if recorded is None:
            raise ValueError("Docker digest removed during publication, review notes and retry")
        if recorded != initial_recorded:
            raise ValueError("Published digest mismatch")
    if recorded is not None and recorded != before:
        raise ValueError("Published digest mismatch")
    initial = release
    receipts = _load_receipts(artifacts_dir, platforms, revision, before)
    current_before_raw = inspect_raw(ref)
    if (sha256_digest(current_before_raw) if current_before_raw is not None else None) != before:
        raise ValueError("Tag changed during verification")
    if before is None:
        expected_digest, expected_arch_digests = _assemble_and_push(
            ref, platforms, revision, artifacts_dir, receipts, directory,
        )
    else:
        expected_arch_digests = {p: receipts[p]["existing_digest"] for p in platforms}
        if manifest_platforms(IMAGE + "@" + before, current_before_raw) != expected_arch_digests:
            raise ValueError("Published manifest platforms mismatch")
        expected_digest = before
    current = digest(ref)
    if not current or current != expected_digest:
        raise ValueError("Missing or changed image")
    pinned = IMAGE + "@" + current
    anon_raw = inspect_raw(ref, anonymous=True)
    if anon_raw is None or sha256_digest(anon_raw) != current:
        raise ValueError("Public image differs from tested image")
    anon_platforms = manifest_platforms(pinned, anon_raw, anonymous=True)
    if anon_platforms != expected_arch_digests:
        raise ValueError("Public image platforms differ from tested images")
    anon_config = directory / "anonymous"
    anon_config.mkdir(parents=True, exist_ok=True)
    for platform in platforms:
        pinned_arch = IMAGE + "@" + anon_platforms[platform]
        run("docker", "--config", str(anon_config), "pull", "--platform", platform, pinned_arch)
        pulled = json.loads(output("docker", "image", "inspect", pinned_arch))[0]
        _check_image_metadata(
            pulled["Os"], pulled["Architecture"], pulled.get("Config"),
            platform, revision, expected_runtime_config=receipts[platform]["runtime_config"],
        )
        if (pulled.get("RootFS") or {}).get("Layers") != receipts[platform]["rootfs_layers"]:
            raise ValueError(f"Public image differs from tested image for {platform}")
    if digest(ref, anonymous=True) != current:
        raise ValueError("Tag changed during verification")
    release = record_digest(tag, initial, current, directory, platforms=platforms)
    if release["prerelease"]:
        return
    pages = json.loads(output("gh", "api", "--paginate", "--slurp", f"repos/{REPO}/releases?per_page=100"))
    if newest_stable(tag, [r for page in pages for r in page]):
        run("skopeo", "copy", "--all", "--preserve-digests", "docker://" + pinned, "docker://" + IMAGE + ":latest")
        if digest(IMAGE + ":latest") != current:
            raise ValueError("Stable image digest mismatch")


def _write_github_outputs(path, values):
    with Path(path).open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            serialized = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
            handle.write(f"{key}={serialized}\n")


if __name__ == "__main__":
    command = sys.argv[1]
    if command == "template":
        sys.stdout.write(template(sys.argv[2]))
    elif command == "prepare":
        with tempfile.TemporaryDirectory() as tmp:
            result = prepare(sys.argv[2], Path(tmp))
        _write_github_outputs(sys.argv[3], result)
    elif command == "build":
        existing = sys.argv[7] if len(sys.argv) > 7 and sys.argv[7] else None
        build(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6], existing_digest=existing)
    elif command == "publish":
        before = sys.argv[5] if len(sys.argv) > 5 and sys.argv[5] else None
        release_id = int(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] else None
        initial_recorded = sys.argv[7] if len(sys.argv) > 7 and sys.argv[7] else None
        with tempfile.TemporaryDirectory() as tmp:
            publish(
                sys.argv[2], sys.argv[3], sys.argv[4], Path(tmp),
                before=before, release_id=release_id, initial_recorded=initial_recorded,
            )
    else:
        raise SystemExit(f"Unknown docker_release command: {command}")
