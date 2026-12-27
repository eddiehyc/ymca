from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from .errors import StateError
from .models import STATE_VERSION, AppState, PlanState

API_REQUEST_ROLLING_WINDOW = timedelta(hours=1)


def load_state(path: Path) -> AppState:
    if not path.exists():
        return AppState(version=STATE_VERSION, plans={})

    raw = _load_yaml_mapping(path)
    version = _parse_int(raw.get("version", STATE_VERSION), "version")
    if version != STATE_VERSION:
        raise StateError(f"Unsupported state version {version}. Expected {STATE_VERSION}.")

    raw_plans = raw.get("plans", {})
    plans_map = _require_mapping(raw_plans, "plans")

    plans: dict[str, PlanState] = {}
    for alias, raw_plan in plans_map.items():
        alias_text = _parse_non_empty_string(alias, "plans.<alias>")
        plan_map = _require_mapping(raw_plan, f"plans.{alias_text}")
        raw_account_ids = plan_map.get("account_ids", {})
        account_ids_map = _require_mapping(raw_account_ids, f"plans.{alias_text}.account_ids")
        account_ids = {
            _parse_non_empty_string(
                account_alias, f"plans.{alias_text}.account_ids.<alias>"
            ): _parse_non_empty_string(account_id, f"plans.{alias_text}.account_ids.<id>")
            for account_alias, account_id in account_ids_map.items()
        }
        plan_id = plan_map.get("plan_id")
        if plan_id is not None:
            plan_id = _parse_non_empty_string(plan_id, f"plans.{alias_text}.plan_id")
        server_knowledge = plan_map.get("server_knowledge")
        if server_knowledge is not None:
            server_knowledge = _parse_int(server_knowledge, f"plans.{alias_text}.server_knowledge")

        knowledge_path = f"plans.{alias_text}.account_server_knowledge"
        knowledge_map = _require_mapping(
            plan_map.get("account_server_knowledge", {}), knowledge_path
        )
        account_server_knowledge = {
            _parse_non_empty_string(account_alias, f"{knowledge_path}.<alias>"): _parse_int(
                knowledge, f"{knowledge_path}.{account_alias}"
            )
            for account_alias, knowledge in knowledge_map.items()
        }

        raw_sentinel_ids = plan_map.get("sentinel_ids") or {}
        sentinel_ids_map = _require_mapping(raw_sentinel_ids, f"plans.{alias_text}.sentinel_ids")
        sentinel_ids = {
            _parse_non_empty_string(
                account_alias, f"plans.{alias_text}.sentinel_ids.<alias>"
            ): _parse_non_empty_string(
                txn_id, f"plans.{alias_text}.sentinel_ids.<txn_id>"
            )
            for account_alias, txn_id in sentinel_ids_map.items()
        }

        plans[alias_text] = PlanState(
            plan_id=plan_id,
            account_ids=account_ids,
            server_knowledge=server_knowledge,
            sentinel_ids=sentinel_ids,
            account_server_knowledge=account_server_knowledge,
        )

    return AppState(
        version=version,
        plans=plans,
        api_request_times=_parse_api_request_times(raw.get("api_request_times")),
    )


def save_state(path: Path, state: AppState) -> None:
    payload: dict[str, Any] = {
        "version": state.version,
        "plans": {
            alias: _plan_payload(plan_state)
            for alias, plan_state in state.plans.items()
        },
    }
    if state.api_request_times:
        payload["api_request_times"] = [
            _format_utc(timestamp) for timestamp in state.api_request_times
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def merge_api_request_times(
    state: AppState,
    new_times: Sequence[datetime],
    *,
    now: datetime,
) -> AppState:
    """Append ``new_times`` and drop timestamps outside the rolling hour."""
    now_utc = _as_utc(now)
    cutoff = now_utc - API_REQUEST_ROLLING_WINDOW
    kept = tuple(
        timestamp
        for timestamp in (_as_utc(item) for item in state.api_request_times)
        if timestamp >= cutoff
    )
    added = tuple(_as_utc(item) for item in new_times if _as_utc(item) >= cutoff)
    return AppState(
        version=state.version,
        plans=state.plans,
        api_request_times=(*kept, *added),
    )


def _plan_payload(plan_state: PlanState) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "plan_id": plan_state.plan_id,
        "account_ids": dict(plan_state.account_ids),
        "server_knowledge": plan_state.server_knowledge,
    }
    # Omit the sentinel map when empty so plans without local-currency tracking
    # keep the same on-disk shape they had before the feature shipped.
    if plan_state.sentinel_ids:
        payload["sentinel_ids"] = dict(plan_state.sentinel_ids)
    if plan_state.account_server_knowledge:
        payload["account_server_knowledge"] = dict(plan_state.account_server_knowledge)
    return payload


def plan_state_for(state: AppState, alias: str) -> PlanState | None:
    return state.plans.get(alias)


def upsert_plan_state(
    state: AppState,
    *,
    alias: str,
    plan_id: str,
    account_ids: Mapping[str, str],
    server_knowledge: int | None,
    sentinel_ids: Mapping[str, str] | None = None,
    account_server_knowledge: Mapping[str, int] | None = None,
) -> AppState:
    plans = dict(state.plans)
    existing = plans.get(alias)
    if sentinel_ids is None:
        merged_sentinel_ids: Mapping[str, str] = (
            dict(existing.sentinel_ids) if existing is not None else {}
        )
    else:
        merged_sentinel_ids = dict(sentinel_ids)
    if account_server_knowledge is None:
        account_server_knowledge = existing.account_server_knowledge if existing else {}
    plans[alias] = PlanState(
        plan_id=plan_id,
        account_ids=dict(account_ids),
        server_knowledge=server_knowledge,
        sentinel_ids=merged_sentinel_ids,
        account_server_knowledge=dict(account_server_knowledge),
    )
    return AppState(
        version=STATE_VERSION,
        plans=plans,
        api_request_times=state.api_request_times,
    )


def _load_yaml_mapping(path: Path) -> Mapping[str, Any]:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise StateError(f"Failed to parse state YAML at {path}: {exc}") from exc

    return _require_mapping(loaded, "state")


def _require_mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise StateError(f"{field_name} must be a mapping.")
    return value


def _parse_non_empty_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StateError(f"{field_name} must be a non-empty string.")
    return value.strip()


def _parse_int(value: Any, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise StateError(f"{field_name} must be an integer.")
    return value


def _parse_api_request_times(value: Any) -> tuple[datetime, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise StateError("api_request_times must be a list.")
    return tuple(
        _parse_utc_datetime(item, f"api_request_times[{index}]")
        for index, item in enumerate(value)
    )


def _parse_utc_datetime(value: Any, field_name: str) -> datetime:
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str) or not value.strip():
        raise StateError(f"{field_name} must be an ISO-8601 timestamp.")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise StateError(f"{field_name} must be an ISO-8601 timestamp.") from exc
    return _as_utc(parsed)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _format_utc(value: datetime) -> str:
    return _as_utc(value).isoformat().replace("+00:00", "Z")
