"""Setup-wizard endpoints (admin only, cache/config only - never a bank call).

* ``GET/PUT /api/finance_dashboard/setup``                     wizard state (Einrichtung)
  (the household-plan wizard lives in ``plan_wizard.py`` / ``api/plan_wizard.py``)
* ``GET /api/finance_dashboard/setup/payday_suggestions``      per-person payday hints
* ``GET/POST /api/finance_dashboard/setup/pot_suggestions``    pots from history
* ``GET/POST /api/finance_dashboard/setup/plan_prefill``       plan positions from contracts
* ``GET/POST /api/finance_dashboard/setup/goals``              savings goals (list / add)
* ``DELETE /api/finance_dashboard/setup/goals/{goal_id}``      remove a goal
* ``GET/PUT /api/finance_dashboard/setup/points``              points hand-off helper
* ``GET/PUT /api/finance_dashboard/setup/split``               split shares: per category, custom model
* ``GET/PUT /api/finance_dashboard/setup/ai``                  AI provider, key, budget, results
* ``POST /api/finance_dashboard/setup/ai/test``                one test call (made-up merchant)
"""

from __future__ import annotations

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.util import dt as dt_util

from .. import ai_provider as ai
from .. import plan_prefill as prefill
from .. import points_target as pts
from .. import savings_goals as goals_mod
from .. import setup_wizard as wiz
from ..account_identity import account_key
from ..const import (
    DEFAULT_CATEGORIES,
    DOMAIN,
    OPT_BENCHMARK_POSTCODE,
    OPT_BENCHMARK_STATE,
    OPT_CATEGORY_OVERRIDES,
    OPT_CUSTOM_RATIOS,
    SPLIT_MODEL_POOLED_EQUAL,
)
from ..contracts import async_get_store as async_get_contract_store
from ..contracts import Contract, build_contracts, own_account_names
from ..household import (
    configured_split_model,
    validate_category_overrides,
    validate_custom_ratios,
)
from ..household_summary import counted_transactions, owner_lookup, pending_debits
from ..life_areas import LIFE_AREAS
from ..merchants import POINT_EVERY
from ..pots import Pot
from ..storage_guard import StorageReadOnlyError
from ._helpers import _get_manager, admin_denied, read_only_response


async def _body(request: web.Request) -> dict | None:
    try:
        data = await request.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _bad(view, err: wiz.SetupError) -> web.Response:
    return view.json({"error": err.code, "detail": err.detail}, status_code=400)


def _options(manager) -> dict:
    entry = getattr(manager, "_entry", None)
    return dict(getattr(entry, "options", None) or {})


def _region(raw) -> dict | None:
    """Benchmark region from the wizard: federal state code + optional postcode."""
    if not isinstance(raw, dict):
        return None
    state = str(raw.get("state") or "").strip().upper()
    postcode = str(raw.get("postcode") or "").strip()
    code = state.removeprefix("DE-")
    if state and not (code.isalpha() and len(code) == 2):
        return None
    if postcode and not (postcode.isdigit() and len(postcode) == 5):
        return None
    return {OPT_BENCHMARK_STATE: state, OPT_BENCHMARK_POSTCODE: postcode}


async def _ai_opt_in(hass, state: dict) -> bool:
    """Categorisation consent: the per-purpose store only, never the legacy flag."""
    from .. import ai_consent

    return bool(await ai_consent.async_granted(hass, "categorize"))


async def _set_ai_opt_in(hass, state: dict, value: bool) -> None:
    """Raises ``StorageReadOnlyError`` when the consent file cannot be read."""
    from .. import ai_consent

    await ai_consent.async_set(hass, "categorize", value)
    state["ai_opt_in"] = value  # legacy mirror, grants nothing


async def _payload(hass, manager) -> dict:
    state = await wiz.async_load_state(hass)
    accounts = getattr(manager, "_accounts", []) or []
    hints = wiz.data_hints(
        manager.persons,
        accounts,
        region=bool(_options(manager).get(OPT_BENCHMARK_STATE)),
        points=bool(state["points_target"]),
    )
    return {
        "current_step": wiz.current_step(state, hints),
        "steps": wiz.effective_steps(state, hints),
        "completed": bool(state["completed"]),
        "ai_opt_in": await _ai_opt_in(hass, state),
        "points_target": state["points_target"],
        "notifications": state["notifications"],
        "persons": [
            {
                "name": str(p.get("name") or ""),
                "display_name": str(p.get("display_name") or "") or str(p.get("name") or ""),
                "payday": wiz.person_payday(p),
            }
            for p in manager.persons
        ],
        "region": {
            "state": _options(manager).get(OPT_BENCHMARK_STATE) or "",
            "postcode": _options(manager).get(OPT_BENCHMARK_POSTCODE) or "",
        },
    }


