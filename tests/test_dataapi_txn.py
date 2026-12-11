"""AC-12: on the Data API, the caller and the query share one transaction.

No AWS credentials exist here, so this is the fake ``rds-data`` client the Aurora path can
be tested against: it records every call, answers the caller statement from a small
principal map, and answers everything else from whatever the test says. Needs no database.

What it proves is the order and the transaction id, and, since round 3, that the one
parameter the caller statement binds is the signed token (AC-8): the fake reads the subject
out of the token the way a reader of the wire would, and does not verify it, because
verification is Postgres's job and test_caller_token.py's. What it cannot prove is that
Aurora shares a session inside a transaction the way the Data API documents; that is
recorded in the handoff as untested.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any, Callable

import pytest

from conftest import AS_OF, CHECKS, CHECKS_ID, payload, sign
from server import caller, db, signer
from server.dataapi import DataApiError

PRINCIPALS = {CHECKS: (str(CHECKS_ID), "service"), "person-1": ("1", "person")}
QUERY = "select engagement_id from engagements where engagement_id = :engagement_id::int"


def _field(value: Any) -> tuple[dict[str, Any], str]:
    if value is None:
        return {"isNull": True}, "text"
    if isinstance(value, bool):
        return {"booleanValue": value}, "bool"
    if isinstance(value, int):
        return {"longValue": value}, "int4"
    if isinstance(value, (Decimal, float)):
        return {"stringValue": str(value)}, "numeric"
    if isinstance(value, dt.date):
        return {"stringValue": value.isoformat()}, "date"
    return {"stringValue": str(value)}, "text"


def response(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Rows as an ExecuteStatement response, typed the way the Data API types them."""
    if not rows:
        return {"columnMetadata": [], "records": []}
    names = list(rows[0])
    types = {}
    for name in names:
        present = next((r[name] for r in rows if r[name] is not None), None)
        types[name] = _field(present)[1]
    return {
        "columnMetadata": [{"name": n, "typeName": types[n]} for n in names],
        "records": [[_field(r[n])[0] for n in names] for r in rows],
    }


class FakeRdsData:
    """Records every rds-data call. Hands out a fresh transaction id per begin."""

    def __init__(self, answer: Callable[[str], list[dict[str, Any]]] = lambda sql: [],
                 fail: Callable[[str], bool] = lambda sql: False, privileged: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answer = answer
        self.fail = fail
        self.privileged = privileged
        self._next = 0

    @property
    def operations(self) -> list[str]:
        return [op for op, _ in self.calls]

    def begin_transaction(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("begin_transaction", kwargs))
        self._next += 1
        return {"transactionId": f"tx-{self._next}"}

    def execute_statement(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("execute_statement", kwargs))
        sql = kwargs["sql"]
        if self.fail(sql):
            raise RuntimeError("ERROR: relation \"nowhere\" does not exist")
        if sql == db.CALLER_SQL:
            params = {p["name"]: p["value"] for p in kwargs.get("parameters", [])}
            parts = (params.get("caller_token", {}).get("stringValue") or "").split(".")
            sub = parts[2] if len(parts) == 5 else None
            person_id, kind = PRINCIPALS.get(sub, ("", None))
            return response([{"person_id": person_id, "kind": kind, "privileged": self.privileged}])
        return response(self.answer(sql))

    def commit_transaction(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("commit_transaction", kwargs))
        return {"transactionStatus": "Transaction Committed"}

    def rollback_transaction(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("rollback_transaction", kwargs))
        return {"transactionStatus": "Rollback Complete"}


@pytest.fixture
def aws(monkeypatch):
    """An AwsBackend whose boto3 client is the fake, installed as the process backend."""
    monkeypatch.setenv("BIZDATA_CLUSTER_ARN", "arn:aws:rds:ca-central-1:000000000000:cluster:fake")
    monkeypatch.setenv("BIZDATA_SECRET_ARN", "arn:aws:secretsmanager:ca-central-1:000000000000:secret:fake")
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)

    def install(fake: FakeRdsData) -> db.AwsBackend:
        backend = db.AwsBackend()
        backend.api.__dict__["client"] = fake
        monkeypatch.setattr(db, "_backend", backend)
        return backend

    return install


def test_set_config_then_query_in_one_transaction(aws):
    """AC-12: begin_transaction, execute_statement(set_config), execute_statement(query),
    commit_transaction, in that order, every statement on the begin's transactionId."""
    fake = FakeRdsData(answer=lambda sql: [{"engagement_id": 7}])
    backend = aws(fake)

    with caller.call_scope() as who:
        rows = backend.query(QUERY, {"engagement_id": 7})

    assert rows == [{"engagement_id": 7}]
    assert fake.operations == ["begin_transaction", "execute_statement", "execute_statement", "commit_transaction"]

    (_, begin), (_, set_caller), (_, query), (_, commit) = fake.calls
    assert "transactionId" not in begin
    assert set_caller["transactionId"] == query["transactionId"] == commit["transactionId"] == "tx-1"

    assert set_caller["sql"] == db.CALLER_SQL
    assert "set_config('app.caller_token', :caller_token::text, true)" in set_caller["sql"]
    assert query["sql"] == QUERY

    # One parameter, the dev-signed token for the dev principal: its body names the
    # principal and its tag is the dev key's HMAC of that body.
    [param] = set_caller["parameters"]
    assert param["name"] == "caller_token"
    token = param["value"]["stringValue"]
    body = token.rsplit(".", 1)[0]
    assert body.startswith(f"v1.{signer.DEV_KID}.{CHECKS}.")
    assert token == sign(body)

    assert who == {"caller_person_id": CHECKS_ID, "caller_kind": "service"}


