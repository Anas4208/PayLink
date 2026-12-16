"""ElectroCo API v2: the same biller, in piastres, over a signed request.

docs/requirements.md already says what this change is. Section 6, ambiguity 12:
"Phase 2 change: ElectroCo v2 (piastres, signed requests) - Money stays in EGP
decimals inside the core. Conversion and signing live only in the ElectroCo
adapter."

What changed on the wire between v1 and v2:

  - amounts are integers in piastres (1 EGP = 100 piastres), in the request and
    in the reply, so a pound amount never appears on the wire at all;
  - every request is signed with HMAC-SHA256 over its exact body bytes, and the
    signature travels in ``X-ElectroCo-Signature: sha256=<lowercase hex>``;
  - the reply is an envelope, ``{"status": ..., "data": ...}`` or
    ``{"status": ..., "error": {"code", "message"}}``, and ElectroCo signs it the
    same way, so a reply nobody can vouch for is never read as an acceptance;
  - the field names are v2's: ``meter`` where v1 said ``account``.

What did not change: this is a BillerInterface like every other adapter. It
answers in Decimal EGP, it raises BillerTimeout at the deadline and
BillerUnavailable when the outcome is not known, and it says nothing about a
payment state, a wallet, a hold or a ledger entry. Nothing above
``src/billers/`` can tell which version it is talking to.

ElectroCoV2Endpoint is the biller's own side of the API, in process, for the
same reason the v1 adapter is a fake: there is no live ElectroCo to call. It
behaves the way the real one would, including refusing a request whose signature
does not verify.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from decimal import ROUND_HALF_UP, Decimal

from src.billers.common import apply_latency, deterministic_reference, mode_from
from src.billers.electroco import ElectroCoBiller
from src.billers.interface import (
    DEFAULT_DEADLINE_SECONDS,
    BillerInterface,
    BillerUnavailable,
)
from src.billers.models import (
    BillerOutcome,
    BillRequest,
    BillResult,
    PaymentRequest,
    PaymentResult,
)
from src.billers.state import BillerState, Book, MemoryBillerState, PaymentResults

API_VERSION_ENV = "PAYLINK_ELECTROCO_API_VERSION"
API_VERSIONS = ("v1", "v2")
MODE_ENV = "PAYLINK_ELECTROCO_MODE"
SLOW_SECONDS_ENV = "PAYLINK_ELECTROCO_SLOW_SECONDS"
SECRET_ENV = "PAYLINK_ELECTROCO_V2_SECRET"
SIGNATURE_HEADER = "X-ElectroCo-Signature"

# A development default, in the same spirit as the Compose credentials: the fake
# biller is in process, so there is no real secret to keep. A deployment that
# talks to a real ElectroCo sets PAYLINK_ELECTROCO_V2_SECRET.
DEV_SECRET = "electroco-v2-development-secret"

PIASTRES_PER_POUND = 100
PIASTRE = Decimal("0.01")


def api_version() -> str:
    """Which ElectroCo API this deployment speaks: v1 unless configuration says v2."""
    chosen = (os.environ.get(API_VERSION_ENV) or "v1").strip().lower()
    if chosen not in API_VERSIONS:
        raise ValueError(
            f"unknown ElectroCo API version {chosen!r}; expected one of "
            f"{', '.join(API_VERSIONS)}"
        )
    return chosen


# --- the wire format ---------------------------------------------------------


def to_piastres(amount: Decimal) -> int:
    """Exact pounds to whole piastres. A float is refused: money is never binary."""
    if isinstance(amount, float):
        raise TypeError("money is a Decimal, not a float")
    pounds = Decimal(amount) * PIASTRES_PER_POUND
    return int(pounds.to_integral_value(rounding=ROUND_HALF_UP))


def from_piastres(piastres: int) -> Decimal:
    """Whole piastres back to pounds, at the two decimals the core works in."""
    return (Decimal(int(piastres)) / PIASTRES_PER_POUND).quantize(PIASTRE)


def canonical_body(payload: dict) -> bytes:
    """The bytes that get signed: one spelling, so the signature means something."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sign(secret: str, body: bytes) -> str:
    """The v2 signature: HMAC-SHA256 over the exact body bytes, as a header value."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _envelope(
    status_code: int, reply_headers: dict, reply: bytes, secret: str
) -> dict:
    """The reply, once its signature is known to be ElectroCo's.

    An unverifiable reply raises BillerUnavailable rather than returning an
    outcome: the core turns that into Unknown with the money still held, which is
    the only safe reading of an answer that might not be ElectroCo's.
    """
    if status_code >= 500:
        raise BillerUnavailable(f"ElectroCo v2 answered HTTP {status_code}")
    received = reply_headers.get(SIGNATURE_HEADER, "")
    if not hmac.compare_digest(received, sign(secret, reply)):
        raise BillerUnavailable(
            "ElectroCo v2's reply carries no signature this client can verify"
        )
    return json.loads(reply)


# --- the biller's own side, in process --------------------------------------


class ElectroCoV2Endpoint:
    """ElectroCo's side of the v2 API: it verifies, it answers in piastres, it signs.

    The modes are the ones the brief's hard cases need, and they are the same
    behaviours the v1 fake offers:

      normal  answers at once
      slow    takes its time, so the core's 10 s deadline expires first (case 2)
      refuse  refuses the payment with a code, a definite answer (case 3)
      tamper  signs its reply with a key this client does not have, so the reply
              cannot be verified and the outcome is not known
    """

    MODES = ("normal", "slow", "refuse", "tamper")
    BLOCKED_CODE = "ELECTROCO_V2_METER_BLOCKED"
    SIGNATURE_CODE = "ELECTROCO_V2_SIGNATURE_INVALID"
    UNKNOWN_REFERENCE_CODE = "ELECTROCO_V2_UNKNOWN_REFERENCE"

    def __init__(
        self,
        secret: str = DEV_SECRET,
        mode: str = "normal",
        slow_delay_seconds: float = 0.0,
        accepted: Book | None = None,
    ) -> None:
        self.secret = secret
        self.mode = mode
        self.slow_delay_seconds = slow_delay_seconds
        # ElectroCo's own record of the payments it took. It lives in the shared
        # biller state when an adapter supplies one, so a re-query answered by a
        # later request still finds the payment (src/billers/state.py).
        self.accepted = (
            accepted
            if accepted is not None
            else Book(MemoryBillerState(), "electroco-v2-accepted")
        )
        self.last_request: dict = {}
        self.last_reply: bytes = b""

    def handle(
        self,
        path: str,
        headers: dict[str, str],
        body: bytes,
        *,
        deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    ) -> tuple[int, dict, bytes]:
        self.last_request = {"path": path, "headers": dict(headers), "body": body}

        if headers.get(SIGNATURE_HEADER) != sign(self.secret, body):
            return self._reply(
                401,
                {
                    "status": "REFUSED",
                    "error": {
                        "code": self.SIGNATURE_CODE,
                        "message": "the request signature does not verify",
                    },
                },
            )

        payload = json.loads(body)
        if path == "/v2/payments":
            # The biller takes the payment when the request reaches it, and the
            # answer is what takes time. A client that gives up at its deadline
            # must still find the payment when it asks again (hard case 2).
            self._take(payload)
        self._wait(deadline_seconds)
        if path == "/v2/inquiry":
            meter = str(payload["meter"])
            return self._reply(
                200,
                {
                    "status": "OK",
                    "data": {
                        "meter": meter,
                        "amount_piastres": to_piastres(
                            ElectroCoBiller.bill_amount(meter)
                        ),
                        "customer_name": "ElectroCo customer",
                    },
                },
            )
        if path == "/v2/payments":
            return self._pay(payload)
        if path == "/v2/payments/status":
            return self._status(payload)
        return self._reply(
            404,
            {
                "status": "NOT_FOUND",
                "error": {"code": "ELECTROCO_V2_NO_SUCH_PATH", "message": path},
            },
        )

    def _pay(self, payload: dict) -> tuple[int, dict, bytes]:
        if self.mode == "refuse":
            return self._reply(
                422,
                {
                    "status": "REJECTED",
                    "error": {
                        "code": self.BLOCKED_CODE,
                        "message": "ElectroCo has blocked this meter; no payment can be taken",
                    },
                },
            )
        reference = str(payload["reference"])
        biller_reference = deterministic_reference("EL-", reference)
        return self._reply(
            200,
            {
                "status": "OK",
                "data": {
                    "reference": reference,
                    "biller_reference": biller_reference,
                    "amount_piastres": int(payload["amount_piastres"]),
                },
            },
        )

    def _status(self, payload: dict) -> tuple[int, dict, bytes]:
        reference = str(payload["reference"])
        biller_reference = self.accepted.get(reference)
        if biller_reference is None:
            return self._reply(
                404,
                {
                    "status": "NOT_FOUND",
                    "error": {
                        "code": self.UNKNOWN_REFERENCE_CODE,
                        "message": "ElectroCo has no payment with this reference.",
                    },
                },
            )
        return self._reply(
            200,
            {
                "status": "OK",
                "data": {"reference": reference, "biller_reference": biller_reference},
            },
        )

    def _take(self, payload: dict) -> None:
        """Write the payment down as taken, before the answer is given.

        A refusal is not a payment: refuse mode takes nothing. Every other mode
        does, including tamper, where the answer cannot be verified - the
        payment was still taken, and that is exactly why its outcome is unknown.
        """
        if self.mode == "refuse":
            return
        reference = str(payload["reference"])
        self.accepted[reference] = deterministic_reference("EL-", reference)

    def _wait(self, deadline_seconds: float) -> None:
        delay = self.slow_delay_seconds if self.mode == "slow" else 0.0
        apply_latency("ElectroCo v2", delay, deadline_seconds)

    def _reply(self, status_code: int, envelope: dict) -> tuple[int, dict, bytes]:
        body = canonical_body(envelope)
        signing_key = self.secret if self.mode != "tamper" else f"{self.secret}-tampered"
        headers = {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: sign(signing_key, body),
        }
        self.last_reply = body
        return status_code, headers, body


# --- the adapter the core talks to -----------------------------------------

WIRE_VERSION = 2


def _raw() -> dict:
    """What the adapter says about the exchange, and nothing about the payment."""
    return {"protocol": "rest-json", "api_version": "v2"}


def _error(envelope: dict) -> tuple[str | None, str | None]:
    """The biller's own code and message, kept exactly as they came."""
    error = envelope.get("error") or {}
    return error.get("code"), error.get("message")


