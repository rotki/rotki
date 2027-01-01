"""The asyncio serving path of the rotki API (phase 4 of the gevent removal
migration, docs/designs/gevent_to_asyncio.md).

One uvicorn server on one port serves both the unchanged Flask REST app --
through a2wsgi's WSGI bridge, which dispatches each request to a worker (a
greenlet-backed "thread" while monkeypatching is active, a real thread after
the flip) -- and a native websocket route at ``/ws``, matching the layout of
the gevent server so the frontend needs no changes.

Websocket subscribers are represented by AsgiWebsocketSubscriber, which
duck-types the small surface of geventwebsocket's WebSocket that RotkiNotifier
uses (``closed`` and ``send()``): broadcasting code enqueues messages onto a
per-client asyncio queue via ``loop.call_soon_threadsafe`` and a per-connection
sender coroutine drains it, so the notifier itself works unchanged in both
serving modes.
"""
import asyncio
import logging
import re
from contextlib import suppress
from http.cookies import SimpleCookie
from typing import TYPE_CHECKING, Final, cast

from a2wsgi import WSGIMiddleware

from rotkehlchen.api.session_token import SESSION_COOKIE_NAME, read_session_token
from rotkehlchen.api.websockets.notifier import WebsocketFrame
from rotkehlchen.api.websockets.typedefs import WebsocketSendError
from rotkehlchen.logging import RotkehlchenLogsAdapter

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from a2wsgi.asgi_typing import ASGIApp, Receive, Scope, Send
    from flask import Flask

    from rotkehlchen.api.rest import RestAPI
    from rotkehlchen.api.session_token import SessionClaims
    from rotkehlchen.api.websockets.notifier import RotkiNotifier

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Concurrent WSGI dispatches of the bridge -- a hard cap since the flip to real
# threads: requests beyond it queue FIFO in the executor, so once the pool is
# saturated by slow synchronous endpoints even /ping waits. Workers blocked on
# DB or remote IO have released the GIL, so a generous pool is cheap and moves
# that cliff far out; uvicorn's limit_concurrency (see api/server.py) makes
# hitting it fail fast with 503s instead of queueing unboundedly. The liveness
# endpoints have a lane of their own so that they cannot starve, see below.
WSGI_BRIDGE_WORKERS = 64

# Workers of the liveness lane: a second bridge, with its own executor, serving
# only the endpoints the frontend and health checks poll to tell whether the
# backend is alive and to collect the outcome of async tasks. They are all quick
# in-memory reads, so a small pool keeps them answering while slow synchronous
# requests hold every worker of the main pool.
LIVENESS_LANE_WORKERS: Final = 4
# /tasks/trigger and /tasks/scheduler are not polled and stay on the main pool
LIVENESS_LANE_PATHS: Final = re.compile(r'/api/1/(?:ping|messages|tasks(?:/\d+)?)')

# Cap on a client's pending-message queue. Since send() became an enqueue,
# producers never block, so a client that stops reading (frozen renderer,
# suspended laptop, zero-window TCP peer) would otherwise accumulate messages
# unboundedly and invisibly. On overflow the client is disconnected instead:
# the frontend reconnects within seconds and polls /messages while it is
# disconnected, which is strictly better than silent unbounded lag.
WS_QUEUE_MAXSIZE = 4096

# Close codes. 1013 (try again later) asks the frontend to reconnect, which a lagging
# client should; 1008 (policy violation) is for a connection whose session died under
# it, where a reconnect is expected to be refused at the handshake.
WS_CLOSE_TRY_AGAIN_LATER: Final = 1013
WS_CLOSE_POLICY_VIOLATION: Final = 1008


