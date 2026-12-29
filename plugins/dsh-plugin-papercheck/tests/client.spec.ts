import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { describe, expect, it } from 'vitest'

const client = readFileSync(new URL('../src/client.js', import.meta.url), 'utf8')
const manifest = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'))
type Entry = { type: string; props: Record<string, unknown>; children: unknown[] }
type Module = { id: string; factory(load: (name: string) => unknown): {
  inject: string[]
  apply(ctx: object, config: object): void
} }

/** Minimal loader and slot renderer, no browser, disk writes or HTTP calls. */
function mount(href = 'http://127.0.0.1:3080/?key=private#private', origin?: string) {
  let registration!: Module
  const url = new URL(href)
  const win = {
    // Electron registers dsh-app as a standard secure scheme. Node's plain URL returns null.
    location: { href, hostname: url.hostname, protocol: url.protocol, host: url.host, pathname: url.pathname,
      port:url.port,origin:origin ?? (url.protocol==='dsh-app:' ? 'dsh-app://'+url.host : url.origin) },
    __ModuleLoader__: { load(m: Module) { registration = m } },
  }
  runInNewContext(client, { window: win, URL })
  expect(registration.id).toBe(manifest.name)
  const plugin = registration.factory(name => {
    expect(name).toBe('react')
    return {
      createElement(type: string, props: object, ...children: unknown[]) {
        return { type, props, children }
      },
    }
  })
  expect(plugin.inject).toEqual(['slots'])
  const config = {
    kernelBaseUrl: { getSnapshot: () => 'http://127.0.0.1:9123' },
    showWorkbench: { getSnapshot: () => true },
  }
  let render: ((wide: boolean) => Entry | null) | undefined
  const slots = {
    inject(slot: string, register: () => void) {
      expect(slot).toBe('sidebar.footer.action')
      register()
    },
    register(spec: { name: string; id: string; inject(): { hooks: Record<string, unknown> } },
      component: (props: object) => Entry | null) {
      expect(spec.name).toBe('sidebar.footer.action')
      expect(spec.id).toBe('papercheck-workbench')
      expect(spec.inject().hooks).toEqual({
        workbenchEndpoint: config.kernelBaseUrl, workbenchVisible: config.showWorkbench,
      })
      render = wide => component({
        wide,
        useWorkbenchEndpoint: () => config.kernelBaseUrl.getSnapshot(),
        useWorkbenchVisible: () => config.showWorkbench.getSnapshot(),
      })
    },
  }
  plugin.apply({ slots }, config)
  return { config, render }
}

describe('DSH sidebar workbench entry', () => {
  it('declares a browser half on the existing package', () => {
    expect(manifest.dsh.client.platform).toBe('web')
    expect(manifest.exports['./client']).toBe('./lib/client.js')
    expect(manifest.files).toContain('lib/client.js')
  })

  it('uses the current origin only, with a narrow icon and an accessible label', () => {
    const { render, config } = mount()
    expect(render!(true)).toMatchObject({
      type: 'a',
      props: {
        href: 'http://127.0.0.1:9123/', target: '_blank', rel: 'noopener noreferrer',
        referrerPolicy: 'no-referrer', 'aria-label': '打开文档审查工作台',
      },
    })
    expect(JSON.stringify(render!(true))).not.toContain('private')
    expect(render!(false)?.children[1]).toBeNull()
    config.kernelBaseUrl.getSnapshot = () => 'http://[::1]:8181/'
    expect(render!(true)?.props.href).toBe('http://[::1]:8181/')
    config.showWorkbench.getSnapshot = () => false
    expect(render!(true)).toBeNull()
  })

  it.each(['https://localhost', 'http://127.0.0.1:99999/', 'http://127.0.0.1:0/',
    'http://127.0.0.1/files', 'http://user:password@localhost:8765/',
    'http://localhost?token=private', 'http://localhost/#private', 'http://localhost.example'])(
    'does not render an unsafe or non-root origin %s', base => {
      const { render, config } = mount('http://localhost:3080/')
      config.kernelBaseUrl.getSnapshot = () => base
      expect(render!(true)).toBeNull()
    },
  )

  it.each(['dsh-app://app/', 'dsh-app://app/?key=private#private', 'dsh-app://app/#private',
    'http://localhost:3080/', 'https://[::1]:3080/', 'http://127.0.0.1:3080/session/7'])(
    'allows only the main Desktop document or local Web surface %s', href => {
      const {render,config}=mount(href)
      const link=render!(true)
      expect(link?.props).toMatchObject({
        href:'http://127.0.0.1:9123/',target:'_blank',rel:'noopener noreferrer',referrerPolicy:'no-referrer',
      })
      expect(JSON.stringify(link)).not.toContain('private')
      config.kernelBaseUrl.getSnapshot=()=>'http://127.0.0.1.evil.test:8765/'
      expect(render!(true)).toBeNull()
      config.kernelBaseUrl.getSnapshot=()=>'dsh-app://app/'
      expect(render!(true)).toBeNull()
    },
  )
  it.each([
    'https://remote.example/', 'http://localhost.evil.test/', 'http://127.0.0.1.evil.test/',
    'https://app/', 'https://app.evil.test/#dsh-app://app/', 'http://user@127.0.0.1/',
    'file://localhost/', 'ftp://127.0.0.1/', 'ws://localhost/', 'blob:http://localhost/id',
    'other://app/', 'dsh-app://localhost/', 'dsh-app://127.0.0.1/', 'dsh-app://[::1]/',
    'dsh-app://shell/', 'dsh-app://app.evil.test/', 'dsh-app://app./', 'dsh-app://app:80/',
    'dsh-app://app@evil.test/', 'dsh-app://user@app/', 'dsh-app://app/welcome',
    'dsh-app://app//', 'dsh-app://app/%2F', 'dsh-app://app/../', 'dsh-app://%61pp/',
  ])('skips a remote, auxiliary or misleading surface %s', href=>{
    expect(mount(href).render).toBeUndefined()
  })
  it.each(['null','dsh-app://shell','https://app'])('requires the Electron application origin, received %s',origin=>{
    expect(mount('dsh-app://app/',origin).render).toBeUndefined()
  })
})
