#!/usr/bin/env python3
"""Record the live Android Bluetooth HCI snoop stream over adb to a .btsnoop file.

Needs "Bluetooth HCI snoop log" = Enabled on the phone and USB debugging.
The output is a normal btsnoop file (Wireshark opens it).
"""

import argparse
import socket
import subprocess
from datetime import datetime
from pathlib import Path

SNOOP_PORT = 8872
CHUNK = 65536


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=SNOOP_PORT, help="local port for adb forward")
    p.add_argument("--out", type=Path, default=Path("tools/probe/logs"), help="output directory")
    args = p.parse_args()

    subprocess.run(["adb", "forward", f"tcp:{args.port}", f"tcp:{SNOOP_PORT}"], check=True)
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"{datetime.now():%Y%m%d-%H%M%S}.btsnoop"

    total = 0
    with socket.create_connection(("127.0.0.1", args.port)) as sock, open(path, "wb") as fh:
        print(f"recording to {path}, Ctrl+C to stop")
        try:
            while True:
                data = sock.recv(CHUNK)
                if not data:
                    print("\nphone closed the stream")
                    break
                fh.write(data)
                fh.flush()
                total += len(data)
                print(f"\r{total} bytes", end="", flush=True)
        except KeyboardInterrupt:
            pass

    print(f"\nsaved {total} bytes to {path}")


if __name__ == "__main__":
    main()
