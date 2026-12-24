"""Pluggable fail-closed AI veto and sleeve-plan providers (file-based and direct API)."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field

from drift_v2.brokers.paper_runner import SleeveSignal
from drift_v2.brokers.protocol import OrderSide, OrderType

DEFAULT_AI_DECISIONS_PATH = Path("/Users/krishverma/drift-v2/paper_state/ai_decisions.json")
DEFAULT_AI_DECISIONS_TTL_HOURS = 18.0
DEFAULT_HYBRID_VETO_TICKERS: tuple[str, ...] = ("XLK", "XLE", "XLF", "XLV", "XLI", "XLC")
DEFAULT_PURE_AI_TICKERS: tuple[str, ...] = ("IWM", "EFA", "VWO", "GLDM", "SHY")
_MAX_FUTURE_SKEW = timedelta(minutes=5)
_SIGNAL_SUFFIX_RE = re.compile(r"-([A-Z]{1,6})$")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_utc_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def validate_ai_decisions_file(
    path: Path = DEFAULT_AI_DECISIONS_PATH,
    *,
    now: datetime | None = None,
    ttl_hours: float = DEFAULT_AI_DECISIONS_TTL_HOURS,
    hybrid_tickers: tuple[str, ...] = DEFAULT_HYBRID_VETO_TICKERS,
    pure_ai_tickers: tuple[str, ...] = DEFAULT_PURE_AI_TICKERS,
) -> dict[str, Any]:
    """Validate ai_decisions.json schema, UTC generated_at <=18h freshness, and disjoint tickers."""
    errors: list[str] = []
    veto_symbols: list[str] = []
    pure_ai_total_weight = 0.0
    generated_at_iso: str | None = None
    age_hours: float | None = None
    ref_now = (now or _utc_now()).astimezone(UTC)

    if not path.exists():
        return {
            "valid": False,
            "file": str(path),
            "errors": [f"file_not_found:{path}"],
            "generated_at": None,
            "age_hours": None,
            "ttl_hours": ttl_hours,
            "veto_symbols": [],
            "pure_ai_total_weight": 0.0,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "valid": False,
            "file": str(path),
            "errors": [f"invalid_json:{type(exc).__name__}"],
            "generated_at": None,
            "age_hours": None,
            "ttl_hours": ttl_hours,
            "veto_symbols": [],
            "pure_ai_total_weight": 0.0,
        }
    if not isinstance(data, dict):
        errors.append("root_must_be_json_object")
        data = {}

    gen_dt = _parse_utc_iso(data.get("generated_at"))
    if gen_dt is None:
        errors.append("missing_or_naive_utc_generated_at")
    else:
        generated_at_iso = gen_dt.isoformat()
        age = ref_now - gen_dt
        age_hours = round(age.total_seconds() / 3600.0, 4)
        if age < -_MAX_FUTURE_SKEW:
            errors.append(f"future_generated_at:{generated_at_iso}")
        elif age > timedelta(hours=ttl_hours):
            errors.append(f"stale_ai_decisions:age_hours={age_hours}>ttl_hours={ttl_hours}")

    hybrid_set = {t.upper() for t in hybrid_tickers}
    vetoes = data.get("vetoes")
    if vetoes is not None:
        if not isinstance(vetoes, dict):
            errors.append("vetoes_must_be_object")
        else:
            for key, raw in vetoes.items():
                key_s = str(key).strip()
                upper_k = key_s.upper()
                sym: str | None = None
                if upper_k in hybrid_set:
                    sym = upper_k
                else:
                    match = _SIGNAL_SUFFIX_RE.search(upper_k)
                    if match and match.group(1) in hybrid_set:
                        sym = match.group(1)
                if sym is None:
                    errors.append(f"veto_out_of_universe:{key_s}")
                else:
                    veto_symbols.append(sym)
                if not isinstance(raw, dict):
                    errors.append(f"veto_entry_must_be_object:{key_s}")
                    continue
                try:
                    VetoDecision.model_validate({**raw, "source": raw.get("source", "file")})
                except Exception as exc:
                    errors.append(f"invalid_veto_entry:{key_s}:{type(exc).__name__}")

    pure_set = {t.upper() for t in pure_ai_tickers}
    plans = data.get("plans")
    if plans is not None:
        if not isinstance(plans, dict):
            errors.append("plans_must_be_object")
        else:
            for sleeve_key, raw_plan in plans.items():
                if sleeve_key != "PURE_AI_PM":
                    errors.append(f"unexpected_plan_sleeve:{sleeve_key}")
                    continue
                if not isinstance(raw_plan, dict):
                    errors.append("pure_ai_plan_must_be_object")
                    continue
                try:
                    plan = SleevePlanDecision.model_validate(
                        {
                            **raw_plan,
                            "sleeve_id": "PURE_AI_PM",
                            "source": raw_plan.get("source", "file"),
                        }
                    )
                except Exception as exc:
                    errors.append(f"invalid_pure_ai_plan:{type(exc).__name__}")
                    continue
                if plan.target_weights is not None:
                    total_w = 0.0
                    for k_sym, raw_w in plan.target_weights.items():
                        osym = str(k_sym).strip().upper()
                        if osym not in pure_set:
                            errors.append(f"pure_ai_out_of_universe:{osym}")
                        w_val = float(raw_w)
                        if not math.isfinite(w_val) or w_val < 0.0 or w_val > 1.0:
                            errors.append(f"invalid_pure_ai_weight:{osym}:{w_val}")
                            continue
                        total_w += w_val
                    pure_ai_total_weight = round(total_w, 6)
                    if total_w > 1.0 + 1e-9:
                        errors.append(f"pure_ai_weight_exceeds_1.0:{pure_ai_total_weight}")
                else:
                    total_w = 0.0
                    for order in plan.orders:
                        osym = order.symbol.strip().upper()
                        if osym not in pure_set:
                            errors.append(f"pure_ai_out_of_universe:{osym}")
                        total_w += float(order.weight)
                    pure_ai_total_weight = round(total_w, 6)
                    if total_w > 1.0 + 1e-9:
                        errors.append(f"pure_ai_weight_exceeds_1.0:{pure_ai_total_weight}")

    return {
        "valid": len(errors) == 0,
        "file": str(path),
        "errors": errors,
        "generated_at": generated_at_iso,
        "age_hours": age_hours,
        "ttl_hours": ttl_hours,
        "veto_symbols": sorted(set(veto_symbols)),
        "pure_ai_total_weight": pure_ai_total_weight,
    }


class VetoDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    allow: bool
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str
    source: str


class ProposedSleeveOrder(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    side: OrderSide
    weight: float = Field(ge=0.0, le=1.0)
    reason: str = ""


class SleevePlanDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    sleeve_id: str
    orders: list[ProposedSleeveOrder] = Field(default_factory=list)
    target_weights: dict[str, float] | None = None
    rationale: str = ""
    source: str


class DecisionProvider(Protocol):
    async def evaluate_veto(
        self, signal: SleeveSignal, context: dict[str, Any]
    ) -> VetoDecision: ...

    async def plan_sleeve(
        self, sleeve_id: str, research_packet: dict[str, Any], session_date: date
    ) -> SleevePlanDecision: ...


class FailClosedNoOpProvider:
    """Default provider when no offline decision file or API key is configured."""

    async def evaluate_veto(
        self, signal: SleeveSignal, context: dict[str, Any]
    ) -> VetoDecision:
        return VetoDecision(
            allow=False,
            confidence=0.0,
            reason="fail_closed_unavailable",
            source="noop",
        )

    async def plan_sleeve(
        self, sleeve_id: str, research_packet: dict[str, Any], session_date: date
    ) -> SleevePlanDecision:
        return SleevePlanDecision(
            sleeve_id=sleeve_id,
            orders=[],
            rationale="awaiting_ai_pm_provider",
            source="noop",
        )


class FileDecisionProvider:
    """Reads structured JSON vetoes/plans written offline with strict <=18h UTC TTL."""

    def __init__(
        self,
        path: Path = DEFAULT_AI_DECISIONS_PATH,
        *,
        ttl_hours: float = DEFAULT_AI_DECISIONS_TTL_HOURS,
        now_fn: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.path = path
        self.ttl_hours = ttl_hours
        self._now_fn = now_fn
        self.last_provenance: dict[str, Any] = {
            "source": "file",
            "file": str(path),
            "status": "unloaded",
            "generated_at": None,
            "age_hours": None,
            "veto_decisions": {},
            "plan_rationale": None,
        }

    def _load_fresh(self) -> tuple[dict[str, Any] | None, str]:
        if not self.path.exists():
            self.last_provenance = {
                "source": "file",
                "file": str(self.path),
                "status": "missing_file",
                "generated_at": None,
                "age_hours": None,
                "veto_decisions": {},
                "plan_rationale": None,
            }
            return None, "fail_closed_unavailable"
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.last_provenance = {
                "source": "file",
                "file": str(self.path),
                "status": "invalid_json",
                "generated_at": None,
                "age_hours": None,
                "veto_decisions": {},
                "plan_rationale": None,
            }
            return None, "fail_closed_unavailable"
        if not isinstance(data, dict):
            return None, "fail_closed_unavailable"
        gen_dt = _parse_utc_iso(data.get("generated_at"))
        if gen_dt is None:
            self.last_provenance = {
                "source": "file",
                "file": str(self.path),
                "status": "missing_generated_at",
                "generated_at": None,
                "age_hours": None,
                "veto_decisions": {},
                "plan_rationale": None,
            }
            return None, "missing_generated_at"
        now_utc = self._now_fn().astimezone(UTC)
        age = now_utc - gen_dt
        age_hours = round(age.total_seconds() / 3600.0, 4)
        if age < -_MAX_FUTURE_SKEW:
            self.last_provenance = {
                "source": "file",
                "file": str(self.path),
                "status": "future_generated_at",
                "generated_at": gen_dt.isoformat(),
                "age_hours": age_hours,
                "veto_decisions": {},
                "plan_rationale": None,
            }
            return None, "future_generated_at"
        if age > timedelta(hours=self.ttl_hours):
            self.last_provenance = {
                "source": "file",
                "file": str(self.path),
                "status": "stale_ai_decisions",
                "generated_at": gen_dt.isoformat(),
                "age_hours": age_hours,
                "veto_decisions": {},
                "plan_rationale": None,
            }
            return None, "stale_ai_decisions"
        self.last_provenance["status"] = "fresh"
        self.last_provenance["generated_at"] = gen_dt.isoformat()
        self.last_provenance["age_hours"] = age_hours
        return data, "ok"

    async def evaluate_veto(
        self, signal: SleeveSignal, context: dict[str, Any]
    ) -> VetoDecision:
        data, err_reason = self._load_fresh()
        if data is None:
            return VetoDecision(
                allow=False, confidence=0.0, reason=err_reason, source="file"
            )
        vetoes = data.get("vetoes")
        if not isinstance(vetoes, dict):
            return VetoDecision(
                allow=False, confidence=0.0, reason="fail_closed_unavailable", source="file"
            )
        raw = vetoes.get(signal.signal_id) or vetoes.get(signal.symbol.upper())
        if not isinstance(raw, dict):
            return VetoDecision(
                allow=False, confidence=0.0, reason="fail_closed_unavailable", source="file"
            )
        try:
            decision = VetoDecision.model_validate({**raw, "source": raw.get("source", "file")})
        except Exception:
            return VetoDecision(
                allow=False, confidence=0.0, reason="fail_closed_unavailable", source="file"
            )
        self.last_provenance.setdefault("veto_decisions", {})[signal.symbol.upper()] = (
            decision.model_dump(mode="json")
        )
        return decision

    async def plan_sleeve(
        self, sleeve_id: str, research_packet: dict[str, Any], session_date: date
    ) -> SleevePlanDecision:
        data, err_reason = self._load_fresh()
        if data is None:
            return SleevePlanDecision(
                sleeve_id=sleeve_id, orders=[], rationale=err_reason, source="file"
            )
        plans = data.get("plans")
        raw = plans.get(sleeve_id) if isinstance(plans, dict) else None
        if not isinstance(raw, dict):
            return SleevePlanDecision(
                sleeve_id=sleeve_id, orders=[], rationale="no_plan_in_file", source="file"
            )
        try:
            plan = SleevePlanDecision.model_validate(
                {**raw, "sleeve_id": sleeve_id, "source": raw.get("source", "file")}
            )
        except Exception:
            return SleevePlanDecision(
                sleeve_id=sleeve_id, orders=[], rationale="invalid_plan_json", source="file"
            )
        self.last_provenance["plan_rationale"] = plan.rationale
        self.last_provenance["plan_orders_count"] = (
            len(plan.target_weights) if plan.target_weights is not None else len(plan.orders)
        )
        return plan


class DirectApiDecisionProvider:
    """Optional fast HTTP veto/plan provider via GEMINI_API_KEY or OPENAI_API_KEY (15s timeout)."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._client = client

    def _select_backend(self) -> tuple[str, str] | None:
        gem = os.environ.get("GEMINI_API_KEY")
        if gem:
            return "gemini", gem
        oai = os.environ.get("OPENAI_API_KEY")
        if oai:
            return "openai", oai
        return None

    async def _post_json_prompt(self, prompt: str) -> dict[str, Any] | None:
        selected = self._select_backend()
        if selected is None:
            return None
        backend, api_key = selected
        owns = self._client is None
        http = self._client or httpx.AsyncClient(timeout=self._timeout)
        try:
            if backend == "openai":
                resp = await http.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": "gpt-4o-mini",
                        "response_format": {"type": "json_object"},
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.0,
                    },
                )
                if resp.status_code != 200:
                    return None
                content = resp.json()["choices"][0]["message"]["content"]
            else:
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"gemini-2.0-flash:generateContent?key={api_key}"
                )
                resp = await http.post(
                    url,
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json"},
                    },
                )
                if resp.status_code != 200:
                    return None
                content = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
        finally:
            if owns:
                await http.aclose()

    async def evaluate_veto(
        self, signal: SleeveSignal, context: dict[str, Any]
    ) -> VetoDecision:
        prompt = (
            "Return strict JSON {allow: bool, confidence: 0..1, reason: str}. "
            "Veto only for clear red flags. Signal: "
            + json.dumps(
                {
                    "sleeve_id": signal.sleeve_id,
                    "symbol": signal.symbol,
                    "side": signal.side.value,
                    "reason": signal.reason,
                    "context": context,
                },
                default=str,
            )
        )
        raw = await self._post_json_prompt(prompt)
        if raw is None:
            return VetoDecision(
                allow=False,
                confidence=0.0,
                reason="fail_closed_unavailable",
                source="direct_api",
            )
        try:
            return VetoDecision.model_validate({**raw, "source": "direct_api"})
        except Exception:
            return VetoDecision(
                allow=False,
                confidence=0.0,
                reason="fail_closed_unavailable",
                source="direct_api",
            )

    async def plan_sleeve(
        self, sleeve_id: str, research_packet: dict[str, Any], session_date: date
    ) -> SleevePlanDecision:
        prompt = (
            "Return strict JSON {orders: [{symbol, side, weight, reason}], rationale: str} "
            f"for sleeve {sleeve_id} on {session_date.isoformat()}. "
            f"Summary: {json.dumps(research_packet.get('symbols', {}), default=str)[:4000]}"
        )
        raw = await self._post_json_prompt(prompt)
        if raw is None:
            return SleevePlanDecision(
                sleeve_id=sleeve_id,
                orders=[],
                rationale="fail_closed_unavailable",
                source="direct_api",
            )
        try:
            return SleevePlanDecision.model_validate(
                {**raw, "sleeve_id": sleeve_id, "source": "direct_api"}
            )
        except Exception:
            return SleevePlanDecision(
                sleeve_id=sleeve_id,
                orders=[],
                rationale="fail_closed_unavailable",
                source="direct_api",
            )


