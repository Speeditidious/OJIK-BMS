"""Shared matching rules for client-specific course hashes."""

from typing import Any

from app.utils.client_types import judgment_family


def course_stage_count(course: Any) -> int:
    """Count stages even when only one hash family is available."""
    return max(len(course.md5_list or ()), len(course.sha256_list or ()))


def course_hash_key(course: Any, client_type: str) -> str | None:
    """Build the ordered key only if the client's entire stage list is known."""
    family = judgment_family(client_type)
    if family == "lr2":
        hashes = course.md5_list or ()
    elif family == "beatoraja":
        hashes = course.sha256_list or ()
    else:
        return None
    if not hashes or len(hashes) != course_stage_count(course) or not all(hashes):
        return None
    return "".join(hashes)


def match_course_hash_key(stored_hash, key: str, client_type: str):
    """Match an ordered key against a score hash or a SQL score hash column."""
    if client_type == "lr2":
        if isinstance(stored_hash, str):
            return stored_hash.endswith(key)
        # Match the key literally in SQL, like the in-memory check.
        return stored_hash.endswith(key, autoescape=True)
    return stored_hash == key


def course_matches_hash(course: Any, stored_hash: str, client_type: str) -> bool:
    """Check whether a score hash identifies this client's ordered course."""
    key = course_hash_key(course, client_type)
    return bool(key and stored_hash and match_course_hash_key(stored_hash, key, client_type))
