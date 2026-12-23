/**
 * The interface the app's own local servers bind to.
 *
 * @remarks
 * Node binds every interface when `listen` gets no host, which puts a server meant for the browser
 * on this machine on the local network too.
 */
export const LOOPBACK_HOST = '127.0.0.1';

const LOOPBACK_HOSTNAMES = new Set(['localhost', LOOPBACK_HOST, '[::1]']);

/**
 * Whether a `Host` header names this machine's loopback interface. The port is not compared: a
 * DNS-rebinding page can only send its own hostname, so the name is what tells the two apart.
 */
export function isLoopbackHost(host: string | undefined): boolean {
  if (!host || host.includes('@'))
    return false;

  try {
    return LOOPBACK_HOSTNAMES.has(new URL(`http://${host}`).hostname);
  }
  catch {
    return false;
  }
}
