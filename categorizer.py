import json
import os
from anthropic import Anthropic

CONFIDENCE_THRESHOLD = 0.70

CATEGORIES = [
    "Software & Subscriptions",
    "Office Supplies & Equipment",
    "Travel & Transport",
    "Meals & Entertainment",
    "Professional Services",
    "Marketing & Advertising",
    "Telecommunications",
    "Banking & Finance",
    "Retail & Shopping",
    "Utilities",
    "Healthcare",
    "Education & Training",
    "Insurance",
    "Groceries",
    "Fuel",
    "Government & Taxes",
    "Other Business",
    "Personal",
    "Unknown",
]

_SYSTEM = """You are a financial analyst categorizing merchant names from bank statements.
Your job: identify the merchant, what they do, and whether their transactions are
likely to be tax-deductible business expenses for a self-employed person or small business.

Respond ONLY with a valid JSON array. No markdown, no explanation outside the JSON."""


def _build_prompt(merchants):
    items = "\n".join(f"- {m}" for m in merchants)
    return f"""Analyze each bank statement merchant entry below and return a JSON array.

Merchants:
{items}

For each merchant return an object with EXACTLY these keys:
  raw_name            - the exact merchant string I gave you
  clean_name          - human-readable business name (e.g. "Netflix", "Uber Eats")
  category            - one of: {json.dumps(CATEGORIES)}
  business_type       - 1-2 sentences on what the business does
  tax_deductible_likely - true if typically a business expense, false if personal
  confidence          - float 0.0-1.0 reflecting how certain you are
  reasoning           - one sentence explaining the tax deductibility call

Rules:
- If the merchant is clearly personal (supermarket, clothing, personal entertainment) → false
- If it is clearly business (software, cloud, professional services, office supplies) → true
- Meals & entertainment → true only if clearly a client/work meal context is plausible
- When in doubt, lean toward false and lower confidence
- Return ONLY the JSON array."""


def _parse_response(text):
    text = text.strip()
    # Strip markdown fences if present
    if text.startswith("```"):
        parts = text.split("```")
        # Take the content between fences
        text = parts[1] if len(parts) >= 2 else text
        if text.lower().startswith("json"):
            text = text[4:]
    return json.loads(text.strip())


def categorize_merchants_batch(merchant_keys, api_key=None):
    """
    Send merchant keys to Claude Haiku in batches of 25.
    Returns a list of result dicts, one per merchant.
    """
    key = api_key or os.getenv("ANTHROPIC_API_KEY")
    if not key:
        raise ValueError("Anthropic API key not set. Add it in Settings.")

    client = Anthropic(api_key=key)
    results = []
    batch_size = 25

    for i in range(0, len(merchant_keys), batch_size):
        batch = merchant_keys[i: i + batch_size]
        try:
            response = client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=4096,
                system=_SYSTEM,
                messages=[{"role": "user", "content": _build_prompt(batch)}],
            )
            parsed = _parse_response(response.content[0].text)
            # Ensure every item has required fields
            for item in parsed:
                item.setdefault('confidence', 0.0)
                item['low_confidence'] = item['confidence'] < CONFIDENCE_THRESHOLD
            results.extend(parsed)

        except (json.JSONDecodeError, IndexError) as e:
            for m in batch:
                results.append(_error_result(m, f"Parse error: {e}"))
        except Exception as e:
            for m in batch:
                results.append(_error_result(m, str(e)))

    return results


def _error_result(raw_name, reason):
    return {
        "raw_name": raw_name,
        "clean_name": raw_name,
        "category": "Unknown",
        "business_type": "Could not determine",
        "tax_deductible_likely": False,
        "confidence": 0.0,
        "reasoning": reason,
        "low_confidence": True,
    }


def categorize_and_save(api_key=None):
    """
    Fetch all uncategorized merchants from the DB, run them through Claude,
    and persist the results. Returns a summary dict.
    """
    from database import get_uncategorized_merchants, upsert_merchant

    uncategorized = get_uncategorized_merchants()
    if not uncategorized:
        return {"categorized": 0, "low_confidence": 0, "errors": 0}

    keys = [m["key"] for m in uncategorized]
    results = categorize_merchants_batch(keys, api_key=api_key)

    categorized = low_conf = errors = 0
    for r in results:
        try:
            upsert_merchant(
                key=r["raw_name"],
                clean_name=r.get("clean_name"),
                category=r.get("category"),
                business_type=r.get("business_type"),
                tax_deductible=1 if r.get("tax_deductible_likely") else 0,
                confidence_score=r.get("confidence", 0.0),
                low_confidence=1 if r.get("low_confidence") else 0,
            )
            categorized += 1
            if r.get("low_confidence"):
                low_conf += 1
        except Exception:
            errors += 1

    return {"categorized": categorized, "low_confidence": low_conf, "errors": errors}
