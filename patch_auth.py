import os
from pathlib import Path

# ── 1. Patch review_router.py ──────────────────────────────────────────────
router_path = Path("app/routers/review_router.py")
text = router_path.read_text(encoding="utf-8")

# 1a. Add `import os` at the top of the import block (if not already there)
if "\nimport os\n" not in text:
    anchor = "from datetime import datetime\n"
    assert anchor in text, "import anchor not found"
    text = text.replace(anchor, "import os\n" + anchor, 1)

# 1b. Replace get_current_reviewer
start = text.find("def get_current_reviewer(")
end   = text.find("\n\n@router.get(", start)
assert start != -1 and end != -1, "get_current_reviewer markers not found"

new_auth = '''_API_KEY_CACHE: dict[str, str] | None = None


def _load_api_keys() -> dict[str, str]:
    """Parse REVIEWER_API_KEYS='token1:alice,token2:bob' into {token: reviewer_id}."""
    raw = os.environ.get("REVIEWER_API_KEYS", "")
    parsed: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" not in entry:
            raise RuntimeError(
                f"REVIEWER_API_KEYS entry malformed: {entry!r}. "
                "Expected 'token:reviewer_id' pairs separated by commas."
            )
        token, reviewer_id = entry.split(":", 1)
        token, reviewer_id = token.strip(), reviewer_id.strip()
        if not token or not reviewer_id:
            raise RuntimeError(
                f"REVIEWER_API_KEYS entry has empty token or reviewer_id: {entry!r}"
            )
        parsed[token] = reviewer_id
    return parsed


def get_current_reviewer(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> str:
    """
    Validates `Authorization: Bearer <token>` against REVIEWER_API_KEYS.
    Returns the reviewer_id associated with the token — this is what gets
    recorded in human_review_decisions.reviewer_id, so it's an authoritative
    identity, not a client-supplied header value.
    """
    global _API_KEY_CACHE
    if _API_KEY_CACHE is None:
        _API_KEY_CACHE = _load_api_keys()
        if not _API_KEY_CACHE:
            raise RuntimeError(
                "REVIEWER_API_KEYS is empty. Add it to .env, e.g. "
                "REVIEWER_API_KEYS='devtoken:alice'"
            )

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header. Expected 'Bearer <token>'.",
        )

    token = authorization[len("Bearer "):].strip()
    reviewer_id = _API_KEY_CACHE.get(token)
    if reviewer_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API token.",
        )
    return reviewer_id
'''

text = text[:start] + new_auth + text[end:]
router_path.write_text(text, encoding="utf-8")
print(f"review_router.py patched. size={router_path.stat().st_size}")
print(f"  'Bearer ' occurrences: {text.count('Bearer ')} (expect 2: 1 check + 1 strip)")

# ── 2. Append REVIEWER_API_KEYS to .env (idempotent) ───────────────────────
env_path = Path(".env")
env_content = env_path.read_text(encoding="utf-8")
if "REVIEWER_API_KEYS" not in env_content:
    env_content = (
        env_content.rstrip()
        + "\n\n"
        + "# Reviewer API tokens (Authorization: Bearer <token>). Format: token1:alice,token2:bob\n"
        + "REVIEWER_API_KEYS=dev-alice-token:alice,dev-bob-token:bob\n"
    )
    env_path.write_text(env_content, encoding="utf-8")
    print("Appended REVIEWER_API_KEYS to .env")
else:
    print("REVIEWER_API_KEYS already present in .env — not modified")

# ── 3. Populate .env.example ───────────────────────────────────────────────
Path(".env.example").write_text(
    """# PostgreSQL connection string. Adjust user, password, host, port, database name.
DATABASE_URL=postgresql://postgres:CHANGE_ME@localhost:5432/risk_triage

# OpenAI API key. Get one at https://platform.openai.com/api-keys
OPENAI_API_KEY=sk-proj-CHANGE_ME

# Reviewer authentication tokens. Comma-separated 'token:reviewer_id' pairs.
# For dev, simple strings are fine. For production, generate a random token per
# reviewer, e.g. via: python -c "import secrets; print(secrets.token_hex(24))"
REVIEWER_API_KEYS=dev-alice-token:alice,dev-bob-token:bob
""",
    encoding="utf-8",
)
print(f".env.example populated. size={Path('.env.example').stat().st_size}")