class AsgiWebsocketSubscriber:
    """A websocket client of the asyncio server, as seen by RotkiNotifier.

    Duck-types the parts of geventwebsocket's WebSocket that the notifier
    touches: a ``closed`` attribute and a ``send()`` that may be called from
    any greenlet/thread and raises on a dead client.

    ``username``/``sid`` are the credential the handshake was accepted under, kept so
    the connection can be dropped when that session stops being the live one. Both are
    None when the cookie gate is off (Electron/dev), where there is nothing to revoke.
    """

    def __init__(
            self,
            loop: asyncio.AbstractEventLoop,
            username: str | None = None,
            sid: str | None = None,
    ) -> None:
        self.loop = loop
        self.username = username
        self.sid = sid
        self.queue: asyncio.Queue[WebsocketFrame] = asyncio.Queue(maxsize=WS_QUEUE_MAXSIZE)
        self.closed = False
        # closed because the session it was accepted under ended, see take_undelivered
        self.revoked = False
        self.close_code: int | None = None
        # set by _serve_websocket; invoked on the event-loop thread with a close code,
        # to tear this connection down
        self.close_callback: Callable[[int], None] | None = None
        # messages that found the queue full, retained so teardown hands them to
        # the notifier along with the queued ones instead of losing them
        self._overflowed: list[WebsocketFrame] = []
        self.in_flight: WebsocketFrame | None = None

    def enqueue(self, message: WebsocketFrame) -> None:
        """Put a message on the queue. Must run on the event-loop thread.

        On overflow the client has not consumed WS_QUEUE_MAXSIZE messages: mark
        it closed -- broadcasts skip and remove closed subscribers, with their
        failure callbacks routing error messages to the polling fallback -- and
        let the overflow callback disconnect it so the frontend reconnects. The
        overflowing message is retained for drain_pending, so an error-class one
        still reaches the polling fallback through the teardown requeue.
        """
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            self._overflowed.append(message)
            self.close_code = WS_CLOSE_TRY_AGAIN_LATER
            self.closed = True
            if self.close_callback is not None:
                self.close_callback(WS_CLOSE_TRY_AGAIN_LATER)

    def disconnect(self, code: int = WS_CLOSE_POLICY_VIOLATION) -> None:
        """Tear this connection down. May be called from any thread.

        Marking it closed first stops broadcasts from reaching it even before the
        event loop gets to the close, so a revoked client sees nothing more from the
        moment the caller returns.
        """
        self.revoked = code == WS_CLOSE_POLICY_VIOLATION
        self.close_code = code
        self.closed = True
        if self.close_callback is None:
            return
        with suppress(RuntimeError):  # the event loop is closed (server shutdown)
            self.loop.call_soon_threadsafe(self.close_callback, code)

    def send(self, message: WebsocketFrame) -> None:
        """Enqueue a message for delivery by the connection's sender coroutine.

        May raise WebsocketSendError if the client is gone or the server's
        event loop has shut down.
        """
        if self.closed:
            raise WebsocketSendError('Websocket subscriber is closed')
        try:
            self.loop.call_soon_threadsafe(self.enqueue, message)
        except RuntimeError as e:  # the event loop is closed (server shutdown)
            self.closed = True
            raise WebsocketSendError(str(e)) from e

    def drain_pending(self) -> list[WebsocketFrame]:
        """Return and clear the messages still queued plus the ones dropped on
        queue overflow (queued first: the overflowed ones are newer). To be
        called on the event-loop thread during connection teardown, after closed
        is set, so undelivered messages can be given back to the notifier."""
        pending = []
        if self.in_flight is not None:
            pending.append(self.in_flight)
            self.in_flight = None
        while True:
            try:
                pending.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                pending.extend(self._overflowed)
                self._overflowed.clear()
                return pending

    def take_undelivered(self) -> list[WebsocketFrame]:
        """Drain the messages this client never received, for the notifier to hold.

        A connection revoked because its session ended gives nothing back: its messages
        belong to that session, and logout clears what is held before the revoked socket
        finishes tearing down, so handing them back would show them to the next session.
        """
        pending = self.drain_pending()
        if self.revoked:
            log.debug('Dropping %d undelivered messages of a revoked websocket', len(pending))
            return []
        return pending


