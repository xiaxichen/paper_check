// A test guard for Node-based CLI launches. Only the synthetic fixture uses TCP.
import { Socket } from 'node:net'
const connect = Socket.prototype.connect
Socket.prototype.connect = function (...args) {
  const opts = Array.isArray(args[0]) ? args[0][0] : args[0]
  const host = typeof opts === 'object' ? opts?.host : args[1]
  if (typeof host === 'string' && host !== '127.0.0.1') {
    throw new Error('This study only uses a local fixture')
  }
  return connect.apply(this, args)
}
const originalFetch = globalThis.fetch
globalThis.fetch = (resource, options) => {
  const url = new URL(resource instanceof Request ? resource.url : resource)
  if (url.hostname !== '127.0.0.1' || url.protocol !== 'http:') {
    throw new Error('This study only uses a local fixture')
  }
  return originalFetch(resource, { ...options, redirect: 'error' })
}
