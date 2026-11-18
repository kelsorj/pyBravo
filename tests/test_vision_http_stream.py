"""The HTTP relay removes transport framing without changing multipart bytes."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from pybravo.web.vision_relay import open_http_stream


@asynccontextmanager
async def upstream(response, *, fragment=65536, keep_open=False):
    closed = asyncio.Event()
    writers = set()
    tasks = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        writers.add(writer)
        try:
            await reader.readuntil(b"\r\n\r\n")
            for start in range(0, len(response), fragment):
                writer.write(response[start:start + fragment])
                await writer.drain()
                await asyncio.sleep(0)
            if keep_open:
                await reader.read()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            writers.discard(writer)
            tasks.discard(task)
            closed.set()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/stream", closed
    finally:
        server.close()
        await server.wait_closed()
        for writer in tuple(writers):
            writer.close()
        if tasks:
            await asyncio.gather(*tuple(tasks), return_exceptions=True)


def response(body, headers=b"Transfer-Encoding: chunked\r\n"):
    return (b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\n"
            + headers + b"\r\n" + body)


async def collect(body):
    return b"".join([part async for part in body])


@pytest.mark.parametrize("fragment", [1, 7, 65536])
async def test_chunked_stream_preserves_multipart_exactly_across_arbitrary_tcp_boundaries(fragment):
    jpeg = b"\xff\xd8image\r\n4c27\r\ndata\xff\xd9"
    picture = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n"
    payload = picture + picture + b"--frame--\r\n"
    pieces = [payload[:1], payload[1:13], payload[13:55], payload[55:]]
    encoded = b"".join(f"{len(piece):X};camera=back\r\n".encode() + piece + b"\r\n" for piece in pieces)
    encoded += b"0\r\nX-Camera-Frames: 2\r\n\r\n"
    async with upstream(response(encoded), fragment=fragment, keep_open=True) as (url, closed):
        content_type, body = await open_http_stream(url)
        assert content_type == "multipart/x-mixed-replace; boundary=frame"
        assert await asyncio.wait_for(collect(body), 2) == payload
        await asyncio.wait_for(closed.wait(), 1)


async def test_content_length_stops_at_declared_end_even_when_socket_stays_open():
    async with upstream(response(b"abcEXTRA", b"Content-Length: 3\r\n"), keep_open=True) as (url, closed):
        _, body = await open_http_stream(url)
        assert await asyncio.wait_for(collect(body), 1) == b"abc"
        await asyncio.wait_for(closed.wait(), 1)


async def test_close_delimited_stream_ends_normally_at_eof():
    async with upstream(response(b"--frame\r\nbytes", headers=b""), fragment=2) as (url, _):
        _, body = await open_http_stream(url)
        assert await collect(body) == b"--frame\r\nbytes"


async def test_large_chunk_is_yielded_in_bounded_pieces_without_buffering_whole_frame():
    payload = b"x" * 180000
    encoded = f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\r\n"
    async with upstream(response(encoded)) as (url, _):
        _, body = await open_http_stream(url)
        pieces = [piece async for piece in body]
    assert b"".join(pieces) == payload
    assert all(0 < len(piece) <= 65536 for piece in pieces)


@pytest.mark.parametrize("encoded", [
    b"wrong\r\n",
    b"+3\r\nabc\r\n0\r\n\r\n",
    b"3",
    b"3\r\nab",
    b"3\r\nabc",
    b"3\r\nabcXX",
    b"3\r\nabc\r\n",  # A chunked response needs its terminal zero chunk.
    b"0\r\nX-Note: missing terminator\r\n",
    b"0\r\ninvalid-trailer\r\n\r\n",
    b"1" * 9000 + b"\r\n",
    b"100000000\r\nsmall",  # No allocation based on the announced size.
    b"0\r\n" + (b"X-Large: " + b"a" * 7900 + b"\r\n") * 9 + b"\r\n",
])
async def test_malformed_or_truncated_chunk_framing_is_an_error(encoded):
    async with upstream(response(encoded)) as (url, _):
        _, body = await open_http_stream(url)
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(collect(body), 1)


async def test_truncated_content_length_is_an_error():
    async with upstream(response(b"abc", b"Content-Length: 5\r\n")) as (url, _):
        _, body = await open_http_stream(url)
        with pytest.raises(ConnectionError, match="Content-Length"):
            await collect(body)


@pytest.mark.parametrize("headers", [
    b"Transfer-Encoding: gzip, chunked\r\n",
    b"Transfer-Encoding: chunked\r\nContent-Length: 3\r\n",
    b"Content-Length: -1\r\n",
    b"Content-Length: 2\r\nContent-Length: 3\r\n",
    b"Content-Encoding: gzip\r\n",
    b"Bad header without colon\r\n",
    b"X-Huge: " + b"x" * 9000 + b"\r\n",
    (b"X-Large: " + b"x" * 7900 + b"\r\n") * 9,
])
async def test_unsupported_or_ambiguous_response_framing_closes_connection(headers):
    async with upstream(response(b"", headers), keep_open=True) as (url, closed):
        with pytest.raises(ConnectionError):
            await open_http_stream(url)
        await asyncio.wait_for(closed.wait(), 1)


async def test_cancelling_a_stalled_chunk_stream_closes_upstream():
    async with upstream(response(b"10\r\na"), keep_open=True) as (url, closed):
        _, body = await open_http_stream(url)
        assert await anext(body) == b"a"
        waiting = asyncio.create_task(anext(body))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await asyncio.wait_for(closed.wait(), 1)


async def test_header_timeout_closes_upstream():
    async with upstream(b"", keep_open=True) as (url, closed):
        with pytest.raises(TimeoutError):
            await open_http_stream(url, timeout_s=0.03)
        await asyncio.wait_for(closed.wait(), 1)