async def _serve_websocket(
        notifier: RotkiNotifier,
        receive: Receive,
        send: Send,
        claims: SessionClaims | None = None,
        is_session_active: Callable[[SessionClaims], bool] | None = None,
) -> None:
    """Serve one websocket connection: subscribe it to the notifier, drain its
    queue into the socket and echo back any client messages (parity with the
    gevent websocket app)"""
    message = await receive()
    if message['type'] != 'websocket.connect':
        return

    loop = asyncio.get_running_loop()
    subscriber = AsgiWebsocketSubscriber(
        loop=loop,
        username=claims.username if claims is not None else None,
        sid=claims.sid if claims is not None else None,
    )
    sender_task: asyncio.Task[None] | None = None
    close_task: asyncio.Task[None] | None = None
    accepted = False
    closing = False
    pending_close_code: int | None = None

    async def drain_queue() -> None:
        while True:
            subscriber.in_flight = await subscriber.queue.get()
            try:
                await send({'type': 'websocket.send', 'text': subscriber.in_flight.text})
            except OSError as e:
                # The transport may fail before receive() reports the disconnect.
                subscriber.closed = True
                log.debug('Websocket send failed: %s', e)
                return
            subscriber.in_flight = None

    async def close_connection(code: int) -> None:
        nonlocal closing
        if closing:
            return
        closing = True
        if sender_task is not None:
            sender_task.cancel()
            with suppress(BaseException):  # swallow CancelledError and any send failure
                await sender_task
        with suppress(Exception):  # the client may be gone already
            await send({'type': 'websocket.close', 'code': code})

    def on_close_requested(code: int) -> None:  # runs on the event-loop thread
        nonlocal close_task, pending_close_code
        if closing or close_task is not None:
            return
        if code == WS_CLOSE_TRY_AGAIN_LATER:
            log.warning('Disconnecting a websocket client that stopped consuming messages')
        if not accepted:
            if pending_close_code is None:
                pending_close_code = code
            return
        close_task = loop.create_task(close_connection(code))

    subscriber.close_callback = on_close_requested
    # Subscribe before accepting the handshake so broadcasts and session revocations
    # cannot race with the client receiving 101 Switching Protocols.
    notifier.subscribe(subscriber)
    try:
        # Re-check after subscribing so a session revoked between the handshake gate
        # and subscribe() cannot slip through with a live subscription.
        if claims is not None and is_session_active is not None and not is_session_active(claims):
            subscriber.revoked = True
            subscriber.closed = True
            with suppress(Exception):
                await send({'type': 'websocket.close'})
            return

        if subscriber.closed:
            with suppress(Exception):
                await send({'type': 'websocket.close'})
            return

        await send({'type': 'websocket.accept'})
        accepted = True
        if pending_close_code is not None or subscriber.closed:
            close_code = pending_close_code or subscriber.close_code or WS_CLOSE_POLICY_VIOLATION
            await close_connection(close_code)
            return

        sender_task = asyncio.create_task(drain_queue())
        while True:
            message = await receive()
            if message['type'] == 'websocket.disconnect':
                break
            if isinstance(text := message.get('text'), str):
                subscriber.enqueue(WebsocketFrame(text, generation=None))
    finally:
        subscriber.closed = True
        notifier.unsubscribe(subscriber)
        if close_task is not None:
            with suppress(BaseException):
                await close_task
        closing = True
        if sender_task is not None:
            sender_task.cancel()
            with suppress(BaseException):  # swallow CancelledError and any send failure
                await sender_task
        # A session change during sender cancellation cannot reach an unsubscribed socket.
        pending = subscriber.take_undelivered()
        if pending and (claims is None or is_session_active is None or is_session_active(claims)):
            notifier.requeue_undelivered(pending)


async def _handle_lifespan(receive: Receive, send: Send) -> None:
    while True:
        message = await receive()
        if message['type'] == 'lifespan.startup':
            await send({'type': 'lifespan.startup.complete'})
        elif message['type'] == 'lifespan.shutdown':
            await send({'type': 'lifespan.shutdown.complete'})
            return


