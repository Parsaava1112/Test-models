#!/usr/bin/env python3
"""
Danory Cloudflare AI Intelligence Auditor V2

Read-only audit:
- Reads the account's Workers AI model catalog.
- Reads Cloudflare's public Workers AI pricing documentation.
- Does NOT invoke inference, generate content, or consume Neurons.
- Does NOT claim that catalog presence guarantees account-level execution.

Required environment:
  CLOUDFLARE_ACCOUNT_ID
  CLOUDFLARE_API_TOKEN (AI Models Read permission)

Outputs:
  reports/cloudflare_models_v2.csv
  reports/cloudflare_audit_v2.json
  reports/cloudflare_audit_v2.md
"""

from __future__ import annotations

import csv
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()

CATALOG_URL = (
    "https://api.cloudflare.com/client/v4/accounts/"
    + ACCOUNT_ID
    + "/ai/models/search"
)
PRICING_URL = "https://developers.cloudflare.com/workers-ai/platform/pricing/index.md"

OUT_DIR = Path("reports")
FREE_DAILY_NEURONS = 10_000
NEURON_USD_PER_1000 = 0.011

# Cloudflare's pricing documentation explicitly identifies these models
# as requiring a paid billing method. This list is also extracted dynamically
# from the official pricing document below; this set is only a fallback.
PAID_BILLING_FALLBACK = {
    "@cf/moonshotai/kimi-k2.6",
    "@cf/moonshotai/kimi-k2.7-code",
    "@cf/zai-org/glm-5.2",
    "@cf/zai-org/glm-5.3",
    "@cf/zai-org/glm-5.3-flash",
    "@cf/deepseek-ai/deepseek-v4-flash-0731",
    "@cf/deepseek-ai/deepseek-v4.1-flash-1017",
    "@cf/deepseek-ai/deepseek-v4-pro-0813",
    "@cf/thinkingmachines/inkling-2-small",
}

# Application-oriented priority groups. These are candidate groups, not
# claims of measured model quality or Persian-language benchmark results.
PRIORITY_GROUPS = {
    "general_chat": [
        "@cf/google/gemma-4-26b-a4b-it",
        "@cf/zai-org/glm-4.7-flash",
        "@cf/openai/gpt-oss-120b",
        "@cf/deepseek-ai/deepseek-v4.1-flash-1017",
        "@cf/qwen/qwen3.8-27b",
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    ],
    "reasoning": [
        "@cf/qwen/qwq-32b",
        "@cf/deepseek-ai/deepseek-r1-distill-qwen-32b",
        "@cf/openai/gpt-oss-120b",
        "@cf/nvidia/nemotron-3-120b-a12b",
        "@cf/zai-org/glm-5.3",
    ],
    "coding": [
        "@cf/qwen/qwen2.5-coder-32b-instruct",
        "@cf/moonshotai/kimi-k2.7-code",
        "@cf/zai-org/glm-4.7-flash",
        "@cf/openai/gpt-oss-120b",
    ],
    "multilingual_embeddings": [
        "@cf/baai/bge-m3",
        "@cf/qwen/qwen3-embedding-0.6b",
        "@cf/google/embeddinggemma-2",
        "@cf/pfnet/plamo-embedding-1b",
    ],
    "image_generation": [
        "@cf/black-forest-labs/flux-1-schnell",
        "@cf/black-forest-labs/flux-2-klein-4b",
        "@cf/black-forest-labs/flux-2-klein-9b",
        "@cf/black-forest-labs/flux-2-dev",
    ],
    "speech_to_text": [
        "@cf/openai/whisper-large-v3-turbo",
        "@cf/openai/whisper",
        "@cf/deepgram/nova-3",
    ],
    "text_to_speech": [
        "@cf/myshell-ai/melotts",
        "@cf/deepgram/aura-2-en",
    ],
    "vision": [
        "@cf/meta/llama-4-scout-17b-16e-instruct",
        "@cf/meta/llama-3.2-11b-vision-instruct",
        "@cf/moondream/moondream3.1-9B-A2B",
    ],
}

PERSIAN_CANDIDATE_FAMILIES = (
    "qwen", "gemma", "llama", "deepseek", "gpt-oss",
    "glm", "mistral", "bge-m3", "embeddinggemma", "plamo",
)