class FinanceDashboardSetupView(HomeAssistantView):
    """Wizard state: resumes until completed once."""

    url = f"/api/{DOMAIN}/setup"
    name = f"api:{DOMAIN}:setup"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        return self.json(await _payload(hass, manager))

    async def put(self, request: web.Request) -> web.Response:
        """Body (all optional): step+status, complete, ai_opt_in, notifications, paydays,
        region, nicknames ``[{person, display_name}]`` (empty display_name clears)."""
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        body = await _body(request)
        if body is None:
            return self.json({"error": "invalid_body", "detail": "Body must be a JSON object"},
                             status_code=400)
        try:
            state = wiz.apply_update(await wiz.async_load_state(hass), body)
            paydays = (
                wiz.validate_paydays(body["paydays"], manager.persons) if "paydays" in body else {}
            )
        except wiz.SetupError as err:
            return _bad(self, err)
        nicknames = None
        if "nicknames" in body:
            try:
                nicknames = wiz.validate_nicknames(body["nicknames"], manager.persons)
            except wiz.SetupError as err:
                return _bad(self, err)
        region = _region(body["region"]) if "region" in body else None
        if "region" in body and region is None:
            return self.json({"error": "invalid_region"}, status_code=400)
        if (paydays or nicknames) and getattr(manager, "demo_mode", False):
            return self.json({"error": "demo_mode"}, status_code=400)
        # After the last check, before every other write: a refused request grants
        # no consent, and a refused consent leaves nothing half-saved.
        if "ai_opt_in" in body:
            try:
                await _set_ai_opt_in(hass, state, state["ai_opt_in"])
            except StorageReadOnlyError as err:
                return read_only_response(self, err)
        if paydays:
            hass.config_entries.async_update_entry(
                manager._entry,  # noqa: SLF001
                data={
                    **manager._entry.data,  # noqa: SLF001
                    "persons": wiz.apply_paydays(manager.persons, paydays),
                },
            )
        if nicknames:
            hass.config_entries.async_update_entry(
                manager._entry,  # noqa: SLF001
                data={
                    **manager._entry.data,  # noqa: SLF001
                    "persons": wiz.apply_nicknames(manager.persons, nicknames),
                },
            )
        if region is not None:
            hass.config_entries.async_update_entry(
                manager._entry,  # noqa: SLF001
                options={**manager._entry.options, **region},  # noqa: SLF001
            )
        await wiz.async_save_state(hass, state)
        return self.json(await _payload(hass, manager))


class FinanceDashboardPaydaySuggestionsView(HomeAssistantView):
    url = f"/api/{DOMAIN}/setup/payday_suggestions"
    name = f"api:{DOMAIN}:setup_payday_suggestions"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        manager = _get_manager(request.app["hass"])
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        txs = counted_transactions(manager._transactions, manager._accounts)  # noqa: SLF001
        return self.json({"suggestions": wiz.suggest_paydays(txs, manager.persons)})


class FinanceDashboardPotSuggestionsView(HomeAssistantView):
    url = f"/api/{DOMAIN}/setup/pot_suggestions"
    name = f"api:{DOMAIN}:setup_pot_suggestions"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        manager = _get_manager(request.app["hass"])
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        txs = counted_transactions(manager._transactions, manager._accounts)  # noqa: SLF001
        net = getattr(manager, "_net_matched_refunds", None)  # refunds lower their category
        if net is not None:
            txs = await net(txs)
        today = dt_util.now().date()
        own = getattr(manager, "_classifier", None)  # the one owner chain
        return self.json(
            {
                "suggestions": wiz.suggest_pots(
                    txs,
                    manager.pots,
                    today,
                    persons=getattr(manager, "persons", None),
                    clf=own() if own is not None else None,
                )
            }
        )

    async def post(self, request: web.Request) -> web.Response:
        """Accept suggestions: ``{"accept": [{category, owner, cycle_budget, name?,
        account_keys?}]}`` (``account_keys``: account identity keys, null = all accounts)."""
        if (denied := admin_denied(self, request)) is not None:
            return denied
        manager = _get_manager(request.app["hass"])
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        body = await _body(request)
        try:
            known = {account_key(a) for a in manager._accounts}  # noqa: SLF001
            payloads = wiz.validate_pot_acceptance(body, known)
            for payload in payloads:  # validate everything before saving anything
                Pot.from_dict(payload)
            created = []
            for payload in payloads:
                created.append(await manager.async_save_pot(payload, replace=False))
        except wiz.SetupError as err:
            return _bad(self, err)
        except ValueError as err:
            return self.json({"error": "invalid_pot", "detail": str(err)}, status_code=400)
        return self.json({"ok": True, "pots": created}, status_code=201)