def _data(envelope: dict, what: str) -> dict:
    """The envelope's data, or BillerUnavailable: a non-OK answer is not a quote."""
    if envelope.get("status") != "OK":
        code, _message = _error(envelope)
        raise BillerUnavailable(f"ElectroCo v2 would not answer with {what}: {code}")
    return envelope["data"]


class ElectroCoV2Biller(BillerInterface):
    """ElectroCo over the v2 API, behind the same three calls as every biller."""

    # The biller does not change, only the way it is spoken to: same code, same
    # name, so no catalogue row, no seed and no route moves with this change.
    code = ElectroCoBiller.code
    name = ElectroCoBiller.name
    MODES = ("normal", "slow", "refuse", "tamper")

    def __init__(
        self,
        mode: str | None = None,
        slow_delay_seconds: float | None = None,
        secret: str | None = None,
        endpoint: ElectroCoV2Endpoint | None = None,
        state: BillerState | None = None,
    ) -> None:
        self.mode = mode_from(mode, MODE_ENV, self.MODES)
        if slow_delay_seconds is None:
            slow_delay_seconds = float(os.environ.get(SLOW_SECONDS_ENV, "12"))
        self.slow_delay_seconds = slow_delay_seconds
        self.secret = (
            secret if secret is not None else os.environ.get(SECRET_ENV, DEV_SECRET)
        )
        self.state = state if state is not None else MemoryBillerState()
        self.endpoint = (
            endpoint
            if endpoint is not None
            else ElectroCoV2Endpoint(
                secret=self.secret,
                mode=self.mode,
                slow_delay_seconds=self.slow_delay_seconds,
                accepted=Book(self.state, "electroco-v2-accepted"),
            )
        )
        self._results = PaymentResults(self.state, "electroco-v2-results")

    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        data = _data(
            self._call(
                "/v2/inquiry",
                {"meter": request.account},
                deadline_seconds=deadline_seconds,
            ),
            "a bill",
        )
        return BillResult(
            biller=self.code,
            account=request.account,
            amount=from_piastres(data["amount_piastres"]),
            customer_name=data.get("customer_name"),
            raw=_raw(),
        )

    def pay(
        self,
        request: PaymentRequest,
        *,
        deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    ) -> PaymentResult:
        cached = self._results.get(request.reference)
        if cached is not None:
            return cached
        envelope = self._call(
            "/v2/payments",
            {
                "meter": request.account,
                "amount_piastres": to_piastres(request.amount),
                "reference": request.reference,
            },
            deadline_seconds=deadline_seconds,
        )
        status = envelope.get("status")
        if status == "OK":
            data = envelope["data"]
            result = PaymentResult(
                biller=self.code,
                reference=request.reference,
                outcome=BillerOutcome.ACCEPTED,
                amount=from_piastres(data["amount_piastres"]),
                biller_reference=data.get("biller_reference"),
                raw=_raw(),
            )
            self._results.put(result)
            return result
        if status in ("REJECTED", "REFUSED"):
            # A definite answer: the payment was not taken, so the core may
            # release the hold. REFUSED is ElectroCo refusing our request.
            error_code, error_message = _error(envelope)
            return PaymentResult(
                biller=self.code,
                reference=request.reference,
                outcome=BillerOutcome.REJECTED,
                amount=request.amount,
                error_code=error_code,
                error_message=error_message,
                raw=_raw(),
            )
        raise BillerUnavailable(
            f"ElectroCo v2 answered {status!r}, which is not an outcome"
        )

    def check_status(
        self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        cached = self._results.get(reference)
        if cached is not None:
            return cached
        envelope = self._call(
            "/v2/payments/status",
            {"reference": reference},
            deadline_seconds=deadline_seconds,
        )
        status = envelope.get("status")
        if status == "OK":
            return PaymentResult(
                biller=self.code,
                reference=reference,
                outcome=BillerOutcome.ACCEPTED,
                amount=Decimal("0.00"),
                biller_reference=envelope["data"].get("biller_reference"),
                raw=_raw(),
            )
        if status == "NOT_FOUND":
            error_code, error_message = _error(envelope)
            return PaymentResult(
                biller=self.code,
                reference=reference,
                outcome=BillerOutcome.NOT_FOUND,
                amount=Decimal("0.00"),
                error_code=error_code,
                error_message=error_message,
                raw=_raw(),
            )
        raise BillerUnavailable(f"ElectroCo v2 answered {status!r} to a status query")

    def _call(self, path: str, payload: dict, *, deadline_seconds: float) -> dict:
        """One signed request, and its reply once the signature is ElectroCo's.

        This is the only place in the adapter that builds a body, signs one or
        verifies one, and the only place that adds the wire version, so no call
        site can forget either.
        """
        body = canonical_body({**payload, "version": WIRE_VERSION})
        headers = {SIGNATURE_HEADER: sign(self.secret, body)}
        status_code, reply_headers, reply = self.endpoint.handle(
            path, headers, body, deadline_seconds=deadline_seconds
        )
        return _envelope(status_code, reply_headers, reply, self.secret)