USER_AGENT = "Danory-Cloudflare-Auditor/2.0"


def http_get(url: str, headers: dict[str, str] | None = None,
             retries: int = 3) -> bytes:
    merged = {"User-Agent": USER_AGENT}
    if headers:
        merged.update(headers)

    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            req = Request(url, headers=merged, method="GET")
            with urlopen(req, timeout=45) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError) as exc:
            last_error = exc
            if isinstance(exc, HTTPError) and exc.code not in (429, 500, 502, 503, 504):
                raise
            time.sleep(2 ** attempt)

    raise RuntimeError(f"GET failed after {retries} attempts: {url}: {last_error}")


def fetch_catalog() -> list[dict[str, Any]]:
    if not ACCOUNT_ID or not API_TOKEN:
        raise RuntimeError(
            "Missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN environment variable."
        )

    all_models: list[dict[str, Any]] = []
    page = 1
    per_page = 100

    while page <= 100:
        query = urlencode({
            "page": page,
            "per_page": per_page,
            "hide_experimental": "true",
        })
        url = f"{CATALOG_URL}?{query}"
        raw = http_get(url, {
            "Authorization": f"Bearer {API_TOKEN}",
            "Accept": "application/json",
        })
        payload = json.loads(raw.decode("utf-8"))

        if not payload.get("success"):
            raise RuntimeError(
                "Cloudflare API returned success=false: "
                + json.dumps(payload.get("errors", []), ensure_ascii=False)
            )

        result = payload.get("result") or []
        if isinstance(result, dict):
            # Defensive support for APIs returning a wrapped list.
            result = result.get("models") or result.get("items") or []

        if not isinstance(result, list):
            raise RuntimeError("Unexpected model catalog response format.")

        all_models.extend(x for x in result if isinstance(x, dict))

        if len(result) < per_page:
            break
        page += 1

    if page > 100:
        raise RuntimeError("Pagination safety limit reached (100 pages).")

    # Deduplicate by stable model identifier.
    unique: dict[str, dict[str, Any]] = {}
    for model in all_models:
        mid = get_model_id(model)
        if mid:
            unique[mid] = model

    return list(unique.values())


def get_model_id(model: dict[str, Any]) -> str:
    for key in ("name", "id", "model_id"):
        value = model.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def fetch_pricing_markdown() -> str:
    return http_get(PRICING_URL, {
        "Accept": "text/markdown, text/plain;q=0.9, */*;q=0.8"
    }).decode("utf-8", errors="replace")


def clean_cell(value: str) -> str:
    value = html.unescape(value)
    value = re.sub(r"<br\s*/?>", " ; ", value, flags=re.I)
    value = re.sub(r"<[^>]+>", "", value)
    value = value.replace("**", "").replace("`", "")
    return re.sub(r"\s+", " ", value).strip()


def parse_pricing(pricing_md: str) -> tuple[dict[str, dict[str, str]], set[str]]:
    prices: dict[str, dict[str, str]] = {}
    for line in pricing_md.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [clean_cell(x) for x in stripped.strip("|").split("|")]
        if len(cells) < 3 or cells[0].lower() in ("model", "---", ""):
            continue
        model_id = cells[0]
        if model_id.startswith("@cf/"):
            prices[model_id] = {
                "price_tokens": cells[1],
                "price_neurons": cells[2],
            }

    # Extract the current paid-billing list from the official pricing page.
    paid_section = ""
    match = re.search(
        r"Some models require a paid billing method\.(.*?)(?:\n## |\Z)",
        pricing_md,
        flags=re.I | re.S,
    )
    if match:
        paid_section = match.group(1)

    paid_models = set(re.findall(r"`(@cf/[^`]+)`", paid_section))
    if not paid_models:
        paid_models = set(PAID_BILLING_FALLBACK)

    return prices, paid_models


def task_text(model: dict[str, Any]) -> str:
    pieces = []
    for key in ("task", "description", "name", "id"):
        value = model.get(key)
        if isinstance(value, str):
            pieces.append(value)
    return " ".join(pieces).lower()