def _valid_owners(manager) -> set[str]:
    return {str(p.get("name")) for p in manager.persons if p.get("name")}


def _split_persons(manager) -> list[str]:
    """Persons a category share may name: the ones the split engine pays.

    With a plan these are the plan's persons (``model_from_plan``'s members);
    without one the persons on the accounts and the configured ones (the
    transaction fallback). A share for anyone else would go to no one and
    drop part of the category's cost.
    """
    plan = getattr(manager, "budget_plan", None)
    if plan is not None and not plan.is_empty() and plan.persons:
        return sorted(str(p) for p in plan.persons)
    names = set(_valid_owners(manager))
    names |= {str(a.get("person")) for a in getattr(manager, "_accounts", None) or []
              if a.get("person")}
    return sorted(names)


def _split_payload(manager) -> dict:
    options = _options(manager)
    model = configured_split_model(options)
    return {
        "split_model": model,
        # pooled_equal pays shared costs from the pool: a per-category share has no effect
        "applies": model != SPLIT_MODEL_POOLED_EQUAL,
        "persons": _split_persons(manager),
        "categories": list(LIFE_AREAS),
        "category_overrides": options.get(OPT_CATEGORY_OVERRIDES) or {},
        # the shares of the "custom" model, {person: pct}; empty = equal shares
        "custom_ratios": options.get(OPT_CUSTOM_RATIOS) or {},
    }


class FinanceDashboardSplitView(HomeAssistantView):
    """The household's own split shares (entry options).

    ``category_overrides`` ``{life_area: {person: pct}}`` and ``custom_ratios``
    ``{person: pct}`` of the "custom" split model.
    Config only: the split is recomputed from the cache on the next read.
    """

    url = f"/api/{DOMAIN}/setup/split"
    name = f"api:{DOMAIN}:setup_split"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        manager = _get_manager(request.app["hass"])
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        return self.json(_split_payload(manager))

    async def put(self, request: web.Request) -> web.Response:
        """Body ``{"category_overrides"?, "custom_ratios"?}``; a key sent replaces its
        whole mapping, a key left out stays as it is."""
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        body = await _body(request)
        checks = {
            OPT_CATEGORY_OVERRIDES: validate_category_overrides,
            OPT_CUSTOM_RATIOS: validate_custom_ratios,
        }
        if not isinstance(body, dict) or not any(key in body for key in checks):
            return self.json({"error": "invalid_body"}, status_code=400)
        persons = _split_persons(manager)
        changed: dict = {}
        for key, check in checks.items():
            if key not in body:
                continue
            try:
                changed[key] = check(body[key], persons)
            except ValueError as err:
                return self.json({"error": f"invalid_{key}", "detail": str(err)}, status_code=400)
        hass.config_entries.async_update_entry(
            manager._entry,  # noqa: SLF001
            options={**manager._entry.options, **changed},  # noqa: SLF001
        )
        return self.json(_split_payload(manager))


async def _link_contracts(hass, manager, links: dict[str, str]) -> None:
    """Link each contract to the plan position made from it, so its bookings count there.

    The positions are saved already: a contract file that cannot be written
    only leaves the words of the position's name to find its bookings.
    """
    if not links:
        return
    store = await async_get_contract_store(hass)
    if not getattr(store, "writable", True):
        return
    for series_id, position_id in links.items():
        contract = Contract.from_dict(series_id, store.get(series_id).to_dict())  # a copy
        contract.apply({"plan_position_id": position_id})
        store.contracts[series_id] = contract
    await store.async_save()
    refresh = getattr(manager, "_async_refresh_contract_categories", None)
    if refresh is not None:
        await refresh()


