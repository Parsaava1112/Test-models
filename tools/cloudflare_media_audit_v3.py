import os
import re
import json
import csv
import html
import time
import hashlib
import urllib.request
import urllib.parse
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

ACCOUNT_ID = os.environ["CLOUDFLARE_ACCOUNT_ID"]
API_TOKEN = os.environ["CLOUDFLARE_API_TOKEN"]

BASE_API = (
    f"https://api.cloudflare.com/client/v4/accounts/"
    f"{ACCOUNT_ID}/ai/models/search"
)

WORKERS_PRICING = (
    "https://developers.cloudflare.com/workers-ai/"
    "platform/pricing/index.md"
)

UNIFIED_CATALOG = "https://developers.cloudflare.com/ai/models/"

FREE_NEURONS = 10000
PAID_RATE = 0.011

OUTPUT = Path("reports")

USER_AGENT = "Danory-Media-Auditor/3.0"

MEDIA_TERMS = {
    "image": [
        "text-to-image",
        "image-to-image",
        "image generation",
        "image editing",
        "image-to-text",
        "image classification",
    ],
    "video": [
        "text-to-video",
        "image-to-video",
        "video generation",
        "video-to-video",
    ],
    "audio": [
        "text-to-speech",
        "speech-to-text",
        "automatic speech recognition",
        "audio generation",
        "audio-to-text",
        "voice activity detection",
        "music generation",
        "sound effects",
        "text-to-audio",
    ],
}


def get(url, headers=None):
    request_headers = {
        "User-Agent": USER_AGENT,
    }

    if headers:
        request_headers.update(headers)

    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url,
                headers=request_headers
            )

            with urllib.request.urlopen(
                req,
                timeout=45
            ) as response:
                return response.read()

        except Exception:
            if attempt == 2:
                raise

            time.sleep(2 ** attempt)


