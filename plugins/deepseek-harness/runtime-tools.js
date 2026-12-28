import { downloadPolicy, selectSource, failedSource } from './sources.js'
import { execFile } from 'node:child_process'
import { existsSync } from 'node:fs'
import { chmod, mkdir, mkdtemp, rename, rm } from 'node:fs/promises'
import { basename, join, posix, win32 } from 'node:path'
import { promisify } from 'node:util'
import { download, verifyImage } from './desktop-upgrade.js'

const targets = {
  'win32-x64': {
    wheel:
      'https://files.pythonhosted.org/packages/11/0b/50e13ebc1eedb36d88524b7740f78351be33213073e3faf81ac8925d0c6e/uv-0.9.18-py3-none-win_amd64.whl',
    archive: 'c82b0e2e36b33e2146fba5f0ae6906b9679b3b5fe6a712e5d624e45e441e58e9',
    uv: 'c2a8945544a94b91f5e9e2aee1515719db6460197f7a6f02ac3d238464e94159',
    ffmpeg: '4b3a7a7c41a4064a8738536da6a304371c1fdc567c599ccb768bebd49ccdb9fb',
    ffprobe: 'c75d3ea9d6ab334ee2e90f15232af80aeac24d8a3185cd6ba19680acb8f43732',
  },
  'darwin-arm64': {
    wheel:
      'https://files.pythonhosted.org/packages/b7/0b/9487d83adf5b7fd1e20ced33f78adf84cb18239c3d7e91f224cedba46c08/uv-0.9.18-py3-none-macosx_11_0_arm64.whl',
    archive: 'cf33f4146fd97e94cdebe6afc5122208eea8c55b65ca4127f5a5643c9717c8b8',
    uv: '00bfc5ba2eb99c5e74a448df28656c644e4dd62df0d847ee07081c48b41cd8bc',
    ffmpeg: '9f865039102a1139c7057d7f21ddaacd106d602fa3af1f99b70f43d520439b8c',
    ffprobe: '05a26b32c32115785d48b01601e104712bbc6c2b1d363b9cf44c42232684e25e',
  },
}

const release = 'https://github.com/descriptinc/ffmpeg-ffprobe-static/releases/download/b6.1.2-rc.1/'
const systemTar =
  process.platform === 'win32' ? join(process.env.SystemRoot, 'System32/tar.exe') : '/usr/bin/tar'
const verify = (file, hash) => verifyImage(file, hash + '  ' + basename(file))

export function hasManagedTools(target = process.platform + '-' + process.arch) {
  return Object.hasOwn(targets, target)
}

export function findTool(tool, path, platform = process.platform, exists = existsSync) {
  const windows = platform === 'win32'
  const paths = windows ? win32 : posix
  for (const entry of path.split(paths.delimiter)) {
    const dir = entry.replace(/^"(.+)"$/, '$1')
    if (!paths.isAbsolute(dir)) continue
    const file = paths.join(dir, windows ? tool + '.exe' : tool)
    if (exists(file)) return file
  }
}

export async function privateTool(
  root,
  tool,
  install,
  { target = process.platform + '-' + process.arch, get = download, policy = downloadPolicy() } = {},
) {
  const spec = targets[target]
  if (!spec?.[tool]) return
  const name = target.startsWith('win32') ? tool + '.exe' : tool
  const cache = join(root, 'tools', target, spec[tool])
  const file = join(cache, name)
  try {
    await verify(file, spec[tool])
    return file
  } catch {
    if (!install) return
  }
  await mkdir(cache, { recursive: true, mode: 0o700 })
  const dir = await mkdtemp(join(cache, '.install-'))
  try {
    const staged = join(dir, name)
    const isWheel = tool === 'uv'
    const category = isWheel ? 'pypi' : 'github'
    const original = isWheel ? spec.wheel : release + tool + '-' + target
    const suffix = original.slice(policy.sources[category].official.length)
    const dest = isWheel ? join(dir, 'uv.whl') : staged
    const prefix = await selectSource(policy, category, suffix)
    try {
      const limit = (isWheel ? 24 : 128) * 1024 * 1024
      try {
        await get(prefix + suffix, dest, limit)
      } catch (error) {
        if (![18, 56].includes(error.code)) throw error
        await get(prefix + suffix, dest, limit)
      }
      await verify(dest, isWheel ? spec.archive : spec[tool])
    } catch (error) {
      failedSource(policy, category, prefix)
      throw error
    }
    if (isWheel) {
      await promisify(execFile)(
        systemTar,
        ['-xf', dest, '-C', dir, '--strip-components', '2', 'uv-0.9.18.data/scripts/' + name],
        { windowsHide: true, timeout: 30000 },
      )
      await verify(staged, spec[tool])
    }
    await chmod(staged, 0o755)
    await rename(staged, file)
    return file
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
}