class FinanceDashboardPlanPrefillView(HomeAssistantView):
    """Propose plan positions from detected contracts; accept the confirmed subset."""

    url = f"/api/{DOMAIN}/setup/plan_prefill"
    name = f"api:{DOMAIN}:setup_plan_prefill"
    requires_auth = True

    @staticmethod
    async def _proposals(hass, manager) -> list[dict]:
        cached = getattr(type(manager), "async_contracts", None)  # the memoised list
        if cached is not None:
            contracts = await manager.async_contracts()
        else:
            store = await async_get_contract_store(hass)
            txns = counted_transactions(manager._transactions, manager._accounts)  # noqa: SLF001
            txns += pending_debits(manager._transactions)  # noqa: SLF001
            contracts = build_contracts(
                txns,
                store,
                own_names=own_account_names(manager._accounts),  # noqa: SLF001
                owner_of=owner_lookup(manager),
            )
            await store.async_save_if_changed()
        return prefill.propose_positions(contracts, manager.budget_plan.positions)

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        return self.json({"proposals": await self._proposals(hass, manager)})

    async def post(self, request: web.Request) -> web.Response:
        """``{"accept": [{series_id, name?, owner?, amount?, category?}]}`` -> 201."""
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        if getattr(manager, "demo_mode", False):
            return self.json({"error": "demo_mode"}, status_code=400)
        body = await _body(request)
        try:
            positions = prefill.validate_acceptance(
                body, await self._proposals(hass, manager), _valid_owners(manager)
            )
        except prefill.PrefillError as err:
            return self.json({"error": err.code, "detail": err.detail}, status_code=400)
        existing = {p.id for p in manager.budget_plan.positions}
        created, skipped = [], []
        links: dict[str, str] = {}  # series id -> the position made from it
        try:
            # one position per accepted item, in its order (validate_acceptance)
            for item, pos in zip(body["accept"], positions, strict=True):
                if pos.id in existing:
                    skipped.append(pos.id)  # never overwrite a plan position the user has
                    continue
                made = await manager.async_set_cost_position(pos.to_dict())
                created.append(made)
                links[str(item["series_id"])] = made["id"]
        except StorageReadOnlyError as err:
            return read_only_response(self, err)
        await _link_contracts(hass, manager, links)
        return self.json({"ok": True, "created": created, "skipped": skipped}, status_code=201)