class VetoClientAdapter:
    """Adapts any DecisionProvider to PaperRunner's fail-closed LlmVetoClient protocol."""

    def __init__(self, provider: DecisionProvider, *, timeout_seconds: float = 15.0) -> None:
        self._provider = provider
        self._timeout_seconds = timeout_seconds
        self.decisions: list[tuple[str, VetoDecision]] = []

    async def should_allow_entry(
        self, signal: SleeveSignal, context: dict[str, Any]
    ) -> bool:
        try:
            decision = await asyncio.wait_for(
                self._provider.evaluate_veto(signal, context),
                timeout=self._timeout_seconds,
            )
        except Exception:
            decision = VetoDecision(
                allow=False,
                confidence=0.0,
                reason="fail_closed_unavailable",
                source="timeout_or_error",
            )
        self.decisions.append((signal.symbol, decision))
        return bool(decision.allow)


def default_decision_provider(
    decisions_path: Path = DEFAULT_AI_DECISIONS_PATH,
    *,
    ttl_hours: float = DEFAULT_AI_DECISIONS_TTL_HOURS,
    now_fn: Callable[[], datetime] = _utc_now,
) -> DecisionProvider:
    """Choose FileDecisionProvider if file exists, DirectApi if key set, else FailClosedNoOp."""
    if decisions_path.exists():
        return FileDecisionProvider(decisions_path, ttl_hours=ttl_hours, now_fn=now_fn)
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENAI_API_KEY"):
        return DirectApiDecisionProvider()
    return FailClosedNoOpProvider()


