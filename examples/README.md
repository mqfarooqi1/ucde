# Evidence walkthrough

The runnable example prints citable packets from a fictional wheat trial and a synthetic nonpatient instrument-verification assay. It uses temporary databases and the public Python SDK. Run from the repository root after installing UCDE, or set the source path as shown.

```powershell
$env:PYTHONPATH = 'python'
python examples/evidence_walkthrough.py
```

```sh
PYTHONPATH=python python examples/evidence_walkthrough.py
```

In the wheat example, `known_at` recreates what was recorded at the archive cutoff, while `observed_before` limits when the underlying measurement may have been made. The archived packet points to the original observation at `csv-row:18`. A later correction moves the observation between field locations. Searching the old location today yields an empty packet. Searching the corrected location yields revision 2 with locator `correction:7`. The original measurement remains visible when reproducing the archived packet.

The query specifies trial, observation unit, environment and source collection, as well as subject, variable, method and scale. A visually estimated worksheet entry is outside those selectors. The two examples use separate files to illustrate independent access boundaries. Within a file, `context` selects records by domain metadata.

To adapt the example to a trial system, map stable trial and observation identifiers into `context`, preserve the original method and scale, and copy the source identifier and row reference into `source` and `locator`. Record a correction for the same upstream observation with `put(..., expected_revision=current_revision)`. Use new IDs for independent measurements that disagree. Review the benchmark's public-corpus plan for data licensing and reproducible imports. [MIAPPE metadata model](https://www.miappe.org/overview/), [BrAPI exchange specification](https://brapi.org/specification).

## Public AGIcam wheat walkthrough

The offline adapter uses six licensed records from a public wheat field dataset by default. This command retrieves a spring-wheat NDVI observation for variety 9 published on line 5 of the original CSV. It selects the observation by capture day and returns the dataset DOI, source URL, original locator and capture metadata. [Excerpt attribution and row mapping](data/agicam_attribution.md).

```powershell
$env:PYTHONPATH = 'python'
python examples/agicam_wheat.py --wheat spring --variety 9 --sensor AG13 --vi NDVI --through 2022-06-10
```

```sh
PYTHONPATH=python python examples/agicam_wheat.py --wheat spring --variety 9 --sensor AG13 --vi NDVI --through 2022-06-10
```

Pass `--spring-csv` or `--winter-csv` with an unchanged copy of the corresponding publisher file to use the original data. Pass both flags to include both files. The adapter verifies their published MD5 checksums and records a SHA-256 digest for each file. It reads local bytes and builds a temporary ledger for the requested selectors and cutoff. Use variety, sensor and VI filters to keep a first run small. [Spring CSV](https://zenodo.org/records/17970104/files/Spring_wheat_data.csv?download=1), [winter CSV](https://zenodo.org/records/17970104/files/Winter_wheat_data.csv?download=1).

The adapter stores one observation for the mean vegetation index per source line and retains the original capture hour as metadata. It uses the UTC midnight boundary as an internal key for the calendar day. This encoding supports day-level cutoffs without assigning an offset to the source's capture hour. The source provides acquisition dates. The example uses the ledger's local ingestion time for recording and omits it from the returned evidence packet. Plot-level heading and yield fields repeat across captures, so the adapter leaves them in the source CSV. The excerpt demonstrates field mapping, retrieval and provenance on published rows. Real-world ranking and historical correction behavior require separate validation. [Dataset and column definitions](https://zenodo.org/records/17970104).