def test_no_caller_still_sets_the_empty_caller(aws, monkeypatch):
    """AC-12, round 3 AC-8: with no caller the set_config statement still runs first, with
    the empty token, so the query never runs on whatever the pooled session held."""
    monkeypatch.delenv(caller.DEV_PRINCIPAL_ENV)
    fake = FakeRdsData()
    backend = aws(fake)

    backend.query(QUERY, {"engagement_id": 7})
    assert fake.operations == ["begin_transaction", "execute_statement", "execute_statement", "commit_transaction"]
    assert fake.calls[1][1]["parameters"] == [{"name": "caller_token", "value": {"stringValue": ""}}]


def test_query_error_rolls_back(aws):
    """AC-12: an error in the query triggers rollback_transaction on the same id, and no
    commit."""
    fake = FakeRdsData(fail=lambda sql: sql == QUERY)
    backend = aws(fake)

    with pytest.raises(DataApiError, match="does not exist"):
        backend.query(QUERY, {"engagement_id": 7})

    assert fake.operations == ["begin_transaction", "execute_statement", "execute_statement", "rollback_transaction"]
    assert fake.calls[-1][1]["transactionId"] == "tx-1"


def test_caller_statement_error_rolls_back_before_the_query(aws):
    """AC-12: if setting the caller fails, the query is never sent and the transaction is
    rolled back."""
    fake = FakeRdsData(fail=lambda sql: sql == db.CALLER_SQL)
    backend = aws(fake)

    with pytest.raises(DataApiError):
        backend.query(QUERY, {"engagement_id": 7})

    assert fake.operations == ["begin_transaction", "execute_statement", "rollback_transaction"]
    assert all(kwargs.get("sql") != QUERY for _, kwargs in fake.calls)


def test_privileged_secret_is_refused_before_the_query(aws):
    """AC-3 on the Data API: a secret whose role is superuser or BYPASSRLS is refused from the
    caller statement's own answer, with no extra call. The query is never sent and the
    transaction is rolled back."""
    fake = FakeRdsData(answer=lambda sql: [{"engagement_id": 7}], privileged=True)
    backend = aws(fake)

    with pytest.raises(db.QueryError, match="superuser or BYPASSRLS"):
        backend.query(QUERY, {"engagement_id": 7})

    assert fake.operations == ["begin_transaction", "execute_statement", "rollback_transaction"]
    assert all(kwargs.get("sql") != QUERY for _, kwargs in fake.calls)
    assert fake.calls[-1][1]["transactionId"] == "tx-1"


def _portfolio_head(sql: str) -> list[dict[str, Any]]:
    """The one query list_engagements needs a row from for the portfolio block to fetch
    its client rows as well. Everything else answers empty."""
    if sql != db.load_sql("list_engagements_portfolio"):
        return []
    zero = Decimal("0")
    return [{
        "period_start": dt.date(2026, 8, 1), "period_end": dt.date(2026, 8, 31),
        "engagements_active": 0, "clients_active": 0, "engagements_green": 0,
        "ceiling_hours_total": zero, "hours_to_date_total": zero, "ceiling_amount_total": zero,
        "revenue_to_date_total": zero, "cost_to_date_total": zero,
        "portfolio_burn_pct": None, "blended_margin_pct": None, "mean_health_score": None,
        "blended_margin_delta_pct": None, "mean_health_score_delta": None,
        "hours_to_date_delta": None, "engagements_active_delta": None,
        "scoring_model_version": "fake",
    }]


def _transactions(fake: FakeRdsData) -> dict[str, list[str]]:
    """Each transaction id's statements and ending, in order."""
    by_id: dict[str, list[str]] = {}
    current = None
    for op, kwargs in fake.calls:
        if op == "begin_transaction":
            current = f"tx-{len(by_id) + 1}"
            by_id[current] = []
            continue
        assert kwargs.get("transactionId") == current, f"{op} outside its transaction"
        by_id[current].append(kwargs["sql"] if op == "execute_statement" else op)
    return by_id


def test_call_counts_per_query_and_per_tool_call(aws, tools, record_property):
    """AC-12 (and the AC-17 handoff figure): four Data API calls per query, and twelve for
    one list_engagements call with the portfolio block, three queries each in its own
    transaction that starts with set_config."""
    fake = FakeRdsData()
    aws(fake)
    db.query("scoring_model_version")
    per_query = len(fake.calls)

    fake = FakeRdsData()
    aws(fake)
    payload(tools.call_as_configured("list_engagements", as_of_date=AS_OF))
    plain = len(fake.calls)

    fake = FakeRdsData(answer=_portfolio_head)
    aws(fake)
    body = payload(tools.call_as_configured("list_engagements", as_of_date=AS_OF, include_portfolio=True))
    with_portfolio = len(fake.calls)
    assert body["portfolio"] is not None

    transactions = _transactions(fake)
    assert len(transactions) == 3
    for statements in transactions.values():
        assert statements[0] == db.CALLER_SQL and statements[-1] == "commit_transaction"
        assert len(statements) == 3

    summary = (
        f"Data API calls: {per_query} per query; list_engagements {plain} without the portfolio "
        f"block, {with_portfolio} with it"
    )
    print(summary)
    record_property("data_api_calls", summary)
    assert per_query == 4, summary
    assert plain == 4, summary
    assert with_portfolio == 12, summary
