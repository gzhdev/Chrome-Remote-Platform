"""Flow-controlled Uvicorn WebSocket protocol enforcing strict 1-frame pre-read backpressure."""

from __future__ import annotations

import asyncio
import ssl

from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol
from websockets.exceptions import PayloadTooBig, ProtocolError
from websockets.frames import CloseCode


class BoundedWebSocketProtocol(WebSocketProtocol):
    """WebSocket protocol that waits for queue capacity BEFORE reading the next message."""

    async def transfer_data(self) -> None:
        try:
            while True:
                if self.max_queue is not None:
                    while len(self.messages) >= max(1, self.max_queue):
                        self._put_message_waiter = self.loop.create_future()
                        try:
                            await asyncio.shield(self._put_message_waiter)
                        finally:
                            self._put_message_waiter = None

                message = await self.read_message()
                if message is None:
                    break

                self.messages.append(message)

                if self._pop_message_waiter is not None:
                    self._pop_message_waiter.set_result(None)
                    self._pop_message_waiter = None

        except asyncio.CancelledError as exc:
            self.transfer_data_exc = exc
            raise

        except ProtocolError as exc:
            self.transfer_data_exc = exc
            self.fail_connection(CloseCode.PROTOCOL_ERROR)

        except (ConnectionError, TimeoutError, EOFError, ssl.SSLError) as exc:
            self.transfer_data_exc = exc
            self.fail_connection(CloseCode.ABNORMAL_CLOSURE)

        except UnicodeDecodeError as exc:
            self.transfer_data_exc = exc
            self.fail_connection(CloseCode.INVALID_DATA)

        except PayloadTooBig as exc:
            self.transfer_data_exc = exc
            self.fail_connection(CloseCode.MESSAGE_TOO_BIG)

        except Exception as exc:
            self.logger.error("data transfer failed", exc_info=True)
            self.transfer_data_exc = exc
            self.fail_connection(CloseCode.INTERNAL_ERROR)