def _check_ws_session(rest_api: RestAPI, scope: Scope) -> tuple[bool, SessionClaims | None]:
    """Docker session-cookie gate for the /ws handshake (the ASGI equivalent of the
    Flask before_request gate, which does not see websocket upgrades). Inert without a
    key; otherwise the same-origin `rotki_session` cookie rides the handshake and must
    carry the user's active `sid` (a newer login kicks it — #3156). Rejected here
    *before* accept, so an unauthenticated client never completes the handshake.

    Returns whether the handshake may proceed together with the claims it was accepted
    under, which the connection keeps so a later revocation can drop it: this gate runs
    once, and nothing re-reads the cookie for the life of the socket."""
    if rest_api.session_key is None:
        return True, None  # feature off (Electron/dev)
    if rest_api.session_store is None:
        return False, None
    raw_cookie = _scope_header(scope, b'cookie') or ''
    morsel = SimpleCookie(raw_cookie).get(SESSION_COOKIE_NAME)
    claims = read_session_token(rest_api.session_key, morsel.value if morsel is not None else '')
    if claims is None or not rest_api.session_store.is_active(claims.username, claims.sid):
        return False, None
    return True, claims


def _scope_header(scope: Scope, header_name: bytes) -> str | None:
    """The first value of a header in an ASGI scope, or None when it is absent."""
    # ASGI scope headers are an iterable of (name, value) byte pairs; the Scope union
    # types `.get` as `object`, so narrow it for the loop below.
    headers = cast('Iterable[tuple[bytes, bytes]]', scope.get('headers', []))
    for name, value in headers:
        if name == header_name:
            return value.decode('latin-1')
    return None


def create_asgi_app(
        flask_app: Flask,
        rotki_notifier: RotkiNotifier,
        rest_api: RestAPI,
        admits_websocket: Callable[[str | None, str | None], bool],
) -> ASGIApp:
    """Compose the rotki ASGI app: /ws and /ws/ go to the native websocket handler,
    everything else to the Flask REST app through a WSGI bridge. The liveness
    endpoints (LIVENESS_LANE_PATHS) get a bridge of their own, the rest share
    the main one."""
    wsgi_app = WSGIMiddleware(
        flask_app,  # type: ignore[arg-type]  # Flask is a WSGI callable, mypy can't see it
        workers=WSGI_BRIDGE_WORKERS,
    )
    liveness_wsgi_app = WSGIMiddleware(
        flask_app,  # type: ignore[arg-type]  # Flask is a WSGI callable, mypy can't see it
        workers=LIVENESS_LANE_WORKERS,
    )

    async def rotki_asgi_app(
            scope: Scope,
            receive: Receive,
            send: Send,
    ) -> None:
        if scope['type'] == 'lifespan':
            await _handle_lifespan(receive=receive, send=send)
        elif scope['type'] == 'websocket':
            if scope['path'] not in {'/ws', '/ws/'}:
                await send({'type': 'websocket.close'})  # reject the handshake
                return
            if not admits_websocket(
                _scope_header(scope, b'host'),
                _scope_header(scope, b'origin'),
            ):
                await send({'type': 'websocket.close'})  # reject the handshake
                return
            allowed, claims = _check_ws_session(rest_api, scope)
            if not allowed:
                await send({'type': 'websocket.close'})  # reject the handshake
                return
            await _serve_websocket(
                notifier=rotki_notifier,
                receive=receive,
                send=send,
                claims=claims,
                is_session_active=(
                    (
                        lambda current: (
                            rest_api.session_store is not None and
                            rest_api.session_store.is_active(current.username, current.sid)
                        )
                    )
                    if claims is not None else None
                ),
            )
        elif LIVENESS_LANE_PATHS.fullmatch(scope['path']) is not None:
            await liveness_wsgi_app(scope, receive, send)
        else:
            await wsgi_app(scope, receive, send)

    return rotki_asgi_app
