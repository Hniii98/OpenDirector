import { execFile } from 'node:child_process'
import { readdirSync } from 'node:fs'
import { selectSource, failedSource } from './sources.js'
import { homedir } from 'node:os'
import { layout } from './local-runtime.js'

const stable = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/

function newer(current, candidate) {
  if (![current, candidate].every((v) => typeof v === 'string' && v.length <= 64 && stable.test(v)))
    return false
  const installed = current.split('.')
  for (const [i, part] of candidate.split('.').entries()) {
    if (part !== installed[i]) return BigInt(part) > BigInt(installed[i])
  }
  return false
}

export function desktopOffer(snapshot) {
  if (
    snapshot.installation === 'desktop' &&
    snapshot.status === 'available' &&
    snapshot.badge === true &&
    snapshot.skipped !== snapshot.compatible &&
    newer(snapshot.current, snapshot.compatible)
  )
    return snapshot.compatible
}

export function installedVersion(root) {
  try {
    const entries = readdirSync(layout(root).site).filter((name) =>
      /^opendirector-[^-]+\.dist-info$/.test(name),
    )
    if (entries.length === 1) return entries[0].slice('opendirector-'.length, -'.dist-info'.length)
  } catch {}
}

export function uvEnvironment(path, home, source = process.env) {
  const env = { PATH: path, HOME: home }
  for (const [key, value] of Object.entries(source)) {
    if (
      (process.platform === 'win32' &&
        /^(SystemRoot|WINDIR|USERPROFILE|LOCALAPPDATA|APPDATA|TEMP|TMP|PATHEXT|COMSPEC|ProgramFiles|ProgramData)$/i.test(
          key,
        )) ||
      /^(https?_proxy|all_proxy|no_proxy|ssl_cert_file|ssl_cert_dir|requests_ca_bundle|curl_ca_bundle|uv_native_tls|uv_system_certs)$/i.test(
        key,
      )
    )
      env[key] = value
  }
  return env
}

export async function resolveWheel(root, path, uv, policy, timeout = 15000) {
  const index = await selectSource(policy, 'pip', '/opendirector/')
  try {
    return await queryIndex(root, path, uv, index, timeout)
  } catch {
    failedSource(policy, 'pip', index)
    throw Error('unavailable')
  }
}

function queryIndex(root, path, uv, index, timeout) {
  return new Promise((resolve, reject) => {
    const child = execFile(
      uv,
      [
        'pip',
        'compile',
        '-',
        '--no-header',
        '--no-annotate',
        '--no-deps',
        '--no-config',
        '--no-python-downloads',
        '--refresh-package',
        'opendirector',
        '--only-binary',
        ':all:',
        '--prerelease',
        'disallow',
        '--index-url',
        index,
        ...(root ? ['--python', layout(root).python] : ['--python-version', '3.12']),
      ],
      { cwd: root || homedir(), env: uvEnvironment(path, homedir()), timeout, maxBuffer: 65536 },
      (error, stdout) => {
        const version = /^opendirector==([^\s]+)$/.exec(stdout.trim())?.[1]
        if (error || !version || !stable.test(version)) reject(Error('unavailable'))
        else resolve(version)
      },
    )
    child.stdin.on('error', reject)
    child.stdin.end('opendirector\n')
  })
}

export function localChecker(resolve, now = Date.now) {
  let next = 0
  let pending = false
  let latest
  return (current, refresh = false) => {
    const preview = current === null
    if (!preview && (!current || !stable.test(current))) return {}
    if (refresh) next = 0
    if (!pending && now() >= next) {
      pending = true
      void resolve()
        .then(
          (version) => {
            latest = version
            next = now() + (preview ? 300000 : 24 * 3600000)
          },
          () => {
            if (preview) latest = undefined
            next = now() + (preview ? 60000 : 1800000)
          },
        )
        .finally(() => {
          pending = false
        })
    }
    if (preview) return { latest, checking: pending }
    return { version: current, checking: pending, update: newer(current, latest) ? latest : undefined }
  }
}

const github = 'https://github.com/ThinkFlowLab/OpenDirector/releases/download/'
const atomgit = 'https://atomgit.com/Allen23333/OpenDirector/releases/download/'

export function hostPlatform(os = process.platform, arch = process.arch) {
  if (os === 'darwin' && arch === 'arm64') return 'macOS arm64'
  if (os === 'win32' && arch === 'x64') return 'Windows x64'
  if (os === 'win32' && arch === 'arm64') return 'Windows arm64'
}

export function installerSources(version, platform, policy) {
  if (typeof version !== 'string' || version.length > 64 || !stable.test(version)) return []
  const suffix =
    platform === 'macOS arm64'
      ? 'mac-arm64-adhoc.dmg'
      : platform === 'Windows x64'
        ? 'win-x64-unsigned.exe'
        : platform === 'Windows arm64'
          ? 'win-arm64-unsigned.exe'
          : null
  if (!suffix) return []
  const asset = 'v' + version + '/OpenDirector-v' + version + '-' + suffix
  return (policy?.atomgit ? [atomgit, github] : [github]).map((base) => base + asset)
}

export function desktopInstaller(snapshot) {
  const url = installerSources(desktopOffer(snapshot), snapshot.platform)[0]
  if (url && url === snapshot.downloadUrl) return url
}

export function verifyUpgrade(input, offer, running) {
  if (
    !offer.update ||
    input?.version !== offer.version ||
    input?.update !== offer.update ||
    !newer(offer.version, offer.update) ||
    input.running?.pid !== running?.pid ||
    input.running?.url !== running?.url ||
    Boolean(input.running) !== Boolean(running)
  )
    throw Error('changed')
}
