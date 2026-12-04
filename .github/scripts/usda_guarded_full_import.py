#!/usr/bin/env python3
"""AQX Food: guarded, idempotent staging of official USDA FoodData Central releases."""
import hashlib
import html
import json
import os
import pathlib
import re
import tempfile
import zipfile
from datetime import datetime, timezone
from urllib.parse import urljoin

import ijson
import requests

GATEWAY = os.environ["AQX_FOOD_FULL_IMPORT_URL"].rstrip("/")
AUDIENCE = "aqx-food-usda-import"
SUPABASE_PUBLISHABLE_KEY = "sb_publishable_jSEplGhmQC_cc9aqc1xwVw_PFwyyRaQ"
USDA_DOWNLOAD_PAGE = "https://fdc.nal.usda.gov/download-datasets/"
BATCH_SIZE = 50
MAX_ARCHIVE_BYTES = 250 * 1024 * 1024
MAX_TOTAL_RECORDS = 150_000
MAX_RECORD_BYTES = 200_000
TIMEOUT = (30, 600)

# Import analytical/reference datasets first. Branded Foods is deliberately kept
# separate because its multi-gigabyte product catalogue needs its own capacity plan.
DATASETS = [
    {
        "data_type": "Foundation",
        "pattern": re.compile(r"FoodData_Central_foundation_food_json_(\d{4}-\d{2}-\d{2})\.zip$"),
        "member_prefix": "FoodData_Central_foundation_food_json_",
        "json_prefix": "FoundationFoods.item",
    },
    {
        "data_type": "SR Legacy",
        "pattern": re.compile(r"FoodData_Central_sr_legacy_food_json_(\d{4}-\d{2}(?:-\d{2})?)\.zip$"),
        "member_prefix": "FoodData_Central_sr_legacy_food_json_",
        "json_prefix": "SRLegacyFoods.item",
    },
    {
        "data_type": "Survey (FNDDS)",
        "pattern": re.compile(r"FoodData_Central_survey_food_json_(\d{4}-\d{2}-\d{2})\.zip$"),
        "member_prefix": "surveyDownload.json",
        "json_prefix": "SurveyFoods.item",
    },
]


