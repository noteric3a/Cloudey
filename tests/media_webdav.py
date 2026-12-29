"""Round-trip local media fixtures through the CloudDrive WebDAV endpoint."""
import argparse
from pathlib import Path
import secrets
from webdav_smoke import Credentials, WebDav, digest

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Private CloudDrive HTTPS URL")
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--ca-file", type=Path, required=True)
    parser.add_argument("--folder-record", type=Path, required=True)
    parser.add_argument("fixtures", nargs="+", type=Path)
    args = parser.parse_args()
    owner = Credentials.read(args.credentials)
    dav = WebDav(args.url, str(args.ca_file), 90)
    folder = "media-smoke-" + secrets.token_hex(8)
    destination = dav.path("files", owner, folder)
    dav.send("MKCOL", destination, owner, (201,))
    with args.folder_record.open("x") as holder:
        holder.write(folder + "\n")
    for fixture in args.fixtures:
        data = fixture.read_bytes()
        if not (0 < len(data) <= 64 * 1024**2):
            raise ValueError("Use a media test fixture of up to 64 MiB.")
        target = dav.path("files", owner, folder, fixture.name)
        dav.send("PUT", target, owner, (201,), body=data, headers={"If-None-Match":"*"})
        dav.checksum(target, owner, len(data), digest(data))
        if fixture.suffix.lower() == ".mp4":
            with dav.request("GET", target, owner, (206,), headers={"Range":"bytes=0-4095"}) as response:
                assert response.read() == data[:4096]
        print(f"{fixture.name}: {len(data):,} original bytes verified", flush=True)
    print("Retained approved synthetic fixtures in", folder)

if __name__ == "__main__":
    main()