class FinanceDashboardGoalsView(HomeAssistantView):
    url = f"/api/{DOMAIN}/setup/goals"
    name = f"api:{DOMAIN}:setup_goals"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        if not _get_manager(hass):
            return self.json({"error": "Not configured"}, status_code=404)
        return self.json({"goals": await goals_mod.async_get_goals(hass)})

    async def post(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        body = await _body(request)
        try:
            goal = await goals_mod.async_add_goal(hass, body, _valid_owners(manager))
        except goals_mod.GoalError as err:
            return self.json({"error": err.code, "detail": err.detail}, status_code=400)
        return self.json({"ok": True, "goal": goal}, status_code=201)


class FinanceDashboardGoalView(HomeAssistantView):
    url = f"/api/{DOMAIN}/setup/goals/{{goal_id}}"
    name = f"api:{DOMAIN}:setup_goal"
    requires_auth = True

    async def delete(self, request: web.Request, goal_id: str) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        if not _get_manager(hass):
            return self.json({"error": "Not configured"}, status_code=404)
        if not await goals_mod.async_remove_goal(hass, goal_id):
            return self.json({"error": "not_found"}, status_code=404)
        return self.json({"ok": True})


class FinanceDashboardPointsView(HomeAssistantView):
    """Optional helper entity that is incremented per awarded point."""

    url = f"/api/{DOMAIN}/setup/points"
    name = f"api:{DOMAIN}:setup_points"
    requires_auth = True

    @staticmethod
    async def _view(hass, manager, user_id: str | None = None) -> dict:
        state = await wiz.async_load_state(hass)
        mem = getattr(manager, "_memory", None)
        return {
            "entity_id": state["points_target"],
            "event": pts.EVENT_POINTS_AWARDED,
            "every": POINT_EVERY,
            "answered_total": mem.answered_of(manager._answerer(user_id)) if mem else 0,  # the viewer's own count
        }

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        return self.json(await self._view(hass, manager, request["hass_user"].id))

    async def put(self, request: web.Request) -> web.Response:
        """``{"entity_id": "counter.x" | "input_number.x" | ""}`` ("" clears)."""
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        body = await _body(request)
        if body is None or "entity_id" not in body:
            return self.json(
                {"error": "invalid_body", "detail": "entity_id required"}, status_code=400
            )
        try:
            target = pts.validate_target(hass, body["entity_id"])
        except pts.PointsTargetError as err:
            return self.json({"error": err.code, "detail": err.detail}, status_code=400)
        state = await wiz.async_load_state(hass)
        state["points_target"] = target
        await wiz.async_save_state(hass, state)
        return self.json(await self._view(hass, manager, request["hass_user"].id))


def _forget_ai_refusals(manager) -> None:
    """The provider may accept now what it refused: those merchants are asked again."""
    forget = getattr(manager, "forget_ai_refusals", None)
    if forget is not None:
        forget()


def _ai_usable(hass, cfg: dict, manager) -> bool:
    creds = getattr(manager, "_credential_manager", None)
    return ai.provider_usable(
        cfg,
        has_key=bool(ai.read_key(cfg, creds)),
        has_ai_task=hass.services.has_service("ai_task", "generate_data"),
        has_conversation=ai.conversation_agent_safe(hass, cfg["ha_agent"]),
    )


class FinanceDashboardAiTestView(HomeAssistantView):
    """One test call with a made-up merchant - no bank data, counts as one AI call."""

    url = f"/api/{DOMAIN}/setup/ai/test"
    name = f"api:{DOMAIN}:setup_ai_test"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        state = await wiz.async_load_state(hass)
        cfg = await ai.async_load_config(hass)
        result = await ai.async_test(
            hass,
            credentials=getattr(manager, "_credential_manager", None),
            opt_in=await _ai_opt_in(hass, state),
            categories=[c for c in DEFAULT_CATEGORIES if c not in ai.NEVER_AI],
            today=dt_util.now().date(),
            usable=_ai_usable(hass, cfg, manager),
        )
        if result.get("ok"):
            _forget_ai_refusals(manager)
        return self.json({"test": result, "ai": await FinanceDashboardAiView._view(hass)})


class FinanceDashboardAiView(HomeAssistantView):
    """Opt-in AI categorisation: provider, model, key (write-only), monthly budget."""

    url = f"/api/{DOMAIN}/setup/ai"
    name = f"api:{DOMAIN}:setup_ai"
    requires_auth = True

    @staticmethod
    async def _view(hass) -> dict:
        state = await wiz.async_load_state(hass)
        cfg = await ai.async_load_config(hass)
        view = ai.public_view(cfg, dt_util.now().date(), await _ai_opt_in(hass, state))
        view["usable"] = _ai_usable(hass, cfg, _get_manager(hass))
        return view

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        if not _get_manager(hass):
            return self.json({"error": "Not configured"}, status_code=404)
        return self.json(await self._view(hass))

    async def put(self, request: web.Request) -> web.Response:
        """All optional: provider, model, ha_agent, budget_cap (0-1000), api_key
        (write-only, "" removes), ai_opt_in. The key is never returned."""
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        body = await _body(request)
        if body is None:
            return self.json(
                {"error": "invalid_body", "detail": "Body must be a JSON object"}, status_code=400
            )
        try:
            changes = ai.validate_update(body)
            if "ai_opt_in" in body and not isinstance(body["ai_opt_in"], bool):
                raise ai.AiError("invalid_ai_opt_in", "ai_opt_in must be a boolean")
            creds = getattr(manager, "_credential_manager", None)
            if changes.get("api_key") and creds is None:
                raise ai.AiError("unavailable", "Credential store not ready")
            # After the last check, before every other write (see PUT /setup).
            if "ai_opt_in" in body:
                state = await wiz.async_load_state(hass)
                await _set_ai_opt_in(hass, state, body["ai_opt_in"])
                await wiz.async_save_state(hass, state)
            # under the AI config lock: a call that finishes meanwhile must
            # not write the old key or cap back over this change
            await ai.async_update_config(hass, lambda cfg: ai.apply_update(cfg, changes, creds))
        except ai.AiError as err:
            return self.json({"error": err.code, "detail": err.detail}, status_code=400)
        except StorageReadOnlyError as err:
            return read_only_response(self, err)
        if changes.keys() & {"provider", "model", "ha_agent", "api_key"}:
            _forget_ai_refusals(manager)
        return self.json(await self._view(hass))
