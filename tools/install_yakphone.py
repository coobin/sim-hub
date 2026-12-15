"""Install the pinned upstream YakPhone sender as a private Python package."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sys
import tarfile
from urllib.request import urlopen

REVISION = "e03d45d7d6c02a68369a6b572f7c9845497ac836"
DIGEST = "bc513942ae9b2f51037460cea91093d8d574c328cc9b1d93d032b47bd6567374"
URL = f"https://codeload.github.com/HaoQiUK/yakphone-push/tar.gz/{REVISION}"


def install(archive):
    if sha256(archive).hexdigest() != DIGEST:
        raise SystemExit("Unexpected YakPhone sender archive, refusing installation")
    target = Path(__file__).resolve().parents[1] / "_yakphone"
    target.mkdir(exist_ok=True)
    files = [
        "LICENSE",
        "python/send.py",
        "python/send_message.py",
        "python/apns_credentials.py",
        "python/apns_trust.py",
    ]
    with tarfile.open(fileobj=BytesIO(archive), mode="r:gz") as tar:
        for name in files:
            data = tar.extractfile(f"yakphone-push-{REVISION}/{name}").read()
            # The upstream examples are standalone scripts. Keep imports package-local.
            for module in (b"apns_credentials", b"apns_trust", b"send"):
                data = data.replace(
                    b"\nimport " + module + b"\n", b"\nfrom . import " + module + b"\n"
                )
            (target / Path(name).name).write_bytes(data)
    (target / "__init__.py").touch()


if __name__ == "__main__":
    if len(sys.argv) == 2:
        install(Path(sys.argv[1]).read_bytes())
    else:
        with urlopen(URL, timeout=40) as response:
            install(response.read(1024 * 1024))
