#!/usr/bin/env python3
"""Fault-injection relay for the Nostur send path.

Speaks just enough NIP-01 to accept a client, acknowledge or ignore EVENTs, and
drop the socket on demand. Standard library only.

    python3 Tools/fault-relay.py --mode accept
    python3 Tools/fault-relay.py --mode silent
    python3 Tools/fault-relay.py --mode reject
    python3 Tools/fault-relay.py --mode drop-after --drop-after 2
    python3 Tools/fault-relay.py --mode drop-on-connect

Point the client at ws://127.0.0.1:7777.

Modes:
    accept           OK true for every EVENT
    reject           OK false for every EVENT
    silent           never answer an EVENT (exercises the 10s OK timeout)
    drop-after N     close the socket after N EVENTs (exercises queue preservation)
    drop-once        close after the first EVENT, then accept everything
    drop-on-connect  close immediately after the handshake
"""

import argparse
import asyncio
import base64
import hashlib
import json
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def log(*parts):
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


async def handshake(reader, writer):
    request = await reader.readuntil(b"\r\n\r\n")
    headers = {}
    for line in request.decode("latin-1").split("\r\n")[1:]:
        if ": " in line:
            name, value = line.split(": ", 1)
            headers[name.lower()] = value
    key = headers.get("sec-websocket-key")
    if not key:
        return False
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    writer.write(
        (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode()
    )
    await writer.drain()
    return True


async def read_frame(reader):
    first, second = await reader.readexactly(2)
    opcode = first & 0x0F
    masked = second & 0x80
    length = second & 0x7F
    if length == 126:
        length = int.from_bytes(await reader.readexactly(2), "big")
    elif length == 127:
        length = int.from_bytes(await reader.readexactly(8), "big")
    mask = await reader.readexactly(4) if masked else b"\x00\x00\x00\x00"
    payload = bytearray(await reader.readexactly(length))
    if masked:
        for i in range(length):
            payload[i] ^= mask[i % 4]
    return opcode, bytes(payload)


def frame(text):
    data = text.encode()
    size = len(data)
    if size < 126:
        return bytes([0x81, size]) + data
    if size < 65536:
        return bytes([0x81, 126]) + size.to_bytes(2, "big") + data
    return bytes([0x81, 127]) + size.to_bytes(8, "big") + data


async def send(writer, message):
    log("->", json.dumps(message)[:140])
    writer.write(frame(json.dumps(message)))
    await writer.drain()


STORED = []
DROPPED_ONCE = False


def matches(event, filt):
    if "ids" in filt and event.get("id") not in filt["ids"]:
        return False
    if "authors" in filt and event.get("pubkey") not in filt["authors"]:
        return False
    if "kinds" in filt and event.get("kind") not in filt["kinds"]:
        return False
    return True


async def handle(reader, writer, args):
    global DROPPED_ONCE
    peer = writer.get_extra_info("peername")
    try:
        if not await handshake(reader, writer):
            writer.close()
            return
        log("connected", peer)
        if args.mode == "drop-on-connect":
            log("drop-on-connect: closing")
            writer.close()
            return

        events = 0
        while True:
            opcode, payload = await read_frame(reader)
            if opcode == 0x8:
                log("client closed")
                return
            if opcode == 0x9:
                writer.write(bytes([0x8A, len(payload)]) + payload)
                await writer.drain()
                continue
            if opcode != 0x1:
                continue

            message = json.loads(payload)
            kind = message[0]

            if kind == "EVENT":
                event = message[1]
                event_id = event.get("id", "")
                events += 1
                log(f"EVENT {event_id[:12]} kind={event.get('kind')} (#{events})")
                if args.mode == "silent":
                    pass
                elif args.mode == "reject":
                    await send(writer, ["OK", event_id, False, "blocked: fault injection"])
                elif args.mode == "drop-after" and events >= args.drop_after:
                    log(f"drop-after: closing after {events} EVENT(s)")
                    writer.close()
                    return
                elif args.mode == "drop-once" and not DROPPED_ONCE:
                    DROPPED_ONCE = True
                    log("drop-once: closing, next connection accepts")
                    writer.close()
                    return
                else:
                    STORED.append(event)
                    await send(writer, ["OK", event_id, True, ""])

            elif kind == "REQ":
                subid = message[1]
                filters = message[2:]
                hits = [ev for ev in STORED if any(matches(ev, f) for f in filters)]
                log(f"REQ {subid} -> {len(hits)} stored")
                for ev in hits:
                    writer.write(frame(json.dumps(["EVENT", subid, ev])))
                writer.write(frame(json.dumps(["EOSE", subid])))
                await writer.drain()

            elif kind == "CLOSE":
                log(f"CLOSE {message[1]}")

            elif kind == "AUTH":
                event_id = message[1].get("id", "")
                await send(writer, ["OK", event_id, True, ""])

    except (asyncio.IncompleteReadError, ConnectionResetError):
        log("connection dropped")
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode",
        default="accept",
        choices=["accept", "reject", "silent", "drop-after", "drop-once", "drop-on-connect"],
    )
    parser.add_argument("--drop-after", type=int, default=1)
    parser.add_argument("--port", type=int, default=7777)
    args = parser.parse_args()

    server = await asyncio.start_server(
        lambda r, w: handle(r, w, args), "127.0.0.1", args.port
    )
    log(f"fault relay on ws://127.0.0.1:{args.port} mode={args.mode}")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
