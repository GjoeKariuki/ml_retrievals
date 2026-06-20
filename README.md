# Pearl → ClearCanvas → Orthanc retrieval

This bundle has two stages.

## Files

- `01_build_pearl_manifest.py`
  - reads the source CSV
  - logs into `https://home.kpnmedpacs.com/api/auth/login/`
  - searches `/api/medrecords/`
  - strictly checks that `site_url` contains `pearl`
  - verifies patient name and study date
  - checks `/api/reports/editor-bootstrap/?study_id=...`
  - creates:
    - `pearl_study_audit.csv`
    - `pearl_retrieval_manifest.csv`

- `02_retrieve_from_clearcanvas.py`
  - asks Orthanc to query modality `clearcanvas`
  - resolves a unique ClearCanvas study
  - runs in dry-run mode by default
  - uses C-MOVE to `LOCALPACS` only with `--execute`
  - creates `clearcanvas_retrieval_results.csv`

## 0. Fix Orthanc ingestion before retrieving

The current config forces every incoming object to JPEG 2000:

```json
"IngestTranscoding": "1.2.840.10008.1.2.4.91",
"IngestTranscodingOfUncompressed": true,
"IngestTranscodingOfCompressed": true
```

The current log says DCMTK cannot perform that conversion. Change only the two
flags to:

```json
"IngestTranscoding": "1.2.840.10008.1.2.4.91",
"IngestTranscodingOfUncompressed": false,
"IngestTranscodingOfCompressed": false
```

Validate and rebuild only PACS:

```bash
python3 -m json.tool pacs/orthanc.json >/dev/null
sudo docker compose up -d --build --no-deps pacs
sudo docker logs --tail 100 pacs
```

This leaves `docker-compose.yaml` and `.env` untouched.

## 1. Install the Python dependency

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install requests
chmod +x 01_build_pearl_manifest.py 02_retrieve_from_clearcanvas.py
```

## 2. Confirm ClearCanvas C-ECHO through Orthanc

Do not put credentials directly in shell history. Load them from the existing
`.env`, or export them temporarily.

```bash
set -a
source .env
set +a

curl -sS -o /dev/null -w 'HTTP %{http_code}\n' \
  -u "$ORTHANC_USERNAME:$ORTHANC_PASSWORD" \
  -H 'Content-Type: application/json' \
  -X POST \
  http://localhost:8042/modalities/clearcanvas/echo \
  -d '{}'
```

Expected:

```text
HTTP 200
```

Correct log command:

```bash
sudo docker logs -f pacs
```

## 3. Build the verified list

The source file previously used for this work was:

```text
~/Documents/codecrafts/mlpacs_retrievals/ich_plus_no_dicom.csv
```

Set the live API credentials without writing them into either script:

```bash
export LIVE_API_BASE_URL='https://home.kpnmedpacs.com'
export LIVE_API_USERNAME='YOUR_TELE_ADMIN_USERNAME'
read -rsp 'Live API password: ' LIVE_API_PASSWORD
export LIVE_API_PASSWORD
echo
```

Run:

```bash
python 01_build_pearl_manifest.py \
  ~/Documents/codecrafts/mlpacs_retrievals/ich_plus_no_dicom.csv
```

Outputs:

```text
pearl_study_audit.csv
pearl_retrieval_manifest.csv
```

The retrieval manifest includes only:
- exact Patient ID matches
- verified Pearl source matches
- study date within +/- 1 day
- sufficiently similar patient name
- at least one report

To audit records that have no report too:

```bash
python 01_build_pearl_manifest.py \
  ~/Documents/codecrafts/mlpacs_retrievals/ich_plus_no_dicom.csv \
  --include-without-report
```

Do not use `--allow-institution-fallback` unless the API truly omits `site_url`
and you have manually confirmed that the institution field identifies Pearl.

## 4. Query ClearCanvas without downloading

From the Ubuntu Orthanc host:

```bash
set -a
source .env
set +a

python 02_retrieve_from_clearcanvas.py \
  pearl_retrieval_manifest.csv
```

This is a dry run. It performs C-FIND through Orthanc but no C-MOVE.

Inspect:

```bash
column -s, -t < clearcanvas_retrieval_results.csv | less -S
```

Only rows marked `ready_dry_run` are safe retrieval candidates.

## 5. Retrieve the approved studies

```bash
python 02_retrieve_from_clearcanvas.py \
  pearl_retrieval_manifest.csv \
  --execute
```

Follow ingestion:

```bash
sudo docker logs -f pacs
```

The script:
- skips StudyInstanceUIDs already stored in local Orthanc
- retrieves sequentially
- records every job status
- refuses ambiguous matches

## Useful reruns

Use an exact date only:

```bash
python 02_retrieve_from_clearcanvas.py \
  pearl_retrieval_manifest.csv \
  --date-tolerance-days 0
```

Use a custom output:

```bash
python 02_retrieve_from_clearcanvas.py \
  pearl_retrieval_manifest.csv \
  --execute \
  --results-output pearl_clearcanvas_2025_results.csv
```
# ml_retrievals
