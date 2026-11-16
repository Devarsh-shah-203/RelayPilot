"""Strict parsing of untrusted model proposals; parsing never writes files."""
import json

MEMORY_START = "<AI_MEMORY>"
MEMORY_END = "</AI_MEMORY>"
DEFAULT_PATHS = {
    ".ai/plan.md", ".ai/progress.md", ".ai/discoveries.md",
    ".ai/closed-ideas.md", ".ai/cookbooks.md",
}
LEGACY_NAMES = {
    "plan": ".ai/plan.md", "progress": ".ai/progress.md",
    "discoveries": ".ai/discoveries.md", "closed_ideas": ".ai/closed-ideas.md",
    "cookbooks": ".ai/cookbooks.md",
}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


class MemoryParser:
    ALLOWED_FILES = set(LEGACY_NAMES)

    def parse(self, response, *, allowed_paths=None, max_entry_chars=20000):
        if not isinstance(response, str):
            raise TypeError("Response must be a string.")
        if len(response) > 250000:
            raise ValueError("Memory proposal exceeds the response size limit.")
        start = response.find(MEMORY_START)
        if start < 0:
            raise ValueError("Expected exactly one AI_MEMORY JSON proposal block; regenerate the response.")
        prefix = response[:start]
        if MEMORY_END in prefix:
            raise ValueError("Invalid AI_MEMORY block framing.")
        payload = response[start + len(MEMORY_START):].lstrip()
        try:
            document, end = json.JSONDecoder(object_pairs_hook=_unique_object).raw_decode(payload)
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid JSON inside AI_MEMORY: {error}") from error
        suffix = payload[end:].lstrip()
        if not suffix.startswith(MEMORY_END):
            raise ValueError("Incomplete AI_MEMORY block.")
        trailing = suffix[len(MEMORY_END):]
        if MEMORY_START in trailing or MEMORY_END in trailing:
            raise ValueError("Multiple AI_MEMORY blocks are not allowed.")
        if not isinstance(document, dict) or set(document) != {"updates"}:
            raise ValueError("AI_MEMORY must contain exactly the updates field.")
        updates = document["updates"]
        if not isinstance(updates, list) or len(updates) > 100:
            raise ValueError("Memory updates must be a list with at most 100 entries.")
        allowed = set(DEFAULT_PATHS if allowed_paths is None else allowed_paths)
        validated = []
        seen = set()
        for update in updates:
            if not isinstance(update, dict) or set(update) != {"file", "content"}:
                raise ValueError("Each memory update must contain exactly file and content.")
            name, content = update["file"], update["content"]
            if not isinstance(name, str):
                raise ValueError("Memory destination must be a registered path.")
            name = LEGACY_NAMES.get(name, name)
            if name not in allowed:
                raise ValueError(f"Unregistered, unavailable or disallowed memory destination: {name}")
            if name.casefold() in seen:
                raise ValueError(f"Duplicate memory destination in proposal: {name}")
            if not isinstance(content, str) or not content.strip() or "\x00" in content:
                raise ValueError("Memory content must be nonempty Markdown without null bytes.")
            if len(content) > max_entry_chars:
                raise ValueError(f"Memory addition is too large: {name} (limit {max_entry_chars} characters)")
            seen.add(name.casefold())
            validated.append({"file": name, "content": content.strip()})
        return validated