def classify_roles(model: dict[str, Any]) -> list[str]:
    text = task_text(model)
    roles: list[str] = []

    checks = [
        ("embedding", ("embedding", "embed")),
        ("image_generation", ("text-to-image", "text to image", "image generation", "image-to-image")),
        ("speech_to_text", ("automatic-speech-recognition", "speech-to-text", "speech recognition", "asr")),
        ("text_to_speech", ("text-to-speech", "text to speech", "tts")),
        ("vision", ("image-text-to-text", "visual question", "vision", "image understanding")),
        ("classification", ("classification", "sentiment")),
        ("translation", ("translation", "translate")),
        ("reranking", ("rerank", "re-ranking")),
        ("chat_or_text_generation", ("text-generation", "text generation", "conversational", "chat")),
    ]

    for role, keywords in checks:
        if any(keyword in text for keyword in keywords):
            roles.append(role)

    if not roles:
        roles.append("other_or_unclassified")
    return roles


def determine_persian_candidate(model_id: str, model: dict[str, Any]) -> str:
    haystack = (model_id + " " + task_text(model)).lower()
    if any(family in haystack for family in PERSIAN_CANDIDATE_FAMILIES):
        return "CANDIDATE_REQUIRES_PERSIAN_BENCHMARK"
    return "LANGUAGE_SUPPORT_NOT_ESTABLISHED"


def priority_memberships(model_id: str) -> list[str]:
    return [
        group for group, model_ids in PRIORITY_GROUPS.items()
        if model_id in model_ids
    ]


def build_record(model: dict[str, Any],
                 prices: dict[str, dict[str, str]],
                 paid_models: set[str]) -> dict[str, Any]:
    mid = get_model_id(model)
    pricing = prices.get(mid)
    paid_required = mid in paid_models

    if paid_required:
        free_status = "PAID_BILLING_REQUIRED"
    elif pricing:
        free_status = "ELIGIBLE_FOR_SHARED_FREE_NEURON_ALLOCATION"
    else:
        free_status = "PRICING_NOT_FOUND_VERIFY_MANUALLY"

    return {
        "model_id": mid,
        "task": model.get("task", ""),
        "description": model.get("description", ""),
        "source_catalog": "ACCOUNT_CATALOG",
        "catalog_presence": "FOUND",
        "official_pricing": "PUBLISHED" if pricing else "NOT_FOUND",
        "price_tokens": pricing.get("price_tokens", "") if pricing else "",
        "price_neurons": pricing.get("price_neurons", "") if pricing else "",
        "billing_status": free_status,
        "paid_billing_required": "YES" if paid_required else "NO_PER_CURRENT_DOCS",
        "shared_free_daily_neurons": FREE_DAILY_NEURONS,
        "account_execution_verified": "NO_NOT_TESTED",
        "inference_test_performed": "NO",
        "roles": ";".join(classify_roles(model)),
        "priority_groups": ";".join(priority_memberships(mid)),
        "persian_status": determine_persian_candidate(mid, model),
        "raw_properties": json.dumps(
            model.get("properties", {}),
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }


def make_summary(records: list[dict[str, Any]],
                 paid_models: set[str],
                 pricing_md: str) -> dict[str, Any]:
    published = sum(r["official_pricing"] == "PUBLISHED" for r in records)
    paid_found = sum(r["paid_billing_required"] == "YES" for r in records)
    free_eligible = sum(
        r["billing_status"] == "ELIGIBLE_FOR_SHARED_FREE_NEURON_ALLOCATION"
        for r in records
    )
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "auditor_version": "2.0.0",
        "account_catalog_models_found": len(records),
        "models_with_official_pricing": published,
        "models_marked_paid_billing_required": paid_found,
        "models_eligible_for_shared_free_neuron_pool": free_eligible,
        "models_without_matching_pricing_row": len(records) - published,
        "shared_free_allocation": {
            "neurons_per_day": FREE_DAILY_NEURONS,
            "reset": "00:00 UTC",
            "paid_overage_usd_per_1000_neurons": NEURON_USD_PER_1000,
            "important": (
                "The daily free allocation is shared across Workers AI, not "
                "granted separately to each model. Actual account execution, "
                "capacity, rate limits, and billing configuration were not tested."
            ),
        },
        "paid_billing_required_models_from_current_docs": sorted(paid_models),
        "pricing_source": PRICING_URL,
        "pricing_source_sha256": __import__("hashlib").sha256(
            pricing_md.encode("utf-8")
        ).hexdigest(),
        "safety": {
            "inference_requests_sent": 0,
            "neurons_consumed_by_auditor": 0,
            "account_permissions_verified": False,
        },
        "methodology": {
            "catalog_presence": "Retrieved from authenticated account model catalog.",
            "pricing": "Matched against Cloudflare's public pricing Markdown.",
            "free_status": (
                "Eligible means the model is not listed as requiring paid billing "
                "in the pricing documentation and can potentially use the shared "
                "10,000-Neuron daily allocation. It is not a guarantee of zero "
                "cost for all usage or successful execution."
            ),
            "persian_status": (
                "Candidate labels are name/family heuristics only. No Persian "
                "quality or language-support benchmark was run."
            ),
            "ranking": (
                "Priority groups are manually curated use-case candidates, not "
                "measured quality rankings."
            ),
        },
    }


