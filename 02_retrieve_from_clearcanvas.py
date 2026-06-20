#!/usr/bin/env python3
"""
Query ClearCanvas through Orthanc and retrieve only studies in an approved CSV
manifest.

Safety behavior:
- Dry-run by default: it queries and resolves ClearCanvas matches but does not
  start C-MOVE.
- Use --execute to retrieve.
- Requires an exact PatientID and a safe study-date/name match.
- Skips a study if the DICOM StudyInstanceUID is already present locally.
- Writes a result CSV for audit/restart.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests


DICOM_UID_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)+$")


def clean(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def normalize_patient_id(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", clean(value).upper())


def normalize_name(value: Any) -> str:
    return " ".join(clean(value).upper().replace("^", " ").split())


def name_similarity(left: Any, right: Any) -> float:
    a = normalize_name(left)
    b = normalize_name(right)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def parse_date(value: Any):
    raw = clean(value)
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw[:10] if fmt == "%Y-%m-%d" else raw, fmt).date()
        except ValueError:
            continue
    return None


def dicom_date(value: Any) -> str:
    parsed = parse_date(value)
    return parsed.strftime("%Y%m%d") if parsed else ""


def date_distance_days(left: Any, right: Any) -> int | None:
    a = parse_date(left)
    b = parse_date(right)
    if not a or not b:
        return None
    return abs((a - b).days)


def first_value(record: dict[str, Any], names: tuple[str, ...]) -> str:
    for name in names:
        value = record.get(name)
        if value not in (None, "", [], {}):
            return clean(value)
    return ""


def valid_dicom_uid(value: Any) -> bool:
    return bool(DICOM_UID_RE.fullmatch(clean(value)))


class OrthancError(RuntimeError):
    pass


class Orthanc:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: int,
        verify_tls: bool,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = verify_tls
        if username or password:
            self.session.auth = (username, password)
        self.session.headers.update({"Accept": "application/json"})

    def url(self, path: str) -> str:
        return urljoin(self.base_url, path.lstrip("/"))

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        allowed: tuple[int, ...] = (200,),
    ) -> tuple[int, Any]:
        response = self.session.request(
            method,
            self.url(path),
            json=json_body,
            timeout=self.timeout,
        )
        if response.status_code not in allowed:
            raise OrthancError(
                f"{method} {response.url}: HTTP {response.status_code}: "
                f"{response.text[:1000]}"
            )
        if not response.content:
            return response.status_code, {}
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, response.text

    def echo(self, modality: str) -> None:
        self.request(
            "POST",
            f"/modalities/{modality}/echo",
            json_body={},
            allowed=(200,),
        )

    def query(self, modality: str, query: dict[str, str]) -> str:
        _, payload = self.request(
            "POST",
            f"/modalities/{modality}/query",
            json_body={
                "Level": "Study",
                "Query": query,
            },
            allowed=(200,),
        )
        if not isinstance(payload, dict):
            raise OrthancError(f"Unexpected query response: {payload!r}")
        query_id = clean(payload.get("ID"))
        if not query_id:
            path = clean(payload.get("Path"))
            query_id = path.rstrip("/").split("/")[-1] if path else ""
        if not query_id:
            raise OrthancError(f"Query response has no ID: {payload!r}")
        return query_id

    def query_answers(self, query_id: str) -> list[tuple[str, dict[str, Any]]]:
        _, answer_ids = self.request(
            "GET",
            f"/queries/{query_id}/answers",
            allowed=(200,),
        )
        if not isinstance(answer_ids, list):
            raise OrthancError(f"Unexpected answers response: {answer_ids!r}")

        answers: list[tuple[str, dict[str, Any]]] = []
        for answer_id in answer_ids:
            answer_key = clean(answer_id)
            _, content = self.request(
                "GET",
                f"/queries/{query_id}/answers/{answer_key}/content",
                allowed=(200,),
            )
            if isinstance(content, dict):
                answers.append((answer_key, content))
        return answers

    def retrieve(
        self,
        query_id: str,
        answer_id: str,
        target_aet: str,
    ) -> str:
        _, payload = self.request(
            "POST",
            f"/queries/{query_id}/answers/{answer_id}/retrieve",
            json_body={
                "TargetAet": target_aet,
                "Synchronous": False,
            },
            allowed=(200,),
        )
        if isinstance(payload, dict):
            job_id = clean(payload.get("ID"))
            if not job_id:
                path = clean(payload.get("Path"))
                job_id = path.rstrip("/").split("/")[-1] if path else ""
            return job_id
        return ""

    def poll_job(self, job_id: str, wait_seconds: int) -> tuple[str, str]:
        if not job_id:
            return "submitted", "No job ID returned; inspect Orthanc jobs/logs."

        deadline = time.monotonic() + wait_seconds
        last_state = ""
        last_error = ""

        while time.monotonic() < deadline:
            _, payload = self.request("GET", f"/jobs/{job_id}", allowed=(200,))
            if isinstance(payload, dict):
                last_state = clean(payload.get("State"))
                last_error = clean(
                    payload.get("ErrorDescription")
                    or payload.get("ErrorDetails")
                    or payload.get("ErrorCode")
                )
                if last_state in {"Success", "Failure", "Paused"}:
                    return last_state.lower(), last_error
            time.sleep(2)

        return "job_timeout", f"Last Orthanc job state: {last_state or 'unknown'}"

    def local_studies_by_uid(self, study_uid: str) -> list[str]:
        if not valid_dicom_uid(study_uid):
            return []
        _, payload = self.request(
            "POST",
            "/tools/find",
            json_body={
                "Level": "Study",
                "Query": {"StudyInstanceUID": study_uid},
            },
            allowed=(200,),
        )
        return [clean(x) for x in payload] if isinstance(payload, list) else []

    def delete_query(self, query_id: str) -> None:
        try:
            self.request(
                "DELETE",
                f"/queries/{query_id}",
                allowed=(200, 204, 404),
            )
        except Exception:
            pass


def build_query(row: dict[str, str], tolerance_days: int) -> dict[str, str]:
    uid = clean(row.get("dicom_study_uid"))
    if valid_dicom_uid(uid):
        return {
            "StudyInstanceUID": uid,
            "PatientID": "",
            "PatientName": "",
            "StudyDate": "",
            "AccessionNumber": "",
            "StudyDescription": "",
            "ModalitiesInStudy": "",
            "NumberOfStudyRelatedInstances": "",
        }

    patient_id = clean(row.get("patient_id"))
    source_date = (
        clean(row.get("backend_study_date"))
        or clean(row.get("csv_study_date"))
        or clean(row.get("study_date"))
    )
    parsed = parse_date(source_date)
    if not patient_id:
        raise ValueError("Manifest row has no patient_id.")
    if not parsed:
        raise ValueError("Manifest row has no usable study date.")

    if tolerance_days:
        start = (parsed - timedelta(days=tolerance_days)).strftime("%Y%m%d")
        end = (parsed + timedelta(days=tolerance_days)).strftime("%Y%m%d")
        date_query = f"{start}-{end}"
    else:
        date_query = parsed.strftime("%Y%m%d")

    return {
        "PatientID": patient_id,
        "StudyDate": date_query,
        "PatientName": "",
        "AccessionNumber": "",
        "StudyInstanceUID": "",
        "StudyDescription": "",
        "ModalitiesInStudy": "",
        "NumberOfStudyRelatedInstances": "",
    }


def answer_fields(answer: dict[str, Any]) -> dict[str, str]:
    return {
        "patient_id": first_value(answer, ("PatientID", "0010,0020")),
        "patient_name": first_value(answer, ("PatientName", "0010,0010")),
        "study_date": first_value(answer, ("StudyDate", "0008,0020")),
        "study_uid": first_value(answer, ("StudyInstanceUID", "0020,000D")),
        "accession": first_value(answer, ("AccessionNumber", "0008,0050")),
        "description": first_value(answer, ("StudyDescription", "0008,1030")),
        "instances": first_value(
            answer,
            ("NumberOfStudyRelatedInstances", "0020,1208"),
        ),
    }


def choose_answer(
    row: dict[str, str],
    answers: list[tuple[str, dict[str, Any]]],
    *,
    tolerance_days: int,
    min_name_score: float,
) -> tuple[str, dict[str, str], str]:
    manifest_uid = clean(row.get("dicom_study_uid"))
    expected_patient_id = clean(row.get("patient_id"))
    expected_name = clean(row.get("patient_name"))
    expected_date = (
        clean(row.get("backend_study_date"))
        or clean(row.get("csv_study_date"))
        or clean(row.get("study_date"))
    )

    scored: list[tuple[int, float, str, dict[str, str]]] = []
    for answer_id, raw_answer in answers:
        fields = answer_fields(raw_answer)

        if valid_dicom_uid(manifest_uid):
            if fields["study_uid"] == manifest_uid:
                return answer_id, fields, "exact_study_uid"
            continue

        if normalize_patient_id(fields["patient_id"]) != normalize_patient_id(
            expected_patient_id
        ):
            continue

        distance = date_distance_days(fields["study_date"], expected_date)
        if distance is None or distance > tolerance_days:
            continue

        score = name_similarity(fields["patient_name"], expected_name)
        if fields["patient_name"] and expected_name and score < min_name_score:
            continue

        scored.append((distance, -score, answer_id, fields))

    if not scored:
        raise ValueError("No safe ClearCanvas answer matched UID/patient/date/name.")

    scored.sort(key=lambda item: (item[0], item[1]))
    best = scored[0]

    if len(scored) > 1:
        second = scored[1]
        tied = best[0] == second[0] and abs(best[1] - second[1]) < 0.02
        if tied and best[3]["study_uid"] != second[3]["study_uid"]:
            raise ValueError(
                "Multiple ClearCanvas studies match equally; refusing automatic retrieval."
            )

    return best[2], best[3], "patient_date_name"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Query/retrieve approved Pearl studies from ClearCanvas via Orthanc."
    )
    parser.add_argument("manifest_csv", type=Path)
    parser.add_argument(
        "--orthanc-url",
        default=os.getenv("ORTHANC_URL", "http://localhost:8042"),
    )
    parser.add_argument(
        "--orthanc-username",
        default=os.getenv("ORTHANC_USERNAME", ""),
    )
    parser.add_argument(
        "--orthanc-password",
        default=os.getenv("ORTHANC_PASSWORD", ""),
    )
    parser.add_argument("--modality", default="clearcanvas")
    parser.add_argument("--target-aet", default="LOCALPACS")
    parser.add_argument("--date-tolerance-days", type=int, default=1)
    parser.add_argument("--min-name-score", type=float, default=0.72)
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--job-timeout", type=int, default=900)
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually issue C-MOVE. Without this flag the script is query-only.",
    )
    parser.add_argument(
        "--results-output",
        type=Path,
        default=Path("clearcanvas_retrieval_results.csv"),
    )
    parser.add_argument("--sleep", type=float, default=1.0)
    args = parser.parse_args()

    if not args.manifest_csv.exists():
        parser.error(f"Manifest does not exist: {args.manifest_csv}")

    orthanc = Orthanc(
        args.orthanc_url,
        args.orthanc_username,
        args.orthanc_password,
        timeout=args.timeout,
        verify_tls=not args.insecure,
    )

    print(f"Testing Orthanc modality '{args.modality}'...", flush=True)
    orthanc.echo(args.modality)
    print("C-ECHO succeeded.", flush=True)

    with args.manifest_csv.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))

    results: list[dict[str, Any]] = []

    for index, row in enumerate(rows, start=1):
        patient_id = clean(row.get("patient_id"))
        patient_name = clean(row.get("patient_name"))
        expected_uid = clean(row.get("dicom_study_uid"))

        print(
            f"[{index}/{len(rows)}] {patient_id} | {patient_name}",
            flush=True,
        )

        result: dict[str, Any] = {
            **row,
            "mode": "execute" if args.execute else "dry-run",
            "clearcanvas_match": False,
            "clearcanvas_study_uid": "",
            "clearcanvas_patient_id": "",
            "clearcanvas_patient_name": "",
            "clearcanvas_study_date": "",
            "clearcanvas_accession": "",
            "clearcanvas_instances": "",
            "match_method": "",
            "retrieval_status": "",
            "orthanc_job_id": "",
            "detail": "",
        }

        query_id = ""
        try:
            if valid_dicom_uid(expected_uid):
                local_matches = orthanc.local_studies_by_uid(expected_uid)
                if local_matches:
                    result["clearcanvas_match"] = True
                    result["clearcanvas_study_uid"] = expected_uid
                    result["retrieval_status"] = "already_local"
                    result["detail"] = "|".join(local_matches)
                    results.append(result)
                    print("  already present in local Orthanc; skipped")
                    continue

            query = build_query(row, args.date_tolerance_days)
            query_id = orthanc.query(args.modality, query)
            answers = orthanc.query_answers(query_id)

            answer_id, fields, method = choose_answer(
                row,
                answers,
                tolerance_days=args.date_tolerance_days,
                min_name_score=args.min_name_score,
            )

            result.update(
                {
                    "clearcanvas_match": True,
                    "clearcanvas_study_uid": fields["study_uid"],
                    "clearcanvas_patient_id": fields["patient_id"],
                    "clearcanvas_patient_name": fields["patient_name"],
                    "clearcanvas_study_date": fields["study_date"],
                    "clearcanvas_accession": fields["accession"],
                    "clearcanvas_instances": fields["instances"],
                    "match_method": method,
                }
            )

            if valid_dicom_uid(fields["study_uid"]):
                local_matches = orthanc.local_studies_by_uid(fields["study_uid"])
                if local_matches:
                    result["retrieval_status"] = "already_local"
                    result["detail"] = "|".join(local_matches)
                    results.append(result)
                    print("  matched, but already present locally; skipped")
                    continue

            if not args.execute:
                result["retrieval_status"] = "ready_dry_run"
                print(
                    f"  safe match: {fields['study_uid']} "
                    f"({fields['instances'] or '?'} instances)"
                )
            else:
                job_id = orthanc.retrieve(
                    query_id,
                    answer_id,
                    args.target_aet,
                )
                result["orthanc_job_id"] = job_id
                state, detail = orthanc.poll_job(job_id, args.job_timeout)
                result["retrieval_status"] = state
                result["detail"] = detail
                print(f"  retrieval job: {state}")

                if state == "success" and valid_dicom_uid(fields["study_uid"]):
                    local_matches = orthanc.local_studies_by_uid(
                        fields["study_uid"]
                    )
                    if not local_matches:
                        result["retrieval_status"] = "job_success_not_found_local"
                        result["detail"] = (
                            "C-MOVE job reported success, but StudyInstanceUID "
                            "was not found in local Orthanc. Check C-STORE and "
                            "ingest-transcoding logs."
                        )

        except Exception as exc:
            result["retrieval_status"] = "error"
            result["detail"] = str(exc)
            print(f"  ERROR: {exc}", file=sys.stderr)
        finally:
            if query_id:
                orthanc.delete_query(query_id)

        results.append(result)
        if args.sleep:
            time.sleep(args.sleep)

    fields: list[str] = []
    for item in results:
        for key in item:
            if key not in fields:
                fields.append(key)

    args.results_output.parent.mkdir(parents=True, exist_ok=True)
    with args.results_output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)

    counts: dict[str, int] = {}
    for item in results:
        key = clean(item.get("retrieval_status")) or "unknown"
        counts[key] = counts.get(key, 0) + 1

    print()
    print(f"Results: {args.results_output}")
    for key, count in sorted(counts.items()):
        print(f"  {key}: {count}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        raise SystemExit(130)