def clean(text):
    text = html.unescape(text)
    text = re.sub(r"<script.*?</script>", "", text,
                  flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", "", text,
                  flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def get_account_models():
    models = {}
    page = 1

    while page <= 100:

        query = urllib.parse.urlencode({
            "page": page,
            "per_page": 100,
            "hide_experimental": "true",
        })

        data = get(
            BASE_API + "?" + query,
            {
                "Authorization": f"Bearer {API_TOKEN}",
                "Accept": "application/json",
            }
        )

        payload = json.loads(data)

        if not payload.get("success"):
            raise RuntimeError(
                json.dumps(payload.get("errors", []))
            )

        batch = payload.get("result", [])

        if isinstance(batch, dict):
            batch = (
                batch.get("models")
                or batch.get("items")
                or []
            )

        if not batch:
            break

        for model in batch:
            mid = (
                model.get("name")
                or model.get("id")
                or model.get("model_id")
            )

            if mid:
                models[mid] = model

        if len(batch) < 100:
            break

        page += 1

    return models


def get_pricing():
    content = get(WORKERS_PRICING).decode(
        "utf-8",
        errors="replace"
    )

    prices = {}

    for line in content.splitlines():

        if not line.strip().startswith("|"):
            continue

        cells = [
            clean(x)
            for x in line.strip().strip("|").split("|")
        ]

        if len(cells) < 3:
            continue

        model_id = cells[0]

        if model_id.startswith("@cf/"):
            prices[model_id] = {
                "usd": cells[1],
                "neurons": cells[2],
            }

    match = re.search(
        r"Some models require a paid billing method\."
        r"(.*?)(?:\n## |\Z)",
        content,
        flags=re.I | re.S
    )

    paid_models = set()

    if match:
        paid_models = set(
            re.findall(
                r"`(@cf/[^`]+)`",
                match.group(1)
            )
        )

    return prices, paid_models, content


def get_task(model):
    task = model.get("task", {})

    if isinstance(task, dict):
        return " ".join(
            str(task.get(key, ""))
            for key in ("name", "description", "id")
        )

    return str(task)


def detect_category(task):
    text = task.lower()

    for category, terms in MEDIA_TERMS.items():
        if any(term in text for term in terms):
            return category

    return None


def classify_workers(mid, model, prices, paid_models):

    if mid in paid_models:
        return "PAID_BILLING_REQUIRED"

    if mid not in prices:
        return "PRICING_NOT_FOUND"

    return "SHARED_FREE_QUOTA_THEN_PAID"


def workers_records(models, prices, paid_models):

    records = []

    for mid, model in models.items():

        task = get_task(model)
        category = detect_category(task)

        if not category:
            continue

        pricing = prices.get(mid, {})

        records.append({
            "model_id": mid,
            "provider": "Cloudflare Workers AI",
            "category": category,
            "task": task,
            "source": "ACCOUNT_CATALOG",
            "catalog_status": "FOUND",
            "billing_status": classify_workers(
                mid,
                model,
                prices,
                paid_models
            ),
            "price": pricing.get("usd", ""),
            "neurons": pricing.get("neurons", ""),
            "free_allocation": FREE_NEURONS,
            "account_execution_verified": "NO",
            "description": model.get("description", ""),
            "documentation": "",
        })

    return records


def find_public_media_models():

    page = get(UNIFIED_CATALOG).decode(
        "utf-8",
        errors="replace"
    )

    found = {}

    # Find official Cloudflare model detail links.
    pattern = re.compile(
        r"""href=["'](/ai/models/[^"'?#]+/?)["']""",
        re.I
    )

    for match in pattern.finditer(page):

        path = match.group(1).rstrip("/")

        if path == "/ai/models":
            continue

        if path.count("/") < 3:
            continue

        # Inspect nearby catalog text for media task labels.
        start = max(0, match.start() - 700)
        end = min(len(page), match.end() + 1400)

        context = clean(page[start:end]).lower()

        category = detect_category(context)

        if not category:
            continue

        found[path] = {
            "path": path,
            "category_hint": category,
        }

    return found


def get_model_document(path):

    url = (
        "https://developers.cloudflare.com"
        + path.rstrip("/")
        + "/index.md"
    )

    try:
        return get(url).decode(
            "utf-8",
            errors="replace"
        ), url

    except Exception as exc:
        return "", f"{url} [ERROR: {exc}]"


def parse_public_model(path, metadata):

    document, url = get_model_document(path)

    if not document:
        return {
            "model_id": path,
            "provider": "Cloudflare AI Gateway",
            "category": metadata["category_hint"],
            "task": "",
            "source": "PUBLIC_CATALOG",
            "catalog_status": "FOUND_PAGE_UNAVAILABLE",
            "billing_status": "UNKNOWN",
            "price": "",
            "neurons": "",
            "free_allocation": "",
            "account_execution_verified": "NO",
            "description": "",
            "documentation": url,
        }

    model_match = re.search(
        r"Model ID\s*\n+\s*`([^`]+)`",
        document,
        re.I
    )

    model_id = (
        model_match.group(1)
        if model_match
        else path
    )

    title_match = re.search(
        r"^#\s+(.+)$",
        document,
        re.M
    )

    title = (
        title_match.group(1).strip()
        if title_match
        else ""
    )

    task_match = re.search(
        r"^#\s+.+?\n+([^\n]+)",
        document,
        re.M
    )

    task = (
        task_match.group(1).strip()
        if task_match
        else metadata["category_hint"]
    )

    category = detect_category(
        task + " " + title
    ) or metadata["category_hint"]

    third_party = bool(
        re.search(r"\bThird-party\b", document, re.I)
    )

    # Extract USD prices from the model's official
    # Cloudflare documentation.
    dollar_prices = re.findall(
        r"\$\s*[\d,]+(?:\.\d+)?"
        r"(?:\s*/\s*[\w ]+)?",
        document
    )

    has_free_statement = bool(
        re.search(
            r"\b(free tier|free of charge|"
            r"free allocation|no-cost)\b",
            document,
            re.I
        )
    )

    if third_party and dollar_prices:
        billing = "THIRD_PARTY_PAID"

    elif third_party and has_free_statement:
        billing = "EXPLICIT_FREE_STATEMENT"

    elif third_party:
        billing = "THIRD_PARTY_PRICE_UNKNOWN"

    elif dollar_prices:
        billing = "PRICE_PUBLISHED_CHECK_WORKERS_QUOTA"

    elif has_free_statement:
        billing = "EXPLICIT_FREE_STATEMENT"

    else:
        billing = "PRICE_NOT_PUBLISHED"

    return {
        "model_id": model_id,
        "provider": (
            "Third-party via Cloudflare AI Gateway"
            if third_party
            else "Cloudflare catalog"
        ),
        "category": category,
        "task": task,
        "source": "PUBLIC_CATALOG",
        "catalog_status": "FOUND",
        "billing_status": billing,
        "price": "; ".join(dict.fromkeys(dollar_prices)),
        "neurons": "",
        "free_allocation": "",
        "account_execution_verified": "NO",
        "description": title,
        "documentation": url,
    }


def build_summary(records):

    summary = {
        "generated_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "version": "3.0",

        "total_media_models": len(records),

        "categories": {},

        "billing_statuses": {},

        "safety": {
            "inference_requests": 0,
            "images_generated": 0,
            "videos_generated": 0,
            "audio_generated": 0,
            "neurons_consumed": 0,
        },

        "important": (
            "This is a catalog and pricing audit, "
            "not a live inference test. Third-party "
            "prices are provider prices, not free "
            "Workers AI quota."
        ),
    }

    for item in records:

        category = item["category"]
        status = item["billing_status"]

        summary["categories"][category] = (
            summary["categories"].get(category, 0) + 1
        )

        summary["billing_statuses"][status] = (
            summary["billing_statuses"].get(status, 0) + 1
        )

    return summary


def save_reports(records, summary):

    OUTPUT.mkdir(exist_ok=True)

    json_path = OUTPUT / "media_audit_v3.json"
    csv_path = OUTPUT / "media_audit_v3.csv"
    md_path = OUTPUT / "media_audit_v3.md"

    payload = {
        "summary": summary,
        "models": records,
    }

    json_path.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    fields = [
        "model_id",
        "provider",
        "category",
        "task",
        "source",
        "catalog_status",
        "billing_status",
        "price",
        "neurons",
        "free_allocation",
        "account_execution_verified",
        "description",
        "documentation",
    ]

    with csv_path.open(
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=fields
        )

        writer.writeheader()
        writer.writerows(records)

    lines = [
        "# Danory Media Auditor V3",
        "",
        f"Generated: {summary['generated_at']}",
        "",
        f"Total media models: {len(records)}",
        "",
        "## Category summary",
        "",
    ]

    for key, value in summary["categories"].items():
        lines.append(f"- {key}: {value}")

    lines += [
        "",
        "## Billing summary",
        "",
    ]

    for key, value in summary["billing_statuses"].items():
        lines.append(f"- {key}: {value}")

    lines += [
        "",
        "## Model details",
        "",
        "| Model | Provider | Category | Billing | Price |",
        "|---|---|---|---|---|",
    ]

    for item in records:
        lines.append(
            f"| {item['model_id']} "
            f"| {item['provider']} "
            f"| {item['category']} "
            f"| {item['billing_status']} "
            f"| {item['price'] or 'Unknown'} |"
        )

    lines += [
        "",
        "## Important",
        "",
        "No inference requests were sent.",
        "No images, audio, or videos were generated.",
        "Third-party provider pricing is separate "
        "from Workers AI free allocation.",
    ]

    md_path.write_text(
        "\n".join(lines),
        encoding="utf-8"
    )

    return json_path, csv_path, md_path


def main():

    print("=" * 55)
    print("DANORY MEDIA AUDITOR V3")
    print("READ ONLY - ZERO INFERENCE")
    print("=" * 55)

    print("\n[1] Downloading account model catalog...")

    models = get_account_models()

    print(f"Found {len(models)} account models")

    print("\n[2] Downloading official Workers AI pricing...")

    prices, paid_models, pricing_document = get_pricing()

    print(f"Pricing entries: {len(prices)}")
    print(f"Paid-only models: {len(paid_models)}")

    print("\n[3] Checking account media models...")

    records = workers_records(
        models,
        prices,
        paid_models
    )

    print(f"Account media models: {len(records)}")

    print("\n[4] Discovering public media models...")

    public_models = find_public_media_models()

    print(f"Public media pages found: {len(public_models)}")

    existing = {
        item["model_id"]
        for item in records
    }

    for index, (path, metadata) in enumerate(
        public_models.items(),
        start=1
    ):

        print(
            f"[{index}/{len(public_models)}] {path}"
        )

        item = parse_public_model(
            path,
            metadata
        )

        if item["model_id"] not in existing:
            records.append(item)
            existing.add(item["model_id"])

        time.sleep(0.15)

    records.sort(
        key=lambda x: (
            x["category"],
            x["provider"],
            x["model_id"]
        )
    )

    print("\n[5] Building reports...")

    summary = build_summary(records)

    paths = save_reports(
        records,
        summary
    )

    print("\nAUDIT COMPLETE")

    print(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2
        )
    )

    print("\nGenerated files:")

    for path in paths:
        print(path)


if __name__ == "__main__":
    main()
