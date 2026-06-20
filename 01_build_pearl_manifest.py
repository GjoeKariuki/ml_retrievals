#!/usr/bin/env python3
"""
Build a verified Pearl study retrieval manifest from the source CSV and the
live Django API.

The script:
1. Logs into /api/auth/login/
2. Searches /api/medrecords/ for each CSV patient ID
3. Keeps medrecords whose site_url contains the Pearl marker
4. Matches the CSV study date (default tolerance: +/- 1 day)
5. Checks study-scoped reports through /api/reports/editor-bootstrap/
6. Writes:
   - a full audit CSV
   - a retrieval manifest containing safe, unique matches

No credentials are stored in this file. Use environment variables.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable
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
    value = clean(value).upper().replace("^", " ")
    return " ".join(value.split())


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


def date_distance_days(left: Any, right: Any) -> int | None:
    a = parse_date(left)
    b = parse_date(right)
    if not a or not b:
        return None
    return abs((a - b).days)


def first_value(record: dict[str, Any], names: Iterable[str]) -> str:
    for name in names:
        value = record.get(name)
        if value not in (None, "", [], {}):
            return clean(value)
    return ""


def nested_text(record: dict[str, Any], keys: Iterable[str]) -> str:
    chunks: list[str] = []
    for key in keys:
        value = record.get(key)
        if isinstance(value, dict):
            chunks.extend(clean(v) for v in value.values() if v not in (None, ""))
        elif value not in (None, "", [], {}):
            chunks.append(clean(value))
    return " ".join(chunks)


def looks_like_dicom_uid(value: Any) -> bool:
    return bool(DICOM_UID_RE.fullmatch(clean(value)))


def get_results(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        results = payload.get("results")
        if isinstance(results, list):
            return [x for x in results if isinstance(x, dict)]
    return []


class ApiError(RuntimeError):
    pass


class DjangoApi:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: int = 45,
        verify_tls: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = verify_tls
        self._login(username, password)

    def _url(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        return urljoin(self.base_url, path_or_url.lstrip("/"))

    def _login(self, username: str, password: str) -> None:
        response = self.session.post(
            self._url("/api/auth/login/"),
            json={"username": username, "password": password},
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            raise ApiError(
                f"Login failed: HTTP {response.status_code}: {response.text[:500]}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise ApiError("Login endpoint did not return JSON.") from exc

        token = (
            payload.get("token")
            or payload.get("key")
            or payload.get("auth_token")
            or payload.get("access")
        )
        if not token:
            raise ApiError(
                "Login succeeded but no token/key/auth_token/access field was returned."
            )

        # The documented live backend flow uses DRF TokenAuthentication.
        self.session.headers.update(
            {
                "Authorization": f"Token {token}",
                "Accept": "application/json",
            }
        )

    def get_json(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        allowed: tuple[int, ...] = (200,),
    ) -> tuple[int, Any]:
        response = self.session.get(
            self._url(path_or_url),
            params=params,
            timeout=self.timeout,
        )
        if response.status_code not in allowed:
            raise ApiError(
                f"GET {response.url} failed: HTTP {response.status_code}: "
                f"{response.text[:500]}"
            )
        if not response.content:
            return response.status_code, {}
        try:
            return response.status_code, response.json()
        except ValueError as exc:
            raise ApiError(f"GET {response.url} did not return JSON.") from exc

    def paginate(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        next_url: str | None = path
        next_params = dict(params or {})
        seen_urls: set[str] = set()

        while next_url:
            status, payload = self.get_json(next_url, params=next_params)
            records.extend(get_results(payload))

            if isinstance(payload, dict):
                raw_next = payload.get("next")
                next_url = clean(raw_next) or None
            else:
                next_url = None

            next_params = None
            if next_url:
                absolute = self._url(next_url)
                if absolute in seen_urls:
                    raise ApiError(f"Pagination loop detected at {absolute}")
                seen_urls.add(absolute)
                next_url = absolute

        return records


@dataclass
class Candidate:
    source_row: dict[str, str]
    medrecord: dict[str, Any]
    reports: list[dict[str, Any]]
    site_value: str
    site_match_basis: str
    study_reference: str
    dicom_study_uid: str
    medrecord_id: str
    medrecord_patient_id: str
    medrecord_patient_name: str
    medrecord_study_date: str
    date_distance: int | None
    name_score: float


def extract_site(record: dict[str, Any], marker: str) -> tuple[str, str, bool]:
    # Strictly prefer actual site URL fields, as requested.
    site_url = first_value(
        record,
        (
            "site_url",
            "source_site_url",
            "pacs_site_url",
            "server_url",
            "orthanc_url",
        ),
    )
    if site_url:
        return site_url, "site_url", marker.lower() in site_url.lower()

    # This value is diagnostic only unless --allow-institution-fallback is used.
    fallback = nested_text(
        record,
        (
            "institution",
            "institution_name",
            "med_organization",
            "med_organization_name",
            "organization",
        ),
    )
    return fallback, "institution_fallback", marker.lower() in fallback.lower()


def report_summaries_from_bootstrap(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    reports = payload.get("reports")
    if isinstance(reports, list):
        return [x for x in reports if isinstance(x, dict)]
    return []


def report_id(report: dict[str, Any]) -> str:
    return first_value(report, ("id", "report_id", "pk"))


def report_status(report: dict[str, Any]) -> str:
    return first_value(report, ("status", "report_status"))


def fetch_reports_for_study(
    api: DjangoApi,
    *,
    study_reference: str,
    patient_id: str,
) -> tuple[list[dict[str, Any]], str]:
    # This endpoint is study-scoped and returns reports across statuses.
    try:
        _, payload = api.get_json(
            "/api/reports/editor-bootstrap/",
            params={"study_id": study_reference},
            allowed=(200, 403, 404),
        )
        reports = report_summaries_from_bootstrap(payload)
        if reports:
            return reports, "editor-bootstrap"
    except ApiError:
        pass

    # Fallback for deployments where editor-bootstrap is unavailable.
    reports = api.paginate(
        "/api/reports/",
        params={
            "search": patient_id,
            "status": "completed,review,draft,empty",
            "page_size": 200,
        },
    )
    matched = [
        item
        for item in reports
        if first_value(item, ("study_id", "study_instance_uid", "study_uid"))
        == study_reference
    ]
    return matched, "reports-list-fallback"


def choose_best_candidate(
    candidates: list[Candidate],
    *,
    tolerance_days: int,
    min_name_score: float,
) -> tuple[Candidate | None, str]:
    if not candidates:
        return None, "no_pearl_medrecord"

    safe = [
        c
        for c in candidates
        if c.date_distance is not None
        and c.date_distance <= tolerance_days
        and c.name_score >= min_name_score
    ]
    if not safe:
        return None, "no_safe_date_name_match"

    safe.sort(
        key=lambda c: (
            c.date_distance if c.date_distance is not None else 999999,
            -c.name_score,
            -len(c.reports),
        )
    )

    best = safe[0]
    if len(safe) > 1:
        second = safe[1]
        tied = (
            best.date_distance == second.date_distance
            and abs(best.name_score - second.name_score) < 0.02
        )
        if tied and best.study_reference != second.study_reference:
            return None, "ambiguous_multiple_matches"

    return best, "ready"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build a Pearl ClearCanvas retrieval manifest from live backend data."
    )
    parser.add_argument("csv_path", type=Path)
    parser.add_argument(
        "--base-url",
        default=os.getenv("LIVE_API_BASE_URL", "https://home.kpnmedpacs.com"),
    )
    parser.add_argument(
        "--username",
        default=os.getenv("LIVE_API_USERNAME", ""),
    )
    parser.add_argument(
        "--password",
        default=os.getenv("LIVE_API_PASSWORD", ""),
    )
    parser.add_argument("--pearl-marker", default="pearl")
    parser.add_argument("--date-tolerance-days", type=int, default=1)
    parser.add_argument("--min-name-score", type=float, default=0.72)
    parser.add_argument(
        "--allow-institution-fallback",
        action="store_true",
        help="Accept an institution/organization containing 'pearl' when site_url is absent.",
    )
    parser.add_argument(
        "--include-without-report",
        action="store_true",
        help="Include safe Pearl medrecords even when no report was found.",
    )
    parser.add_argument("--audit-output", type=Path, default=Path("pearl_study_audit.csv"))
    parser.add_argument(
        "--manifest-output",
        type=Path,
        default=Path("pearl_retrieval_manifest.csv"),
    )
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument("--sleep", type=float, default=0.0)
    args = parser.parse_args()

    if not args.username or not args.password:
        parser.error(
            "Set LIVE_API_USERNAME and LIVE_API_PASSWORD, or pass --username/--password."
        )
    if args.date_tolerance_days < 0:
        parser.error("--date-tolerance-days cannot be negative.")
    if not 0 <= args.min_name_score <= 1:
        parser.error("--min-name-score must be between 0 and 1.")
    if not args.csv_path.exists():
        parser.error(f"CSV file does not exist: {args.csv_path}")

    api = DjangoApi(
        args.base_url,
        args.username,
        args.password,
        timeout=args.timeout,
        verify_tls=not args.insecure,
    )

    with args.csv_path.open(newline="", encoding="utf-8-sig") as handle:
        input_rows = list(csv.DictReader(handle))

    required = {"patient_id", "patient_name", "study_date"}
    if input_rows:
        missing = required - set(input_rows[0])
        if missing:
            parser.error(f"CSV is missing columns: {', '.join(sorted(missing))}")

    audit_rows: list[dict[str, Any]] = []
    manifest_rows: list[dict[str, Any]] = []

    for position, row in enumerate(input_rows, start=1):
        csv_patient_id = clean(row.get("patient_id"))
        csv_patient_name = clean(row.get("patient_name"))
        csv_study_date = clean(row.get("study_date"))
        csv_report_id = clean(row.get("report_id"))

        print(
            f"[{position}/{len(input_rows)}] "
            f"{csv_patient_id} | {csv_patient_name} | {csv_study_date}",
            flush=True,
        )

        try:
            medrecords = api.paginate(
                "/api/medrecords/",
                params={
                    "search": csv_patient_id,
                    "page_size": 200,
                    "ordering": "-created_at",
                },
            )
        except Exception as exc:
            audit_rows.append(
                {
                    **row,
                    "audit_status": "api_error",
                    "audit_detail": str(exc),
                }
            )
            continue

        exact_patient_records = [
            item
            for item in medrecords
            if normalize_patient_id(
                first_value(item, ("patient_id", "PatientID"))
            )
            == normalize_patient_id(csv_patient_id)
        ]

        candidates: list[Candidate] = []
        site_missing_count = 0

        for medrecord in exact_patient_records:
            site_value, site_basis, marker_match = extract_site(
                medrecord, args.pearl_marker
            )
            if not first_value(
                medrecord,
                (
                    "site_url",
                    "source_site_url",
                    "pacs_site_url",
                    "server_url",
                    "orthanc_url",
                ),
            ):
                site_missing_count += 1

            accepted_site = marker_match and (
                site_basis == "site_url" or args.allow_institution_fallback
            )
            if not accepted_site:
                continue

            study_reference = first_value(
                medrecord,
                (
                    "study_instance_uid",
                    "study_uid",
                    "study_id",
                    "studies_id",
                    "med_record",
                ),
            )
            medrecord_id = first_value(medrecord, ("id", "pk", "medrecord_id"))
            record_patient_id = first_value(
                medrecord, ("patient_id", "PatientID")
            )
            record_patient_name = first_value(
                medrecord, ("patient_name", "PatientName")
            )
            record_study_date = first_value(
                medrecord,
                (
                    "study_date",
                    "StudyDate",
                    "dicom_study_date",
                ),
            )

            if not study_reference:
                continue

            reports: list[dict[str, Any]] = []
            report_source = ""
            try:
                reports, report_source = fetch_reports_for_study(
                    api,
                    study_reference=study_reference,
                    patient_id=csv_patient_id,
                )
            except Exception as exc:
                report_source = f"report_lookup_error:{exc}"

            candidate = Candidate(
                source_row=row,
                medrecord=medrecord,
                reports=reports,
                site_value=site_value,
                site_match_basis=site_basis,
                study_reference=study_reference,
                dicom_study_uid=(
                    study_reference if looks_like_dicom_uid(study_reference) else ""
                ),
                medrecord_id=medrecord_id,
                medrecord_patient_id=record_patient_id,
                medrecord_patient_name=record_patient_name,
                medrecord_study_date=record_study_date,
                date_distance=date_distance_days(csv_study_date, record_study_date),
                name_score=name_similarity(csv_patient_name, record_patient_name),
            )
            candidate.medrecord["_report_lookup_source"] = report_source
            candidates.append(candidate)

        best, status = choose_best_candidate(
            candidates,
            tolerance_days=args.date_tolerance_days,
            min_name_score=args.min_name_score,
        )

        detail = ""
        if status == "no_pearl_medrecord":
            if exact_patient_records and site_missing_count == len(exact_patient_records):
                detail = (
                    "Exact patient ID exists, but the API response exposes no site_url "
                    "field. Do not retrieve until the source facility can be verified."
                )
            elif exact_patient_records:
                detail = "Exact patient ID exists, but no verified Pearl site_url matched."
            else:
                detail = "No exact patient ID was found in MedRecords."

        if best is not None and not best.reports and not args.include_without_report:
            status = "no_report"
            detail = "Safe Pearl medrecord match found, but no report was found."

        base_audit = {
            **row,
            "audit_status": status,
            "audit_detail": detail,
            "matching_medrecords_count": len(candidates),
            "selected_medrecord_id": best.medrecord_id if best else "",
            "selected_study_reference": best.study_reference if best else "",
            "dicom_study_uid": best.dicom_study_uid if best else "",
            "selected_site_url": best.site_value if best else "",
            "site_match_basis": best.site_match_basis if best else "",
            "backend_patient_id": best.medrecord_patient_id if best else "",
            "backend_patient_name": best.medrecord_patient_name if best else "",
            "backend_study_date": best.medrecord_study_date if best else "",
            "date_distance_days": (
                best.date_distance if best and best.date_distance is not None else ""
            ),
            "name_similarity": f"{best.name_score:.3f}" if best else "",
            "report_available": bool(best and best.reports),
            "report_count": len(best.reports) if best else 0,
            "report_ids": (
                "|".join(filter(None, (report_id(x) for x in best.reports)))
                if best
                else ""
            ),
            "report_statuses": (
                "|".join(filter(None, (report_status(x) for x in best.reports)))
                if best
                else ""
            ),
            "report_lookup_source": (
                best.medrecord.get("_report_lookup_source", "") if best else ""
            ),
        }
        audit_rows.append(base_audit)

        ready = best is not None and (
            bool(best.reports) or args.include_without_report
        )
        if ready:
            manifest_rows.append(
                {
                    "patient_id": csv_patient_id,
                    "patient_name": csv_patient_name,
                    "csv_report_id": csv_report_id,
                    "csv_study_date": csv_study_date,
                    "backend_study_date": best.medrecord_study_date,
                    "medrecord_id": best.medrecord_id,
                    "study_reference": best.study_reference,
                    "dicom_study_uid": best.dicom_study_uid,
                    "site_url": best.site_value,
                    "report_available": bool(best.reports),
                    "report_count": len(best.reports),
                    "report_ids": "|".join(
                        filter(None, (report_id(x) for x in best.reports))
                    ),
                    "report_statuses": "|".join(
                        filter(None, (report_status(x) for x in best.reports))
                    ),
                    "name_similarity": f"{best.name_score:.3f}",
                    "date_distance_days": (
                        best.date_distance if best.date_distance is not None else ""
                    ),
                }
            )

        if args.sleep:
            time.sleep(args.sleep)

    audit_fields: list[str] = []
    for item in audit_rows:
        for key in item:
            if key not in audit_fields:
                audit_fields.append(key)

    args.audit_output.parent.mkdir(parents=True, exist_ok=True)
    with args.audit_output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=audit_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(audit_rows)

    manifest_fields = [
        "patient_id",
        "patient_name",
        "csv_report_id",
        "csv_study_date",
        "backend_study_date",
        "medrecord_id",
        "study_reference",
        "dicom_study_uid",
        "site_url",
        "report_available",
        "report_count",
        "report_ids",
        "report_statuses",
        "name_similarity",
        "date_distance_days",
    ]
    args.manifest_output.parent.mkdir(parents=True, exist_ok=True)
    with args.manifest_output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=manifest_fields)
        writer.writeheader()
        writer.writerows(manifest_rows)

    print()
    print(f"Audit rows:     {len(audit_rows)} -> {args.audit_output}")
    print(f"Retrieval rows: {len(manifest_rows)} -> {args.manifest_output}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        raise SystemExit(130)