def write_outputs(records: list[dict[str, Any]],
                  summary: dict[str, Any],
                  paid_models: set[str]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    csv_path = OUT_DIR / "cloudflare_models_v2.csv"
    fields = list(records[0].keys()) if records else [
        "model_id", "task", "description", "catalog_presence",
        "official_pricing", "billing_status"
    ]

    with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)

    json_path = OUT_DIR / "cloudflare_audit_v2.json"
    payload = {
        "summary": summary,
        "models": records,
    }
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    md_path = OUT_DIR / "cloudflare_audit_v2.md"
    lines = [
        "# Danory Cloudflare AI Auditor V2",
        "",
        f"- Generated (UTC): {summary['generated_at_utc']}",
        f"- Models found in account catalog: {summary['account_catalog_models_found']}",
        f"- Models with official pricing rows: {summary['models_with_official_pricing']}",
        f"- Models requiring paid billing: {summary['models_marked_paid_billing_required']}",
        f"- Models potentially eligible for shared free allocation: {summary['models_eligible_for_shared_free_neuron_pool']}",
        "",
        "## Important billing interpretation",
        "",
        "- Workers AI has a shared daily allocation of 10,000 Neurons.",
        "- It is shared across models; it is not 10,000 Neurons per model.",
        "- Models requiring paid billing are marked separately.",
        "- Catalog presence does not prove that inference is enabled for this account.",
        "- This auditor sends no inference requests and does not consume Neurons.",
        "",
        "## Priority candidates",
        "",
        "| Model | Candidate groups | Billing status | Price in tokens |",
        "|---|---|---|---|",
    ]

    for r in records:
        groups = r["priority_groups"] or "-"
        price = r["price_tokens"] or "Not found"
        lines.append(
            f"| `{r['model_id']}` | {groups} | {r['billing_status']} | {price} |"
        )

    lines.extend([
        "",
        "## Official sources",
        "",
        f"- Pricing: {PRICING_URL}",
        "- Model catalog API: https://developers.cloudflare.com/api/ai/models/methods/list/",
        "",
        "## Limitations",
        "",
        "Persian suitability is only a candidate heuristic. Run a separately approved "
        "benchmark before selecting production models. This report does not verify "
        "account-level inference permissions, capacity, or live model responses.",
    ])
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    print("Danory Cloudflare AI Intelligence Auditor V2")
    print("Mode: READ-ONLY (no inference calls)")
    print("Fetching authenticated account model catalog...")

    models = fetch_catalog()
    print(f"Catalog models received: {len(models)}")

    print("Fetching official Cloudflare pricing documentation...")
    pricing_md = fetch_pricing_markdown()
    prices, paid_models = parse_pricing(pricing_md)

    records = [
        build_record(model, prices, paid_models)
        for model in models
        if get_model_id(model)
    ]
    records.sort(key=lambda r: (
        0 if r["priority_groups"] else 1,
        r["model_id"].lower(),
    ))

    summary = make_summary(records, paid_models, pricing_md)
    write_outputs(records, summary, paid_models)

    print("\nAudit complete.")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\nFiles:")
    print(" - reports/cloudflare_models_v2.csv")
    print(" - reports/cloudflare_audit_v2.json")
    print(" - reports/cloudflare_audit_v2.md")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