def oidc_token():
    response = requests.get(
        os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"],
        headers={"Authorization": f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"},
        params={"audience": AUDIENCE},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["value"]


def gateway(action, **payload):
    response = requests.post(
        GATEWAY,
        headers={
            "Authorization": f"Bearer {oidc_token()}",
            "apikey": SUPABASE_PUBLISHABLE_KEY,
        },
        json={"action": action, **payload},
        timeout=240,
    )
    if not response.ok:
        raise RuntimeError(
            f"Gateway {action} failed: HTTP {response.status_code}: {response.text[:700]}"
        )
    return response.json()


def discover_releases():
    response = requests.get(USDA_DOWNLOAD_PAGE, timeout=60)
    response.raise_for_status()
    links = re.findall(r"""href\s*=\s*["']([^"']+\.zip(?:\?[^"']*)?)["']""", response.text, re.I)
    urls = [urljoin(USDA_DOWNLOAD_PAGE, html.unescape(link)) for link in links]
    found = {}
    for dataset in DATASETS:
        for url in urls:
            filename = url.rsplit("/", 1)[-1].split("?", 1)[0]
            match = dataset["pattern"].search(filename)
            if match:
                found[dataset["data_type"]] = {
                    "url": url,
                    "release": match.group(1),
                    "filename": filename,
                }
                break
        if dataset["data_type"] not in found and dataset["data_type"] == "SR Legacy":
            # USDA SR Legacy is frozen; the official archive uses a month-only date
            # and is not consistently exposed in the download-page HTML.
            fixed_url = "https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_sr_legacy_food_json_2018-04.zip"
            found["SR Legacy"] = {
                "url": fixed_url,
                "release": "2018-04",
                "filename": fixed_url.rsplit("/", 1)[-1],
            }
        if dataset["data_type"] not in found:
            raise RuntimeError(
                f"Official USDA page did not expose a matching JSON ZIP for {dataset['data_type']}"
            )
    return found, response.url


def download_archive(url, destination):
    total = 0
    with requests.get(url, stream=True, timeout=TIMEOUT) as response:
        response.raise_for_status()
        length = int(response.headers.get("content-length") or 0)
        if length > MAX_ARCHIVE_BYTES:
            raise RuntimeError(f"Archive exceeds the {MAX_ARCHIVE_BYTES}-byte safety limit")
        with destination.open("wb") as target:
            for chunk in response.iter_content(1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise RuntimeError(f"Archive exceeded the {MAX_ARCHIVE_BYTES}-byte safety limit")
                target.write(chunk)
    if total == 0:
        raise RuntimeError("USDA returned an empty archive")
    return total


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def post_records(batch_id, records):
    response = gateway("stage_records", batch_id=batch_id, records=records)
    if int(response.get("failed") or 0):
        raise RuntimeError(
            f"Staging returned {response.get('failed')} failed records: "
            f"{json.dumps(response.get('results', [])[:3])}"
        )
    return response


def import_dataset(dataset, release, archive_url, page_url, temp_dir):
    data_type = dataset["data_type"]
    batch_response = gateway(
        "create_batch",
        data_type=data_type,
        source_release=release,
        manifest={
            "source": "USDA FoodData Central",
            "source_page": page_url,
            "archive_url": archive_url,
            "archive_filename": archive_url.rsplit("/", 1)[-1],
            "discovered_at": datetime.now(timezone.utc).isoformat(),
            "ingestion_policy": "private_staging_only",
        },
    )
    batch_id = batch_response.get("batch_id")
    batch = batch_response.get("batch") or {}
    if not batch_id:
        raise RuntimeError(f"{data_type}: import batch ID was not returned")

    if batch.get("status") in {"ready_for_review", "completed", "completed_with_errors"}:
        if batch.get("status") == "ready_for_review":
            while True:
                normalized = gateway("normalize_batch", batch_id=batch_id, limit=100)
                if normalized.get("has_more") and int(normalized.get("processed") or 0) + int(normalized.get("failed") or 0) == 0:
                    raise RuntimeError(f"{data_type}: normalization made no progress")
                if not normalized.get("has_more"):
                    break
        previous = gateway("batch_status", batch_id=batch_id)
        summary = previous.get("summary") or {}
        return {
            "data_type": data_type,
            "release": release,
            "batch_id": batch_id,
            "status": "already_staged",
            "records": int(batch.get("received_records") or 0),
            "warnings": int(summary.get("warning") or 0),
            "rejected": int(summary.get("rejected") or 0) + int(summary.get("failed") or 0),
            "normalized": int(summary.get("imported") or 0),
            "normalization_failed": int(summary.get("failed") or 0),
        }
    if batch.get("status") != "staging":
        raise RuntimeError(f"{data_type}: batch is not accepting records: {batch.get('status')}")

    archive_path = temp_dir / f"{data_type.replace(' ', '_').replace('/', '_')}.zip"
    archive_bytes = download_archive(archive_url, archive_path)
    archive_sha = sha256_file(archive_path)
    gateway(
        "update_manifest",
        batch_id=batch_id,
        manifest_patch={
            "archive_bytes": archive_bytes,
            "archive_sha256": archive_sha,
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
        },
    )

    records_sent = 0
    warnings = 0
    rejected = 0
    buffer = []

    with zipfile.ZipFile(archive_path) as archive:
        matches = [
            item for item in archive.infolist()
            if not item.is_dir() and item.filename.startswith(dataset["member_prefix"])
        ]
        if len(matches) != 1:
            raise RuntimeError(
                f"{data_type}: expected one matching JSON member, found {[item.filename for item in matches]}"
            )
        with archive.open(matches[0]) as stream:
            for record in ijson.items(stream, dataset["json_prefix"], use_float=True):
                if not isinstance(record, dict):
                    raise RuntimeError(f"{data_type}: non-object record at position {records_sent + len(buffer) + 1}")
                fdc_id = record.get("fdcId")
                if fdc_id is None:
                    raise RuntimeError(f"{data_type}: record missing fdcId")
                payload = record
                if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_RECORD_BYTES:
                    raise RuntimeError(f"{data_type}: record {fdc_id} exceeds the per-record safety limit")
                buffer.append({"source_record_id": str(fdc_id), "payload": payload})
                if records_sent + len(buffer) > MAX_TOTAL_RECORDS:
                    raise RuntimeError(f"{data_type}: import exceeded the {MAX_TOTAL_RECORDS}-record safety limit")
                if len(buffer) >= BATCH_SIZE:
                    result = post_records(batch_id, buffer)
                    records_sent += len(buffer)
                    warnings += int(result.get("quality_warning") or 0)
                    rejected += int(result.get("quality_rejected") or 0)
                    print(json.dumps({
                        "dataset": data_type,
                        "release": release,
                        "records_staged": records_sent,
                        "quality_warnings": warnings,
                        "quality_rejected": rejected,
                    }), flush=True)
                    buffer = []

            if buffer:
                result = post_records(batch_id, buffer)
                records_sent += len(buffer)
                warnings += int(result.get("quality_warning") or 0)
                rejected += int(result.get("quality_rejected") or 0)

    if records_sent < 1:
        raise RuntimeError(f"{data_type}: archive parsed but contained no records")

    completed = gateway("complete_batch", batch_id=batch_id)
    if int(completed.get("received_records") or 0) != records_sent:
        raise RuntimeError(
            f"{data_type}: batch count mismatch; sent {records_sent}, database reports "
            f"{completed.get('received_records')}"
        )

    normalized_total = 0
    normalization_failed = 0
    while True:
        normalized = gateway("normalize_batch", batch_id=batch_id, limit=100)
        normalized_total += int(normalized.get("processed") or 0)
        normalization_failed += int(normalized.get("failed") or 0)
        if normalized.get("has_more") and int(normalized.get("processed") or 0) + int(normalized.get("failed") or 0) == 0:
            raise RuntimeError(f"{data_type}: normalization made no progress")
        if not normalized.get("has_more"):
            break

    archive_path.unlink(missing_ok=True)
    return {
        "data_type": data_type,
        "release": release,
        "batch_id": batch_id,
        "status": completed.get("status"),
        "records": records_sent,
        "warnings": warnings,
        "rejected": rejected + normalization_failed,
        "normalized": normalized_total,
        "normalization_failed": normalization_failed,
        "archive_bytes": archive_bytes,
        "archive_sha256": archive_sha,
    }


def main():
    releases, page_url = discover_releases()
    print(json.dumps({
        "event": "official_usda_releases_discovered",
        "releases": {key: value["release"] for key, value in releases.items()},
    }), flush=True)

    results = []
    with tempfile.TemporaryDirectory(prefix="aqx-food-usda-") as tmp:
        temp_dir = pathlib.Path(tmp)
        for dataset in DATASETS:
            release_info = releases[dataset["data_type"]]
            result = import_dataset(
                dataset,
                release_info["release"],
                release_info["url"],
                page_url,
                temp_dir,
            )
            results.append(result)

    critical_issues = sum(item["rejected"] for item in results)
    warning_issues = sum(item["warnings"] for item in results)
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"critical_issues={critical_issues}\n")
            output.write(f"warning_issues={warning_issues}\n")

    print(json.dumps({
        "mode": "USDA_OFFICIAL_RELEASE_STAGING",
        "results": results,
        "records_staged": sum(item["records"] for item in results),
        "critical_issues": critical_issues,
        "warning_issues": warning_issues,
        "publication": "disabled_pending_scientific_review",
    }, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
