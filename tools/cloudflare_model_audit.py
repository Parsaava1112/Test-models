import os
import json
import csv
import urllib.request
import urllib.parse
from datetime import datetime, timezone

ACCOUNT_ID = os.environ["CLOUDFLARE_ACCOUNT_ID"]
API_TOKEN = os.environ["CLOUDFLARE_API_TOKEN"]

BASE = (
    f"https://api.cloudflare.com/client/v4/accounts/"
    f"{ACCOUNT_ID}/ai/models/search"
)

# مدل‌هایی که طبق مستندات Cloudflare به پلن پولی نیاز دارند.
PAID_REQUIRED = {
    "@cf/moonshotai/kimi-k2.6",
    "@cf/moonshotai/kimi-k2.7-code",
    "@cf/zai-org/glm-5.2",
    "@cf/zai-org/glm-5.3",
    "@cf/zai-org/glm-5.3-flash",
    "@cf/deepseek-ai/deepseek-v4-flash-0731",
    "@cf/deepseek-ai/deepseek-v4-pro-0813",
}

# مدل‌های انتخابی پروژه
PRIORITY_MODELS = {
    "chat": [
        "@cf/deepseek-ai/deepseek-v4.1-flash-1017",
        "@cf/google/gemma-4-26b-a4b-it",
        "@cf/openai/gpt-oss-120b",
        "@cf/zai-org/glm-4.7-flash",
        "@cf/qwen/qwq-32b",
    ],
    "image": [
        "@cf/black-forest-labs/flux-1-schnell",
    ],
    "speech": [
        "@cf/myshell-ai/melotts",
        "@cf/deepgram/aura-2-en",
        "@cf/openai/whisper-large-v3-turbo",
        "@cf/deepgram/nova-3",
    ],
    "embedding": [
        "@cf/google/embeddinggemma-300m",
        "@cf/baai/bge-base-en-v1.5",
    ],
}

# مدل‌های رسانه‌ای که نباید رایگان فرض شوند.
EXTERNAL_MODELS = {
    "music": [
        "elevenlabs/music-v2",
    ],
    "sound_effects": [
        "elevenlabs/eleven-text-to-sound-v3",
    ],
    "video": [
        "lightricks/ltx-2-3-fast",
        "lightricks/ltx-2-3-pro",
        "lightricks/ltx-2-5-fast",
        "black-forest-labs/flux-3-video",
        "xai/grok-imagine-video",
        "google/gemini-omni-flash",
    ],
}


def api_get(page):
    params = urllib.parse.urlencode({
        "page": page,
        "per_page": 100,
        "hide_experimental": "true",
    })

    request = urllib.request.Request(
        f"{BASE}?{params}",
        headers={
            "Authorization": f"Bearer {API_TOKEN}",
            "Accept": "application/json",
        }
    )

    with urllib.request.urlopen(request, timeout=45) as response:
        data = json.loads(response.read())

    if not data.get("success"):
        raise RuntimeError(str(data.get("errors")))

    return data.get("result", [])


def get_all_models():
    models = []
    page = 1

    while True:
        batch = api_get(page)

        if not batch:
            break

        models.extend(batch)

        if len(batch) < 100:
            break

        page += 1

        if page > 100:
            raise RuntimeError("Pagination limit reached")

    return models


def model_id(model):
    return (
        model.get("name")
        or model.get("id")
        or model.get("model_id")
        or ""
    )


def classify(model):
    mid = model_id(model)

    if mid in PAID_REQUIRED:
        return "PAID_REQUIRED"

    if not mid.startswith("@cf/"):
        return "UNKNOWN_BILLING"

    return "WORKERS_AI_FREE_POOL"


def main():
    print("Downloading Cloudflare model catalog...")

    models = get_all_models()

    print(f"Found {len(models)} models")

    lookup = {
        model_id(m): m
        for m in models
        if model_id(m)
    }

    report = []

    for category, ids in PRIORITY_MODELS.items():
        for mid in ids:

            model = lookup.get(mid)

            if model:
                status = classify(model)
                availability = "AVAILABLE"
                description = model.get("description", "")
            else:
                status = "UNKNOWN"
                availability = "NOT_FOUND"
                description = ""

            report.append({
                "category": category,
                "model": mid,
                "availability": availability,
                "billing": status,
                "free_daily_pool": (
                    "YES - shared 10000 Neurons"
                    if status == "WORKERS_AI_FREE_POOL"
                    else "NO / UNKNOWN"
                ),
                "description": description,
            })

    # تمام مدل‌های دیگر کاتالوگ را نیز ثبت می‌کنیم.
    selected = {
        item["model"] for item in report
    }

    for mid, model in lookup.items():
        if mid in selected:
            continue

        report.append({
            "category": model.get("task", "other"),
            "model": mid,
            "availability": "AVAILABLE",
            "billing": classify(model),
            "free_daily_pool": (
                "YES - shared 10000 Neurons"
                if classify(model) == "WORKERS_AI_FREE_POOL"
                else "NO / UNKNOWN"
            ),
            "description": model.get("description", ""),
        })

    # ذخیره CSV
    with open("cloudflare_models.csv", "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=report[0].keys()
        )
        writer.writeheader()
        writer.writerows(report)

    # بررسی سرویس‌های خارجی
    external = []

    for category, ids in EXTERNAL_MODELS.items():
        for mid in ids:
            external.append({
                "category": category,
                "model": mid,
                "availability": "CATALOG_NOT_VERIFIED",
                "billing": "PROVIDER_OR_UNIFIED_BILLING",
                "free_daily_pool": "NOT_INCLUDED",
                "description": (
                    "Requires separate pricing and access verification"
                ),
            })

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "workers_ai_models_found": len(models),
        "priority_models": report,
        "external_models": external,
        "important": (
            "Catalog presence does not prove account execution "
            "or free access. Workers AI uses a shared daily quota."
        ),
    }

    with open("cloudflare_audit.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("\nAudit completed.")
    print(f"Total catalog models: {len(models)}")
    print(f"Report rows: {len(report)}")

    print("\nPriority models:")

    for item in report:
        if item["model"] in selected:
            print(
                item["model"],
                "|",
                item["availability"],
                "|",
                item["billing"]
            )


if __name__ == "__main__":
    main()
