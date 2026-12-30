// DSH 0.4 client bundle. React and the sidebar extension slot belong to the
// host. This entry never reads a file, calls the kernel, or sees model settings.
window.__ModuleLoader__.load({
  id: 'dsh-plugin-papercheck',
  factory(require) {
    const h = require('react').createElement
    const label = '打开文档审查工作台'
    const loopback = /^http:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::[1-9]\d{0,4})?\/?$/i

    function supportedPage(location) {
      // Electron registers the application and its auxiliary windows under
      // different hosts. Only the main app document may expose this entry.
      if (location.protocol === 'dsh-app:') {
        return location.origin === 'dsh-app://app' && location.hostname === 'app'
          && location.host === 'app' && location.port === '' && location.pathname === '/'
          && /^dsh-app:\/\/app\/(?:[?#].*)?$/.test(location.href)
      }
      return (location.protocol === 'http:' || location.protocol === 'https:')
        && ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname)
        && /^https?:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::[1-9]\d{0,4})?\//.test(location.href)
    }

    function workbenchHref(base, visible) {
      if (visible !== true || !supportedPage(window.location)
        || typeof base !== 'string' || !loopback.test(base)) return null
      try {
        return new URL(base).origin + '/'
      } catch {
        return null
      }
    }

    function PaperCheckLink({ wide, useWorkbenchEndpoint, useWorkbenchVisible }) {
      const endpoint = useWorkbenchEndpoint(value => value)
      const visible = useWorkbenchVisible(value => value)
      const href = workbenchHref(endpoint, visible)
      if (!href) return null
      return h('a', {
        href, target: '_blank', rel: 'noopener noreferrer', referrerPolicy: 'no-referrer',
        title: label, 'aria-label': label, 'data-papercheck-workbench': '',
        style: {
          display: 'flex', alignItems: 'center', justifyContent: wide ? 'flex-start' : 'center',
          gap: 8, padding: wide ? '8px 10px' : '8px 0', color: 'inherit', fontSize: 13,
          borderRadius: 8, minHeight: 34, textDecoration: 'none', boxSizing: 'border-box',
        },
      },
      h('svg', {
        viewBox: '0 0 24 24', width: 18, height: 18, fill: 'none',
        stroke: 'currentColor', strokeWidth: 1.7, strokeLinecap: 'round', strokeLinejoin: 'round',
        'aria-hidden': true, style: { flexShrink: 0 },
      }, h('path', { d: 'M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8l-6-6Zm0 0v6h6M8 14l3 3 5-6' })),
      wide ? h('span', null, label) : null)
    }

    return {
      inject: ['slots'],
      apply(ctx, config) {
        // A remote browser's loopback is a different machine.
        if (!supportedPage(window.location)) return
        ctx.slots.inject('sidebar.footer.action', () => ctx.slots.register({
          name: 'sidebar.footer.action',
          id: 'papercheck-workbench',
          inject: () => ({
            hooks: {
              workbenchEndpoint: config.kernelBaseUrl,
              workbenchVisible: config.showWorkbench,
            },
          }),
        }, PaperCheckLink))

        // Older profiles keep the sidebar alone. Read live settings again on
        // invocation: a menu pick may outlive the address or the registration.
        ctx.inject?.(['commandUi'], scope => {
          scope.effect(() => {
            let active = true
            const target = () => active ? workbenchHref(
              config.kernelBaseUrl?.getSnapshot(), config.showWorkbench?.getSnapshot(),
            ) : null
            const unregister = scope.commandUi.register({
              name: 'papercheck',
              description: () => label,
              available: () => target() !== null,
              ui: {
                kind: 'action',
                run() {
                  const href = target()
                  if (href) window.open(href, '_blank', 'noopener,noreferrer')
                },
              },
            })
            return () => {
              active = false
              unregister()
            }
          }, 'papercheck: /papercheck')
        })
      },
    }
  },
})