def _build_pure_ai_delta_signals(
    sleeve_id: str,
    targets: dict[str, float],
    *,
    allowed: set[str],
    allocated_cash: Decimal,
    ref_prices: dict[str, Decimal],
    held_positions: dict[str, tuple[Decimal, Decimal]],
    bid_prices: dict[str, Decimal] | None,
    ask_prices: dict[str, Decimal] | None,
    drift_tol_dollars: Decimal,
    rationale: str,
    reasons: dict[str, str],
    session_date: date,
) -> list[SleeveSignal]:
    sells: list[SleeveSignal] = []
    buys: list[SleeveSignal] = []
    for sym in sorted(allowed | set(held_positions.keys())):
        ref_px = ref_prices.get(sym)
        if ref_px is None or ref_px <= 0:
            continue
        norm_ref = ref_px.quantize(Decimal("0.01"))
        weight = max(0.0, float(targets.get(sym, 0.0)))
        target_qty = (
            (allocated_cash * Decimal(str(weight))) / norm_ref
        ).to_integral_value(rounding=ROUND_FLOOR)
        held_qty = held_positions.get(sym, (Decimal("0"), Decimal("0")))[0]
        delta = target_qty - held_qty
        if delta == 0:
            continue
        is_full_exit = delta < 0 and target_qty == 0
        base_px = (
            (bid_prices or {}).get(sym, ref_px)
            if delta < 0
            else (ask_prices or {}).get(sym, ref_px)
        )
        if base_px <= 0:
            continue
        limit_px = base_px.quantize(Decimal("0.01"))
        if not is_full_exit and abs(delta) * limit_px < drift_tol_dollars:
            continue
        if delta < 0:
            sells.append(
                SleeveSignal(
                    sleeve_id=sleeve_id,
                    symbol=sym,
                    side=OrderSide.SELL,
                    order_type=OrderType.LIMIT,
                    qty=abs(delta),
                    limit_price=limit_px,
                    reason=reasons.get(sym, rationale or f"delta_sell target_weight={weight:.4f}"),
                    is_exit_or_stop=True,
                    signal_id=f"ai-{session_date.isoformat()}-sell-{sym}",
                )
            )
        else:
            buys.append(
                SleeveSignal(
                    sleeve_id=sleeve_id,
                    symbol=sym,
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    qty=delta,
                    limit_price=limit_px,
                    reason=reasons.get(sym, rationale or f"delta_buy target_weight={weight:.4f}"),
                    is_exit_or_stop=False,
                    signal_id=f"ai-{session_date.isoformat()}-buy-{sym}",
                )
            )
    return [*sells, *buys]


