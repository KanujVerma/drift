import os
import sys

NETWORK_LOG = os.environ["DRIFT_VERIFY_NETWORK_LOG"]


def refuse_external_io(event: str, _arguments: tuple[object, ...]) -> None:
    if event in {
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyaddr",
        "socket.gethostbyname",
        "socket.sendto",
        "subprocess.Popen",
        "os.system",
        "os.posix_spawn",
    }:
        with open(NETWORK_LOG, "a", encoding="utf-8") as log:
            log.write(f"{event}\n")
        raise RuntimeError(f"offline verification blocked {event}")


sys.addaudithook(refuse_external_io)

with open(NETWORK_LOG, "a", encoding="utf-8") as log:
    log.write("ready\n")
