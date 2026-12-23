import type { LogService } from '@electron/main/log-service';
import type { WalletBridgeNotification, WalletBridgeRequest } from '@shared/wallet-bridge-types';
import type { IncomingMessage } from 'node:http';
import type { RpcRequest } from '@/types';
import { WalletBridgeNotConnectedError, WalletBridgeTimeoutError } from '@electron/main/wallet-bridge-errors';
import { isLoopbackHost, LOOPBACK_HOST } from '@shared/loopback';
import { ROTKI_RPC_METHODS, ROTKI_RPC_RESPONSES } from '@shared/proxy/constants';
import { WebSocketServer } from 'ws';
import { WalletBridgeConnectionManager } from './wallet-bridge-connection-manager';
import { WalletBridgeMessageHandler } from './wallet-bridge-message-handler';
import {
  IDLE_TIMEOUT_MS,
  type PendingRequest,
  REQUEST_TIMEOUT_MS,
  SERVER_CLOSE_TIMEOUT_MS,
  type WalletBridgeIpcCallbacks,
  WEBSOCKET_PATH,
} from './wallet-bridge-ws-types';

/** Refusals are logged once per origin and host, up to this many, so a retrying page cannot flood the log. */
const MAX_LOGGED_REFUSED_CLIENTS = 10;

/**
 * Whether a handshake comes from the bridge page the app opened.
 *
 * @remarks
 * Browsers apply no CORS to websockets, so without this any open tab could connect and, through
 * the takeover of the active connection, receive the app's wallet requests and answer them. A
 * browser always sends `Origin` on a websocket handshake, so one that does not name the page
 * served on `pagePort` is refused, and so is a `Host` that is not loopback (DNS rebinding).
 */
export function admitsBridgeClient(request: Pick<IncomingMessage, 'headers'>, pagePort: number): boolean {
  const { host, origin } = request.headers;
  if (!isLoopbackHost(host))
    return false;

  return origin === `http://${LOOPBACK_HOST}:${pagePort}` || origin === `http://localhost:${pagePort}`;
}

/**
 * WebSocket server for managing wallet bridge connections
 */
export class WalletBridgeWebSocketServer {
  private wsServer: WebSocketServer | undefined;
  private readonly pendingRequests = new Map<string, PendingRequest>();
  private idleTimer?: NodeJS.Timeout;
  private requestIdNonce = 0;
  private readonly connectionManager: WalletBridgeConnectionManager;
  private readonly messageHandler: WalletBridgeMessageHandler;

  constructor(private readonly logger: LogService) {
    this.connectionManager = new WalletBridgeConnectionManager(logger);
    this.messageHandler = new WalletBridgeMessageHandler(
      logger,
      this.pendingRequests,
      () => this.connectionManager.getActiveConnectionId(),
    );
  }

  /**
   * Start the WebSocket server on the specified loopback port.
   *
   * @remarks
   * The bridge page is served one port below, and only its origin may connect.
   */
  public async start(port: number): Promise<void> {
    if (this.wsServer) {
      return;
    }

    const pagePort = port - 1;
    const refusedClients = new Set<string>();

    return new Promise((resolve, reject) => {
      const wss = new WebSocketServer({
        host: LOOPBACK_HOST,
        port,
        path: WEBSOCKET_PATH,
        verifyClient: ({ req }: { req: IncomingMessage }): boolean => {
          if (admitsBridgeClient(req, pagePort))
            return true;

          const client = `origin ${req.headers.origin ?? '<none>'} on host ${req.headers.host ?? '<none>'}`;
          if (refusedClients.size < MAX_LOGGED_REFUSED_CLIENTS && !refusedClients.has(client)) {
            refusedClients.add(client);
            this.logger.warn(`Refused a wallet bridge connection from ${client}`);
          }
          return false;
        },
      });

      wss.once('error', reject);

      wss.on('listening', () => {
        wss.removeListener('error', reject);
        wss.on('error', (error) => {
          this.logger.error('WebSocket server error:', error);
        });

        this.wsServer = wss;
        this.logger.info(`Wallet bridge WebSocket server started at ws://${LOOPBACK_HOST}:${port}${WEBSOCKET_PATH}`);
        resolve();
      });

      wss.on('connection', (ws) => {
        const shouldNotifyReconnection = this.connectionManager.shouldNotifyReconnection();

        // Register the new connection
        const currentConnectionId = this.connectionManager.registerConnection(ws);

        // Handle connection takeover if needed
        this.connectionManager.handleConnectionTakeover(
          currentConnectionId,
          connectionId => this.cancelPendingRequestsForConnection(connectionId),
        );

        // Notify about connection status
        this.connectionManager.notifyConnectionStatus(port, shouldNotifyReconnection);

        // Start idle timer when connection is established
        this.resetIdleTimer();

        ws.on('message', (data) => {
          const messageString = typeof data === 'string' ? data : data.toString();
          this.messageHandler.handleMessage(messageString, () => {
            if (this.connectionManager.getActiveConnection() === ws)
              this.resetIdleTimer();
          });
        });

        ws.on('close', () => {
          const wasActive = this.connectionManager.handleConnectionClose(
            ws,
            connectionId => this.cancelPendingRequestsForConnection(connectionId),
          );
          if (wasActive)
            this.clearIdleTimer();
        });

        ws.on('error', (error) => {
          this.logger.error('Wallet bridge WebSocket error:', error);
        });
      });
    });
  }

  private resetIdleTimer(): void {
    if (this.idleTimer) {
      clearTimeout(this.idleTimer);
    }

    this.idleTimer = setTimeout(() => {
      this.logger.info('WebSocket connection idle timeout reached, closing connection');
      this.disconnect();
    }, IDLE_TIMEOUT_MS);
  }

