"""Validation shared by the bot's model-assisted review jobs."""

import json


def completed_output_text(response):
    """Treat non-final responses and refusals as a failed batch."""
    if response.status != "completed":
        return None
    if any(
        part.type == "refusal"
        for item in response.output
        if item.type == "message"
        for part in item.content
    ):
        return None
    return response.output_text or None


def parse_whitelist_batch(text, expected_ids):
    """Require an explicit result for every message, with no unknown IDs."""
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate message ID in whitelist result")
            result[key] = value
        return result

    result = json.loads(text, object_pairs_hook=unique_keys)
    if not isinstance(result, dict) or result.keys() != set(expected_ids):
        raise ValueError("Whitelist result did not cover exactly the submitted messages")
    for entries in result.values():
        if not isinstance(entries, list) or any(
            not isinstance(entry, str)
            or not entry
            or entry != entry.strip()
            or len(entry.splitlines()) != 1
            or not entry.isprintable()
            for entry in entries
        ):
            raise ValueError("Whitelist result contained an invalid entry")
    return result


def parse_name_rejections(text, submitted_names):
    """Check the existing rejection-list contract before applying decisions."""
    result = json.loads(text)
    submitted = set(submitted_names)
    seen = set()
    if not isinstance(result, list):
        raise ValueError("Expected a list of rejected names")
    for entry in result:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("name"), str)
            or entry["name"] not in submitted
            or entry["name"] in seen
            or not isinstance(entry.get("reason"), str)
            or not entry["reason"].strip()
        ):
            raise ValueError("Invalid rejection or name outside the reviewed page")
        seen.add(entry["name"])
    return result
