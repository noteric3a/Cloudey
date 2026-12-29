"""Local test bridge into the NAS's userspace Tailscale peer."""
import asyncio
import contextlib
import os

async def tunnel(reader, writer):
    command = (
        "/usr/bin/docker", "exec", "-i", os.environ.get("CLOUD_TAILSCALE_CONTAINER", "cloud-tailscale"),
        "tailscale", "nc", os.environ["CLOUD_TAILNET_HOST"], "9445",
    )
    peer = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def pump(source, target):
        try:
            while data := await source.read(256 * 1024):
                target.write(data)
                await target.drain()
        except (OSError, ConnectionError):
            pass

    tasks = [asyncio.create_task(pump(reader, peer.stdin)),
             asyncio.create_task(pump(peer.stdout, writer))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        peer.stdin.close()
        writer.close()
        try:
            await asyncio.wait_for(peer.wait(), 3)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                peer.terminate()
            await peer.wait()

async def serve():
    async with await asyncio.start_server(tunnel, "127.0.0.1", 19445) as server:
        print("CloudDrive test bridge on loopback 19445", flush=True)
        await server.serve_forever()

if __name__ == "__main__":
    asyncio.run(serve())
