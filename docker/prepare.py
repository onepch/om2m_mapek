"""Download, verify and configure Eclipse OM2M for the Docker image."""
import hashlib
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

ARCHIVE = "eclipse-om2m-v1-4-1.zip"
RELEASE = "https://download.eclipse.org/om2m/releases/1.4.1/" + ARCHIVE
ZIP_HASH = "6a598b120f7a4b62ac11997fd26331f29229eb853050fdf4912bf42d53e67bdf"


def verify(path, expected):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError(f"SHA-256 mismatch for {path.name}: {digest.hexdigest()}")
    print(f"Verified {path.name}")


def download(url, path):
    print(f"Downloading {url}", flush=True)
    with urlopen(url, timeout=90) as response, path.open("xb") as output:
        if not response.geturl().startswith("https://"):
            raise ValueError("Expected HTTPS")
        shutil.copyfileobj(response, output)


def configure(folder, role):
    mn = role == "mn-cse"
    settings = {
        "dbReset": "true",
        "cseType": "MN" if mn else "IN-CSE",
        "cseBaseName": "mn-name" if mn else "in-name",
        "cseBaseId": role,
        "cseBaseAddress": "127.0.0.1",
        "cseBaseContext": "/",
        "cseBaseProtocol.default": "http",
        "coap.port": "5684" if mn else "5683",
        "adminRequestingEntity": r"admin\:admin",
    }
    if mn:
        settings.update(remoteCseAddress="127.0.0.1", remoteCsePort="8080",
                        remoteCseId="in-cse", remoteCseName="in-name",
                        remoteCseContext="/", maxNrOfInstances="1000",
                        cseAuthentication="true")
    props = {"org.eclipse.om2m." + k: v for k, v in settings.items()}
    props["org.eclipse.equinox.http.jetty.http.port"] = "8282" if mn else "8080"
    ini = folder / "configuration/config.ini"
    lines = ini.read_text(encoding="latin1").splitlines()
    keep = [line for line in lines if line.partition("=")[0].strip() not in props]
    keep.extend(f"{key}={value}" for key, value in props.items())
    ini.write_text("\n".join(keep) + "\n", encoding="latin1")
    script = folder / "start.sh"
    script.write_bytes(script.read_bytes().replace(b"\r\n", b"\n"))


def install(source, dest):
    with TemporaryDirectory() as tmp:
        archive = source / ARCHIVE
        if not archive.exists():
            archive = Path(tmp) / ARCHIVE
            download(RELEASE, archive)
        verify(archive, ZIP_HASH)
        root = Path(tmp) / "release"
        with ZipFile(archive) as package:
            package.extractall(root)
        for role in ("in-cse", "mn-cse"):
            scripts = list(root.rglob(role + "/start.sh"))
            if len(scripts) != 1:
                raise ValueError(f"Expected one {role}/start.sh")
            folder = dest / role
            shutil.copytree(scripts[0].parent, folder)
            configure(folder, role)


if __name__ == "__main__":
    if sys.argv[1:] == ["om2m"]:
        install(Path(__file__).parent, Path("/opt/source"))
    else:
        sys.exit("Expected om2m")
