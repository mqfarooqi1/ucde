"""Import calculated OptB88-vdW band gaps from pinned JARVIS-DFT 2D releases."""

import hashlib
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from math import isfinite
from pathlib import Path

from ucde import Evidence

COLLECTION = 'jarvis-dft-2d'
DOWNLOAD_URL = 'https://ndownloader.figshare.com/files/38521268'
PUBLISHER_MD5 = 'd0ef2601c2d0459e2f2190a53e672c15'
PUBLISHED_AT = '2022-12-12T18:44:41Z'
PREVIOUS_PUBLISHED_AT = '2021-03-13T19:25:49Z'


@dataclass(frozen=True)
class JarvisRelease:
    version: int
    release_day: date
    member: str
    sha256: str
    allow_identical_duplicates: bool = False

    @property
    def doi(self) -> str:
        return f'10.6084/m9.figshare.6815705.v{self.version}'


PUBLISHED_RELEASE = JarvisRelease(
    version=8,
    release_day=date(2022, 12, 12),
    member='d2-12-12-2022.json',
    sha256='eb38d5d16c15e8b9afeef964a47dd6434d2770fc601c21eab35b354ac2b06914',
)
PREVIOUS_RELEASE = JarvisRelease(
    version=7,
    release_day=date(2021, 3, 13),
    member='d2-3-12-2021.json',
    sha256='991e755ca03d89eb2a4e25dcc40ffd97ea289823cb74dc2de4e52b8cfb839673',
    allow_identical_duplicates=True,
)


def required_text(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip() or value.casefold() == 'na':
        raise ValueError(f'{key} must be a nonempty string')
    return value


def read_jarvis(path: Path, *, release: JarvisRelease = PUBLISHED_RELEASE) -> list[Evidence]:
    """Return original JARVIS IDs and scalar evidence with release-day time semantics."""
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != release.sha256:
        raise ValueError(f'{path.name} does not match the pinned JARVIS-DFT release SHA-256')
    try:
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            rows = json.loads(archive.read(release.member))
        if not isinstance(rows, list):
            raise TypeError('expected a list of JARVIS-DFT records')
    except (zipfile.BadZipFile, KeyError, TypeError, ValueError) as error:
        raise ValueError(f'{path.name} cannot supply valid JSON for {release.member}') from error

    result = []
    seen: dict[str, dict] = {}
    for index, row in enumerate(rows, 1):
        try:
            if not isinstance(row, dict):
                raise TypeError('record must be an object')
            jid = required_text(row, 'jid')
            if not re.fullmatch(r'JVASP-[0-9]+', jid):
                raise ValueError(f'invalid JARVIS calculation ID {jid}')
            if jid in seen:
                # The v7 archive repeats one full source record. Compare every field.
                if release.allow_identical_duplicates and json.dumps(row, sort_keys=True) == json.dumps(
                    seen[jid], sort_keys=True
                ):
                    continue
                raise ValueError(f'duplicate JARVIS calculation ID {jid}')
            seen[jid] = row
            if row.get('func') != 'OptB88vdW':
                raise ValueError('record must declare the OptB88vdW functional')
            gap = row['optb88vdw_bandgap']
            if gap is None or isinstance(gap, str) and gap.strip().casefold() in {'', 'na', 'n/a', 'nan'}:
                continue
            if isinstance(gap, bool) or not isinstance(gap, (int, float)):
                raise TypeError('the OptB88-vdW band gap must be numeric')
            if not isfinite(gap):
                continue
            if gap < 0:
                raise ValueError('the OptB88-vdW band gap must be nonnegative')
            gap_text = f'{gap}.0' if isinstance(gap, int) else str(gap)
            formula = required_text(row, 'formula')
            spacegroup = required_text(row, 'spg_number')
            spacegroup_symbol = required_text(row, 'spg_symbol')
            crystal_system = required_text(row, 'crys')
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f'{release.member} record {index}: {error}') from error
        result.append(Evidence(
            id=jid,
            text=f'JARVIS-DFT 2D {formula} ({jid}). Calculated OptB88-vdW band gap {gap_text} eV. '
                 f'{crystal_system.capitalize()} crystal system, space group {spacegroup} ({spacegroup_symbol}).',
            subject=formula,
            variable='band gap',
            method='OptB88-vdW',
            scale='eV',
            observed_at=f'{release.release_day.isoformat()}T00:00:00Z',
            source=f'https://doi.org/{release.doi}',
            locator=jid,
            source_sha256=digest,
            context={
                'jid': jid,
                'spacegroup': spacegroup,
                'spacegroup_symbol': spacegroup_symbol,
                'crystal_system': crystal_system,
                'source_collection': COLLECTION,
                'source_release': f'figshare-v{release.version}',
                'published_doi': release.doi,
                'observation_time_encoding': 'dataset_release_day',
            },
        ))
    return result
