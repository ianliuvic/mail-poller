"""Run on Linux as a dedicated unprivileged user, outside the mail worker."""

import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time

from render_transport import (
    FORMATS,
    MAX_INPUT,
    MAX_WIRE,
    SPOOL,
    publish,
    readfile,
    receive,
)


def command(image, name):
    if not re.fullmatch("sha256:[0-9a-f]{64}", image):
        raise ValueError("image id")
    return [
        "/usr/bin/podman",
        "run",
        "--rm",
        "--name",
        name,
        "--pull=never",
        "--network=none",
        "--read-only",
        "--read-only-tmpfs=false",
        "--tmpfs=/tmp:rw,noexec,nodev,nosuid,size=384m,mode=1777",
        "--user=65532:65532",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=96",
        "--memory=1g",
        "--memory-swap=1g",
        "--cpus=1.5",
        "--ulimit=nofile=512:512",
        "--ulimit=core=0:0",
        "--ulimit=fsize=50331648:50331648",
        "--timeout=115",
        "--log-driver=none",
        "--http-proxy=false",
        "--no-hosts",
        "--unsetenv-all",
        "--env=HOME=/tmp",
        "--env=LANG=C.UTF-8",
        "--env=PATH=/usr/local/bin:/usr/bin:/bin",
        "--entrypoint=/usr/bin/python3",
        "-i",
        image,
        "-B",
        "/app/render_entry.py",
    ]


def job(data, image):
    kind, raw = data.split(b"\n", 1)
    if (
        not re.fullmatch(rb"[a-z]+:(?:[0-9]|[1-7][0-9]|80)", kind)
        or kind.decode("ascii").split(":")[0] not in FORMATS
        or not 0 < len(raw) <= MAX_INPUT
    ):
        raise ValueError("input")
    name = "mail-page-" + secrets.token_hex(12)
    # A socket pair bounds output without staging documents in the host filesystem.
    receiver, sender = socket.socketpair()
    with receiver, sender, tempfile.TemporaryFile(dir="/dev/shm") as src:
        src.write(data)
        src.seek(0)
        proc = subprocess.Popen(
            command(image, name), stdin=src, stdout=sender, stderr=subprocess.DEVNULL
        )
        sender.close()
        try:
            result = receive(receiver, MAX_WIRE, 125)
            if proc.wait(timeout=5) or not result:
                raise RuntimeError("renderer")
            return result
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            subprocess.run(
                ["/usr/bin/podman", "rm", "-f", "--ignore", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=True,
            )


def main(image):
    from render_transport import check_spool

    check_spool()
    if sys.platform != "linux" or not os.getuid():
        raise RuntimeError("rootless Linux required")
    command(image, "check")
    os.umask(0o077)
    while True:
        for path in SPOOL.iterdir():
            if not re.fullmatch(
                "[0-9a-f]{48}\\.(in|out|working|writing|sending)", path.name
            ):
                continue
            try:
                if time.time() - path.lstat().st_mtime > 150:
                    path.unlink()
                    continue
                if path.suffix != ".in":
                    continue
                working = path.with_suffix(".working")
                path.rename(working)
                try:
                    response = job(readfile(working, MAX_INPUT + 8), image)
                except (ValueError, RuntimeError, subprocess.SubprocessError, OSError):
                    response = b"{}"
                finally:
                    working.unlink(missing_ok=True)
                publish(
                    path.with_suffix(".sending"), path.with_suffix(".out"), response
                )
                del response
            except OSError:
                continue
        time.sleep(0.1)


if __name__ == "__main__":
    main(sys.argv[1])
