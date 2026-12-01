"""Shape of the gateway's rotation state file, shared with the offline admin.

Standard library only: the admin imports this from its release directory.
"""

STATE_VERSION = 1
MODEL_FAMILIES = ("default", "fable")


class NewerStateVersion(Exception):
    """The file was written by a newer release. Leave it in place and refuse to use it."""

    def __init__(self, version: int):
        super().__init__(f"state version {version} is newer than {STATE_VERSION}")
        self.version = version


def number(value) -> bool:
    return type(value) in (int, float) and -1e15 < value < 1e15


def check_state(state) -> None:
    """Raise NewerStateVersion for a newer file, ValueError for one the gateway quarantines."""
    if not isinstance(state, dict):
        raise ValueError("not a JSON object")
    version = state.get("version")
    if type(version) is int and version > STATE_VERSION:
        raise NewerStateVersion(version)
    if (not isinstance(state.get("accounts"), dict)
            or any(not isinstance(info, dict) for info in state["accounts"].values())
            or not isinstance(state.get("events"), list)
            or any(not isinstance(event, dict) for event in state["events"])):
        raise ValueError("invalid accounts or events")
    if state.get("active_account") is not None and not isinstance(state["active_account"], str):
        raise ValueError("invalid active account")
    for info in state["accounts"].values():
        claims = info.get("claims", {})
        blocks = info.get("blocks_by_family", {})
        learned = info.get("learned_claims", {})
        if (not isinstance(claims, dict)
                or any(not isinstance(reading, dict) or any(
                    field in reading and not number(reading[field])
                    for field in ("reset", "utilization", "recheck_at")) for reading in claims.values())
                or not isinstance(blocks, dict)
                or any(not isinstance(block, dict) or not number(block.get("until"))
                       for block in blocks.values())
                or not isinstance(learned, dict)
                or any(not isinstance(ids, list) or any(not isinstance(claim, str) for claim in ids)
                       for ids in learned.values())
                or not isinstance(info.get("last_success_claims", {}), dict)
                or not number(info.get("last_seen", 0))
                or type(info.get("auth_failed", False)) is not bool
                or any(not number(info.get(field, 0)) or info.get(field, 0) < 0
                       for field in ("last_401_at", "auth_failed_since", "last_auth_success_at"))
                or any(type(info.get(field, 0)) is not int or info.get(field, 0) < 0
                       for field in ("auth_failures", "answers_without_quota_headers"))):
            raise ValueError("invalid account readings")
    audit_claim_ids = state.get("audit_claim_ids", {})
    if not isinstance(audit_claim_ids, dict) or any(not isinstance(ids, dict) for ids in audit_claim_ids.values()):
        raise ValueError("invalid audit claim IDs")
    if "version" in state and (type(version) is not int or version != STATE_VERSION):
        raise ValueError("unsupported state version")
    if "routes" in state or "version" in state:
        routes = state.get("routes")
        if (not isinstance(routes, dict) or not all(f in routes for f in MODEL_FAMILIES)
                or any(not isinstance(route, dict) or not isinstance(route.get("active_account"), str)
                       for route in routes.values())):
            raise ValueError("invalid routes")