  private clearIdleTimer(): void {
    if (this.idleTimer) {
      clearTimeout(this.idleTimer);
      this.idleTimer = undefined;
    }
  }

  private getNextRequestId(): string {
    return `req_${++this.requestIdNonce}`;
  }

  /** Send an RPC request to the wallet bridge */
  public async sendToWalletBridge(message: RpcRequest): Promise<any> {
    return new Promise((resolve, reject) => {
      const activeConnection = this.connectionManager.getActiveConnection();
      if (!activeConnection || activeConnection.readyState !== activeConnection.OPEN) {
        reject(new WalletBridgeNotConnectedError());
        return;
      }

      // Generate id and add jsonrpc to create a proper WebSocket message
      const id = this.getNextRequestId();
      const requestMessage: WalletBridgeRequest = {
        ...message,
        id,
        jsonrpc: '2.0',
      };

      // Store the promise handlers with current connection ID
      this.pendingRequests.set(id, {
        resolve,
        reject,
        connectionId: this.connectionManager.getActiveConnectionId(),
      });

      // Reset idle timer on outgoing messages
      this.resetIdleTimer();

      // Send message to wallet bridge
      activeConnection.send(JSON.stringify(requestMessage));

      // Set timeout for the request
      setTimeout(() => {
        if (this.pendingRequests.has(id)) {
          this.pendingRequests.delete(id);
          reject(new WalletBridgeTimeoutError());
        }
      }, REQUEST_TIMEOUT_MS);
    });
  }

  /** Check if the WebSocket connection is active */
  public isConnected(): boolean {
    const activeConnection = this.connectionManager.getActiveConnection();
    return activeConnection ? activeConnection.readyState === activeConnection.OPEN : false;
  }

  /** Verify the client can handle requests */
  public async isClientReady(): Promise<boolean> {
    if (!this.isConnected()) {
      return false;
    }

    try {
      // Send a ping to verify the client can handle requests
      const pingResponse = await this.sendToWalletBridge({
        method: ROTKI_RPC_METHODS.PING,
        params: [],
      });

      return pingResponse === ROTKI_RPC_RESPONSES.PONG;
    }
    catch (error) {
      // If the request fails due to timeout or connection issues, client is not ready
      this.logger.debug('Client readiness check failed:', error);
      return false;
    }
  }

  /** Send a notification to the wallet bridge */
  public sendNotification(message: WalletBridgeNotification): void {
    const connection = this.connectionManager.getActiveConnection();

    if (!connection) {
      this.logger.warn('Cannot send notification: No active bridge connection');
      return;
    }

    // Check connection state
    if (connection.readyState !== connection.OPEN) {
      this.logger.warn(`Cannot send notification: Connection state is ${connection.readyState} (not OPEN)`);
      return;
    }

    try {
      connection.send(JSON.stringify(message));
      this.logger.info(`Notification sent to wallet bridge connection ${this.connectionManager.getActiveConnectionId()}: ${message.type}`);
    }
    catch (error) {
      this.logger.error('Failed to send notification to wallet bridge:', error);
      throw error; // Re-throw so caller can handle it
    }
  }

  /** Check if the server is listening */
  public isListening(): boolean {
    return !!this.wsServer;
  }

  /** Tear down connection state, leaving the server itself alone */
  private teardown(): void {
    this.clearIdleTimer();

    const activeConnection = this.connectionManager.getActiveConnection();
    if (activeConnection) {
      activeConnection.close();
    }

    // Clear all connection mappings
    this.connectionManager.clearAll();

    // Reject all pending requests
    this.pendingRequests.forEach(({ reject }) => {
      reject(new Error('Wallet bridge disconnected'));
    });
    this.pendingRequests.clear();
  }

  /** Disconnect all connections and stop the server */
  public disconnect(): void {
    this.teardown();

    if (this.wsServer) {
      this.wsServer.close();
      this.wsServer = undefined;
    }
  }

  /**
   * Stop the server and wait for it to release its handle.
   *
   * Used on quit, where `disconnect()` is not enough: `close()` only stops new
   * connections and resolves once the existing ones end, so a socket whose peer
   * never answers keeps the handle, and with it the process, alive.
   */
  public async stop(): Promise<void> {
    const server = this.wsServer;

    // Terminate rather than close, which would wait on a peer that may never reply.
    for (const client of server?.clients ?? [])
      client.terminate();

    this.teardown();
    this.wsServer = undefined;

    if (!server)
      return;

    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        this.logger.warn('Timed out waiting for the wallet bridge server to close');
        resolve();
      }, SERVER_CLOSE_TIMEOUT_MS);

      server.close(() => {
        clearTimeout(timer);
        resolve();
      });
    });
  }

  public setIpcCallbacks(callbacks: WalletBridgeIpcCallbacks): void {
    this.connectionManager.setIpcCallbacks(callbacks);
    this.messageHandler.setIpcCallbacks(callbacks);
  }

  private cancelPendingRequestsForConnection(connectionId: number): void {
    const requestsToCancel: string[] = [];

    for (const [requestId, requestInfo] of this.pendingRequests) {
      if (requestInfo.connectionId === connectionId) {
        requestsToCancel.push(requestId);
        requestInfo.reject(new Error(`Connection ${connectionId} was closed`));
      }
    }

    for (const requestId of requestsToCancel) {
      this.pendingRequests.delete(requestId);
    }

    if (requestsToCancel.length > 0) {
      this.logger.info(`Cancelled ${requestsToCancel.length} pending requests for connection ${connectionId}`);
    }
  }
}
