"""Published file pins for the offline validation corpus."""

import argparse
import hashlib
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

from examples.agicam_wheat import PUBLISHED_FILES

from .jarvis import DOWNLOAD_URL, PREVIOUS_RELEASE, PUBLISHED_RELEASE, PUBLISHER_MD5


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    sha256: str
    publisher_md5: str
    size_bytes: int


SPRING = Source(PUBLISHED_FILES["spring"].name, PUBLISHED_FILES["spring"].url,
                "297e2733b09fcc93f6ed7e25ae59cb7c513e995f50d38b2b243772bc60e92950",
                PUBLISHED_FILES["spring"].md5, 1_637_761)
WINTER = Source(PUBLISHED_FILES["winter"].name, PUBLISHED_FILES["winter"].url,
                "7ce89fae339ff1f1f351f21c8d376c78862d5e9451256b9749d9f776defed0ef",
                PUBLISHED_FILES["winter"].md5, 1_453_154)
JARVIS = Source("jarvis-dft-2d.zip", DOWNLOAD_URL, PUBLISHED_RELEASE.sha256, PUBLISHER_MD5, 8_394_653)
JARVIS_PREVIOUS = Source("jarvis-dft-2d-v7.zip", "https://ndownloader.figshare.com/files/26808917",
                         PREVIOUS_RELEASE.sha256, "3942cbd7c58a99c7e158e909e7b6fb6d", 8_202_761)


def verify_bytes(raw: bytes, source: Source) -> None:
    if (len(raw) != source.size_bytes or hashlib.sha256(raw).hexdigest() != source.sha256
            or hashlib.md5(raw, usedforsecurity=False).hexdigest() != source.publisher_md5):
        raise ValueError(f"{source.name}: file size or digest does not match the pinned source")


def checked_path(directory: Path, source: Source) -> Path:
    path = directory / source.name
    if path.stat().st_size != source.size_bytes:
        raise ValueError(f"{source.name}: file size does not match the pinned source")
    verify_bytes(path.read_bytes(), source)
    return path


def fetch(directory: Path, *, include_jarvis_previous: bool = False) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    sources = (SPRING, WINTER, JARVIS)
    if include_jarvis_previous:
        sources += (JARVIS_PREVIOUS,)
    for source in sources:
        path = directory / source.name
        if path.exists():
            checked_path(directory, source)
        else:
            request = Request(source.url, headers={"User-Agent": "UCDE reproducibility pilot"})
            with urlopen(request, timeout=60) as response:
                raw = response.read(source.size_bytes + 1)
            verify_bytes(raw, source)
            with path.open("xb") as output:
                output.write(raw)
        print(f"Verified {source.name} ({source.size_bytes:,} bytes)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Download and verify pinned public dataset files.")
    parser.add_argument("--data-dir", type=Path, default=Path(".pilot-data"))
    parser.add_argument("--include-jarvis-previous", action="store_true",
                        help="include the prior JARVIS-DFT 2D release (v7)")
    args = parser.parse_args()
    try:
        fetch(args.data_dir, include_jarvis_previous=args.include_jarvis_previous)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