def build_pure_ai_signals_from_plan(
    plan: SleevePlanDecision,
    *,
    allowed_tickers: tuple[str, ...],
    allocated_cash: Decimal,
    ref_prices: dict[str, Decimal],
    session_date: date,
    held_positions: dict[str, tuple[Decimal, Decimal]] | None = None,
    bid_prices: dict[str, Decimal] | None = None,
    ask_prices: dict[str, Decimal] | None = None,
    drift_tol_dollars: Decimal = Decimal("100"),
) -> list[SleeveSignal]:
    """Convert a SleevePlanDecision into bounded whole-share LIMIT signals (sells before buys)."""
    allowed = {t.strip().upper() for t in allowed_tickers}
    held = held_positions or {}

    if plan.target_weights is not None:
        norm_targets = {
            str(k).strip().upper(): float(v)
            for k, v in plan.target_weights.items()
            if str(k).strip().upper() in allowed
        }
        return _build_pure_ai_delta_signals(
            plan.sleeve_id,
            norm_targets,
            allowed=allowed,
            allocated_cash=allocated_cash,
            ref_prices=ref_prices,
            held_positions=held,
            bid_prices=bid_prices,
            ask_prices=ask_prices,
            drift_tol_dollars=drift_tol_dollars,
            rationale=plan.rationale,
            reasons={},
            session_date=session_date,
        )

    if not plan.orders:
        return []

    if held_positions is not None and all(o.side == OrderSide.BUY for o in plan.orders):
        norm_targets = {}
        reasons: dict[str, str] = {}
        for order in plan.orders:
            sym = order.symbol.strip().upper()
            if sym not in allowed:
                continue
            norm_targets[sym] = norm_targets.get(sym, 0.0) + float(order.weight)
            if order.reason:
                reasons[sym] = order.reason
        return _build_pure_ai_delta_signals(
            plan.sleeve_id,
            norm_targets,
            allowed=allowed,
            allocated_cash=allocated_cash,
            ref_prices=ref_prices,
            held_positions=held,
            bid_prices=bid_prices,
            ask_prices=ask_prices,
            drift_tol_dollars=drift_tol_dollars,
            rationale=plan.rationale,
            reasons=reasons,
            session_date=session_date,
        )

    sells: list[SleeveSignal] = []
    buys: list[SleeveSignal] = []
    for idx, order in enumerate(plan.orders):
        sym = order.symbol.strip().upper()
        if sym not in allowed or sym not in ref_prices or ref_prices[sym] <= 0:
            continue
        norm_ref = ref_prices[sym].quantize(Decimal("0.01"))
        target_qty = (
            (allocated_cash * Decimal(str(order.weight))) / norm_ref
        ).to_integral_value(rounding=ROUND_FLOOR)
        held_qty = held.get(sym, (Decimal("0"), Decimal("0")))[0]
        if order.side == OrderSide.SELL:
            base_px = (bid_prices or {}).get(sym, ref_prices[sym])
            if base_px <= 0:
                continue
            limit_px = base_px.quantize(Decimal("0.01"))
            qty = held_qty if (float(order.weight) == 0.0 and held_qty > 0) else target_qty
            if held_positions is not None:
                qty = min(qty, held_qty)
            if qty < 1:
                continue
            sells.append(
                SleeveSignal(
                    sleeve_id=plan.sleeve_id,
                    symbol=sym,
                    side=order.side,
                    order_type="limit",  # type: ignore[arg-type]
                    qty=qty,
                    limit_price=limit_px,
                    reason=order.reason or plan.rationale,
                    is_exit_or_stop=True,
                    signal_id=f"ai-{session_date.isoformat()}-{sym}-{idx}",
                )
            )
        else:
            base_px = (ask_prices or {}).get(sym, ref_prices[sym])
            if base_px <= 0:
                continue
            limit_px = base_px.quantize(Decimal("0.01"))
            qty = target_qty - held_qty if held_positions is not None else target_qty
            if qty < 1:
                continue
            buys.append(
                SleeveSignal(
                    sleeve_id=plan.sleeve_id,
                    symbol=sym,
                    side=order.side,
                    order_type="limit",  # type: ignore[arg-type]
                    qty=qty,
                    limit_price=limit_px,
                    reason=order.reason or plan.rationale,
                    signal_id=f"ai-{session_date.isoformat()}-{sym}-{idx}",
                )
            )
    return [*sells, *buys]
