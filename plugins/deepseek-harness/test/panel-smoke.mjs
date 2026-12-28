import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright-core')
const { buildSync } = createRequire(import.meta.url)('esbuild')
const harness = buildSync({
  bundle: true,
  write: false,
  nodePaths: createRequire(import.meta.url).resolve.paths('react'),
  stdin: {
    resolveDir: process.cwd(),
    contents: `
 import React from 'react'
 import {createRoot} from 'react-dom/client'
 window.__ModuleLoader__={load(module){
  const slots = {}
  let strings
  module.factory(()=>React).apply({
   effect:fn=>fn(),
   locale:{register:(_,s)=>strings=s,bind:()=>key=>strings[window.language][key]},
   slots:{inject:(_,fn)=>fn(),register:({name},component)=>{slots[name]=component}},
  })
  const h = React.createElement
  createRoot(document.body).render(h(React.Fragment, null,
    h('aside', {style:{position:'absolute', visibility:'hidden'}},
      ...[16, 18].map(size => h(slots['sidebar.panellist'], {size, key:size}))),
    h(slots.main)
  ))
 }}
 `,
  },
}).outputFiles[0].text
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH })
try {
  const page = await browser.newPage({ viewport: { width: 800, height: 540 } })
  page.setDefaultTimeout(4000)
  page.on('pageerror', (err) => {
    throw err
  })
  const power = page.getByRole('switch')
  const click = (label) => page.getByRole('button', { name: label, exact: true }).click()
  const running = { url: 'http://127.0.0.1:8142', pid: 412 }
  const desktop = { id: 'desktop', version: '0.1.8' }
  async function mount(language, state, posts = []) {
    await page.goto('about:blank')
    await page.evaluate(
      ({ language, state, posts }) => {
        window.language = language
        window.requests = []
        let current = { nonce: 'test', revision: 7, pluginVersion: '0.2.5', ...state }
        let postIndex = 0
        window.fetch = async (_, options) => {
          if (options?.method === 'POST') {
            const body = JSON.parse(options.body)
            if (body.action === 'listProjects') return Response.json({ projects: [] })
            window.sent = body
            window.requests.push(body)
            const next = posts[postIndex++]
            if (next?.error) {
              if (next.state) current = { ...current, ...next.state, nonce: 'test' }
              return Response.json({ error: next.error }, { status: 400 })
            }
            if (next) {
              current = {
                ...current,
                ...next,
                nonce: 'test',
                revision: next.revision ?? current.revision,
              }
            }
            return Response.json(current)
          }
          return Response.json(current)
        }
      },
      { language, state, posts },
    )
    await page.addScriptTag({ content: harness })
    await page.addScriptTag({ path: fileURLToPath(new URL('../client.js', import.meta.url)) })
    await page.locator('.odc-trigger').waitFor()
  }
  async function sent() {
    await page.waitForFunction(() => window.sent)
    return page.evaluate(() => window.sent)
  }
  async function requests() {
    return page.evaluate(() => window.requests)
  }
  for (const lang of ['zh', 'en']) {
    const zh = lang === 'zh'
    const restart = zh ? '重启' : 'Restart'
    await mount(lang, {
      installed: true,
      running,
      workspaceOwner: 'local',
      desktopState: 'desktopStopped',
      desktopControl: { ...desktop, state: 'stopped' },
    })
    const sidebar = page.locator('aside')
    const icons = sidebar.locator('svg')
    const geometry = await icons.evaluateAll((nodes) =>
      nodes.map((svg) => {
        const { width, height } = svg.getBoundingClientRect()
        const box = svg.getBBox()
        const scale = 16 / svg.viewBox.baseVal.width
        const bounds = [box.x, box.y, box.width, box.height].map((n) => Math.round(n * scale))
        return { size: [width, height], bounds }
      }),
    )
    assert.deepEqual(geometry, [
      { size: [16, 16], bounds: [2, 1, 12, 14] },
      { size: [18, 18], bounds: [2, 1, 12, 14] },
    ])
    for (const color of ['rgb(249, 250, 251)', 'rgb(15, 17, 21)']) {
      await sidebar.evaluate((el, color) => (el.style.color = color), color)
      for (const icon of await icons.all()) {
        const outline = await icon.locator('rect').evaluateAll((nodes) =>
          nodes.map((node) => [getComputedStyle(node).stroke, getComputedStyle(node).fill]),
        )
        assert.deepEqual(outline, [[color, 'none']])
        const paints = await icon.locator('path, rect').evaluateAll((nodes) =>
          nodes.flatMap((node) => [getComputedStyle(node).stroke, getComputedStyle(node).fill]),
        )
        assert.deepEqual([...new Set(paints.filter((paint) => paint !== 'none'))], [color])
      }
    }
    const plugin = page.locator('.odc header .odc-plugin')
    await plugin.waitFor()
    assert.equal(await plugin.innerText(), 'dsh-opendirector v0.2.5')
    await page.locator('.odc-trigger').click()
    const labels = zh ? ['桌面应用', '后台服务', '远程服务'] : ['Desktop app', 'Background service', 'Remote service']
    const items = page.getByRole('menuitemradio')
    await items.first().waitFor()
    assert.deepEqual((await items.allInnerTexts()).map((text) => text.split('\n')[0].trim()), labels)
    await page.locator('[data-kind=desktop]').click()
    assert(await power.isDisabled())
    await page.getByText(zh ? '卸载桌面应用' : 'Uninstall desktop app', { exact: true }).waitFor()
    await click(zh ? '连接后台服务' : 'Connect to background service')
    assert.deepEqual(await sent(), { action: 'connectLocal', input: running.url, revision: 7 })
    await page.setViewportSize({ width: 420, height: 540 })
    await mount(lang, { installed: true, running, pluginVersion: '0.3.1' })
    assert.equal(await plugin.innerText(), 'dsh-opendirector v0.3.1')
    assert(await page.locator('.odc header').evaluate((header) => header.scrollWidth <= header.clientWidth))
    await page.setViewportSize({ width: 800, height: 540 })
    await power.click()
    await click(restart)
    assert.deepEqual(await sent(), { action: 'restart', input: running, revision: 7 })
    await mount(lang, {
      bound: { kind: 'desktop' },
      desktopControl: { ...desktop, state: 'running', unhealthy: true },
    })
    await page.getByText(zh ? '进程运行中 · 服务无响应' : 'Running · Not responding').waitFor()
    await page.getByText(zh ? /关闭窗口.*断开.*开关.*重启/ : /Closing the window.*disconnecting.*switch.*restart/).waitFor()
    await power.click()
    const warning = page.getByRole('alertdialog')
    await warning.getByText(zh ? /退出.*停止.*重启.*重新连接.*保留/ : /Quit.*stops.*Restart.*reconnects.*kept/).waitFor()
    await click(zh ? '取消' : 'Cancel')
    assert.equal(await page.evaluate(() => window.sent), undefined)
    await power.click()
    await click(restart)
    assert.equal((await sent()).action, 'restartDesktop')
    await mount(lang, {
      desktop: { version: desktop.version, url: running.url },
      desktopControl: { ...desktop, state: 'running', external: true },
    })
    assert.equal(await power.count(), 0)
    await click(zh ? '接管桌面应用' : 'Manage desktop app')
    assert.equal(await page.evaluate(() => window.sent), undefined)
    await click(zh ? '允许' : 'Allow')
    assert.deepEqual(await sent(), { action: 'adoptDesktop', input: { id: 'desktop' }, revision: 7 })

    const restartDesktop = zh ? '重启桌面应用' : 'Restart desktop app'
    const manageAndRestart = zh ? '接管并重启' : 'Manage and restart'
    const restartNow = zh ? '确认重启' : 'Restart now'
    const externalState = {
      desktop: { version: desktop.version, url: running.url },
      desktopControl: { ...desktop, state: 'running', external: true },
    }
    const adoptedState = {
      bound: { kind: 'desktop', url: running.url },
      connected: { kind: 'desktop', url: running.url, version: desktop.version },
      desktop: { version: desktop.version, url: running.url },
      desktopControl: { ...desktop, state: 'running', external: false },
    }
    const externalPermissionText = zh
      ? /只能连接.*接管.*关闭.*重启.*升级/
      : /can only connect.*managing.*quit.*restart.*update/i
    const externalRestartText = zh
      ? /保存.*等待任务完成.*接管.*关闭.*重启.*升级.*先退出应用.*尝试恢复原连接.*已保存的工程不受影响/
      : /save your work.*wait for jobs.*managing.*quit.*restart.*update.*quit and reopen.*try to reconnect.*saved projects are safe/i
    const adoptedRestartText = zh
      ? /保存.*等待任务完成.*先退出应用.*尝试恢复原连接.*已保存的工程不受影响/
      : /save your work.*wait for jobs.*quit and reopen.*try to reconnect.*saved projects are safe/i

    await mount(lang, externalState, [
      { revision: 8, ...adoptedState },
      {
        revision: 9,
        connected: { kind: 'desktop', url: running.url, version: desktop.version },
        desktopControl: { ...desktop, state: 'running', external: false },
      },
    ])
    assert.equal(await power.count(), 0)
    await page.getByText(externalPermissionText).waitFor()
    await click(restartDesktop)
    const externalRestartDialog = page.getByRole('alertdialog', { name: restartDesktop })
    await externalRestartDialog.getByText(externalRestartText).waitFor()
    assert.equal(await page.getByRole('alertdialog').count(), 1)
    assert.equal(await page.getByRole('button', { name: restartDesktop, exact: true }).count(), 0)
    assert.deepEqual(await requests(), [])
    await externalRestartDialog.getByRole('button', { name: zh ? '取消' : 'Cancel', exact: true }).click()
    assert.deepEqual(await requests(), [])
    await page.waitForFunction((label) => document.activeElement?.textContent === label, restartDesktop)
    await click(restartDesktop)
    await page
      .getByRole('alertdialog', { name: restartDesktop })
      .getByRole('button', { name: manageAndRestart, exact: true })
      .click()
    await page.waitForFunction(() => window.requests.length === 2)
    assert.deepEqual(await requests(), [
      { action: 'adoptDesktop', input: { id: 'desktop' }, revision: 7 },
      { action: 'restartDesktop', input: { id: 'desktop' }, revision: 8 },
    ])
    await page.waitForFunction((label) => document.activeElement?.textContent === label, restartDesktop)

    await mount(lang, externalState, [{ revision: 8, ...adoptedState }, { error: 'desktopStartFailed' }])
    await click(restartDesktop)
    await page
      .getByRole('alertdialog', { name: restartDesktop })
      .getByRole('button', { name: manageAndRestart, exact: true })
      .click()
    await page
      .getByRole('alert', { name: '' })
      .getByText(zh ? /未能连接桌面应用/ : /Could not connect/)
      .waitFor()
    await page.waitForFunction(() => document.activeElement?.getAttribute('role') === 'alert')
    assert.match(
      await page.evaluate(() => document.activeElement?.textContent || ''),
      zh ? /未能连接桌面应用/ : /Could not connect/,
    )
    assert.deepEqual(await requests(), [
      { action: 'adoptDesktop', input: { id: 'desktop' }, revision: 7 },
      { action: 'restartDesktop', input: { id: 'desktop' }, revision: 8 },
    ])
    assert.equal(await power.count(), 1)
    assert.equal(await page.getByText(externalPermissionText).count(), 0)

    await mount(lang, externalState, [
      {
        revision: 8,
        ...adoptedState,
        desktopControl: { ...desktop, id: 'other-desktop', state: 'running', external: false },
      },
    ])
    await click(restartDesktop)
    await page
      .getByRole('alertdialog', { name: restartDesktop })
      .getByRole('button', { name: manageAndRestart, exact: true })
      .click()
    await page
      .getByRole('alert', { name: '' })
      .getByText(zh ? '服务已变化，请重新检测。' : 'Service changed. Check again.')
      .waitFor()
    await page.waitForFunction(() => document.activeElement?.getAttribute('role') === 'alert')
    assert.deepEqual(await requests(), [
      { action: 'adoptDesktop', input: { id: 'desktop' }, revision: 7 },
    ])
    assert.equal(await power.count(), 1)
    assert.equal(await page.getByText(externalPermissionText).count(), 0)
    await page.getByRole('button', { name: restartDesktop, exact: true }).waitFor()

    await mount(lang, adoptedState)
    const adoptedRestart = page.getByRole('button', { name: restartDesktop, exact: true })
    await adoptedRestart.waitFor()
    assert.equal(await page.getByRole('switch').count(), 1)
    const powerHint = page.getByText(
      zh ? /关闭窗口.*断开.*开关.*重启/ : /Closing the window.*disconnecting.*switch.*restart/i,
    )
    await powerHint.waitFor()
    await adoptedRestart.click()
    await page
      .getByRole('alertdialog', { name: restartDesktop })
      .getByText(adoptedRestartText)
      .waitFor()
    assert.equal(await page.getByRole('alertdialog').count(), 1)
    assert.equal(await page.getByRole('button', { name: restartDesktop, exact: true }).count(), 0)
    assert.equal(await powerHint.count(), 0)
    assert.deepEqual(await requests(), [])
    await page.keyboard.press('Escape')
    await page.waitForFunction((label) => document.activeElement?.textContent === label, restartDesktop)
    assert.equal(await powerHint.count(), 1)
    assert.deepEqual(await requests(), [])
    await adoptedRestart.click()
    await page
      .getByRole('alertdialog', { name: restartDesktop })
      .getByRole('button', { name: zh ? '取消' : 'Cancel', exact: true })
      .click()
    assert.deepEqual(await requests(), [])
    await adoptedRestart.click()
    await page
      .getByRole('alertdialog', { name: restartDesktop })
      .getByRole('button', { name: restartNow, exact: true })
      .click()
    assert.deepEqual(await sent(), { action: 'restartDesktop', input: { id: 'desktop' }, revision: 7 })
    assert.deepEqual(await requests(), [
      { action: 'restartDesktop', input: { id: 'desktop' }, revision: 7 },
    ])
    await page.waitForFunction((label) => document.activeElement?.textContent === label, restartDesktop)

    const upgradeState = { ...adoptedState, desktopUpdate: '0.1.9', desktopCanUpgrade: true }
    await mount(lang, upgradeState)
    const upgradeEntry = page.getByRole('button', {
      name: zh ? '升级并重启' : 'Update and restart',
      exact: true,
    })
    await upgradeEntry.waitFor()
    await click(restartDesktop)
    await page.getByRole('alertdialog', { name: restartDesktop }).waitFor()
    assert.equal(await page.getByRole('alertdialog').count(), 1)
    assert.equal(await upgradeEntry.count(), 0)
    await page
      .getByRole('alertdialog', { name: restartDesktop })
      .getByRole('button', { name: zh ? '取消' : 'Cancel', exact: true })
      .click()
    await upgradeEntry.waitFor()
    await upgradeEntry.click()
    const upgradeDialog = page.getByRole('alertdialog', {
      name: zh ? '确认升级' : 'Confirm upgrade',
    })
    await upgradeDialog.waitFor()
    assert.equal(await page.getByRole('alertdialog').count(), 1)
    assert.equal(await page.getByRole('button', { name: restartDesktop, exact: true }).count(), 0)
    await upgradeDialog.getByRole('button', { name: zh ? '取消' : 'Cancel', exact: true }).click()
    await page.getByRole('button', { name: restartDesktop, exact: true }).waitFor()

    const offer = { ...desktop, update: '0.1.9', stopped: true }
    await mount(lang, {
      bound: { kind: 'desktop' },
      desktopState: 'desktopStopped',
      desktopControl: { ...desktop, state: 'stopped' },
      desktopCanUpgrade: true,
      desktopStoppedOffer: offer,
    })
    await click(zh ? '立即升级' : 'Upgrade now')
    await click(zh ? '确认升级' : 'Confirm upgrade')
    assert.deepEqual(await sent(), {
      action: 'upgradeDesktop',
      input: { ...offer, revision: 7 },
      revision: 7,
    })
    await mount(lang, { workspaceOwner: 'local', installed: true })
    await page.getByText(zh ? '进程运行中 · 服务无响应' : 'Running · Not responding').waitFor()
    assert.equal(await power.count(), 0)
    await mount(lang, { active: 'local', phase: 'downloading', installation: { updatedAt: Date.now() - 180000 } })
    await page.getByText(zh ? /上次进展.*仍在运行/ : /Last progress.*still running/).waitFor()
    await page.getByText(zh ? /两分钟.*网络和磁盘/ : /two minutes.*network and disk/i).waitFor()
    assert.equal(await page.getByRole('button', { name: zh ? '安装并启动' : 'Install and start' }).count(), 0)
    await mount(lang, { localError: 'downloadFailed', desktopState: 'uninstalled' })
    await click(zh ? '查看桌面应用' : 'Review desktop app')
    assert.equal(await page.evaluate(() => window.sent), undefined)
    await click(zh ? '下载安装' : 'Download and install')
    assert.equal((await sent()).action, 'installDesktop')
    await mount(lang, { interrupted: 'restart' })
    await click(zh ? '知道了' : 'Dismiss')
    assert.equal((await sent()).action, 'acknowledge')
    console.log(lang, 'panel lifecycle passed')
  }
} finally {
  await browser.close()
}
