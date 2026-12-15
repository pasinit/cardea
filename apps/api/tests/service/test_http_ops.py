"""HTTP API tools declared in the host file (ADR-048 slice b): `http.call` against a mock API."""

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cardea_http_ops import Http
from cardea_http_ops.config import HttpConfig

from cardea.service.operations import OperationContext, OperationRejected

SECRET = "tok_TEST" + "q7Xz" * 6
SEEN: list[httpx.Request] = []


def context(role: str = "eng.dev") -> OperationContext:
    group, pool = role.split(".")
    return OperationContext(
        task_id="t",
        namespace="eng",
        receipt_id="r",
        deadline=datetime.now(UTC) + timedelta(seconds=60),
        effect_key="effect-1",
        group=group,
        pool=pool,
    )


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def answer(request: httpx.Request) -> httpx.Response:
    SEEN.append(request)
    if request.url.path.endswith("/redirect"):
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})
    if request.url.path.endswith("/big"):
        return httpx.Response(200, text="x" * 5000)
    if request.method == "POST":
        return httpx.Response(201, json={"created": json.loads(request.content)})
    return httpx.Response(200, json={"path": request.url.raw_path.decode()})


def config(**changes: Any) -> HttpConfig:
    api = {
        "base_url": "https://billing.example/v1",
        "roles": ["eng.dev"],
        "credential": "billing-token",
        "operations": {
            "get_invoice": {"method": "GET", "path": "/invoices/{id}", "query": ["expand"]},
            "create_invoice": {"method": "POST", "path": "/invoices", "body": True},
            "redirect": {"method": "GET", "path": "/redirect"},
            "big": {"method": "GET", "path": "/big"},
        },
        **changes,
    }
    return HttpConfig.model_validate({"apis": {"billing": api}})


def http(**changes: Any) -> Http:
    SEEN.clear()
    return Http(config(**changes), httpx.MockTransport(answer))


def args(operation: str, **arguments: Any) -> dict[str, Any]:
    return {"api": "billing", "operation": operation, "client_key": "c1", **arguments}


def test_an_api_registered_by_config_answers() -> None:
    request = args("get_invoice", path={"id": "42"}, query={"expand": True})
    out = run(http().call(request, context()))
    assert out["status"] == 200 and out["ok"] is True
    assert out["json"] == {"path": "/v1/invoices/42?expand=true"}
    assert "Idempotency-Key" not in SEEN[0].headers
    assert not any(k.lower() in ("authorization", "cookie") for k in SEEN[0].headers)


def test_a_write_carries_the_effect_key_as_idempotency_key() -> None:
    out = run(http().call(args("create_invoice", body={"cents": 5}), context()))
    assert out["status"] == 201 and out["json"] == {"created": {"cents": 5}}
    assert SEEN[0].headers["Idempotency-Key"] == "effect-1"


def test_a_role_without_the_api_and_an_unknown_operation_are_refused() -> None:
    with pytest.raises(OperationRejected) as refused:
        run(http().call(args("create_invoice", body={}), context("eng.product")))
    assert refused.value.code == "api_not_allowed"
    with pytest.raises(OperationRejected) as refused:
        run(http().call({**args("get_invoice"), "api": "other"}, context()))
    assert refused.value.code == "api_not_allowed"
    with pytest.raises(OperationRejected) as refused:
        run(http().call(args("delete_invoice"), context()))
    assert refused.value.code == "operation_not_allowed"
    assert SEEN == []


def test_a_path_value_cannot_leave_its_segment() -> None:
    for value in (".", ".."):
        with pytest.raises(OperationRejected) as refused:
            run(http().call(args("get_invoice", path={"id": value}), context()))
        assert refused.value.code == "argument_invalid"
        assert SEEN == []
    for value, encoded in (("a b?x#y", "a%20b%3Fx%23y"), ("../admin", "..%2Fadmin")):
        out = run(http().call(args("get_invoice", path={"id": value}), context()))
        assert out["json"] == {"path": f"/v1/invoices/{encoded}"}
    assert SEEN[0].url.host == "billing.example"


def test_arguments_outside_the_operation_are_refused() -> None:
    bad = (
        args("get_invoice"),
        args("get_invoice", path={"id": "1", "x": "2"}),
        args("get_invoice", path={"id": "1"}, query={"debug": "1"}),
        args("get_invoice", path={"id": "1"}, body={"a": 1}),
        args("create_invoice"),
        args("get_invoice", path={"id": {"a": 1}}),
    )
    for arguments in bad:
        with pytest.raises(OperationRejected) as refused:
            run(http().call(arguments, context()))
        assert refused.value.code == "argument_invalid"
    assert SEEN == []


def test_a_redirect_is_never_followed() -> None:
    out = run(http().call(args("redirect"), context()))
    assert out["status"] == 302 and out["ok"] is False
    assert [r.url.host for r in SEEN] == ["billing.example"]


def test_output_is_bounded() -> None:
    out = run(http(max_output_bytes=1024).call(args("big"), context()))
    assert out["truncated"] is True and len(str(out["text"]).encode()) <= 1024


def test_a_connection_failure_names_a_class_only() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom billing.example")

    with pytest.raises(RuntimeError) as failed:
        run(Http(config(), httpx.MockTransport(refuse)).call(args("big"), context()))
    assert "billing.example" not in str(failed.value) and "ConnectError" in str(failed.value)


def test_the_host_file_has_no_place_for_a_secret_or_a_stray_endpoint() -> None:
    for extra in ({"headers": {"Authorization": "x"}}, {"env": {"A": "b"}}):
        with pytest.raises(ValueError):
            config(**extra)
    for url in (
        "http://billing.example/v1",
        "https://u:p@billing.example/v1",
        "https://billing.example/v1?key=1",
    ):
        with pytest.raises(ValueError):
            config(base_url=url)
    for path in ("/a/../b", "https://evil.example/x", "no-slash"):
        with pytest.raises(ValueError):
            config(operations={"x": {"method": "GET", "path": path}})
    with pytest.raises(ValueError):
        config(operations={"x": {"method": "GET", "path": "/a", "body": True}})


# Through the kernel: the real grant check, the receipt and the logs.

import test_email_ops as base  # noqa: E402
from cardea_http_ops import descriptors, handlers  # noqa: E402
from test_agent_runs import FakeSession, call  # noqa: E402

from cardea.runtime.agent_session import SessionResult  # noqa: E402
from cardea.service.agent_run_runtime import AgentRunRuntime  # noqa: E402
from cardea.service.kernel import Kernel  # noqa: E402
from cardea.service.models import RIGHTS, AgentRunRequest  # noqa: E402

HTTP_GRANTS = (*RIGHTS, "models.invoke", "http.call", "mailbox.inbox")
SESSION = FakeSession()
BASE_POOL = base.pool


def pool_for(name: str) -> dict[str, Any]:
    pool = BASE_POOL(name)
    # Only `dev` holds the grant and is offered the operation.
    pool["grants"] = list(
        HTTP_GRANTS if name == "dev" else (*RIGHTS, "models.invoke", "mailbox.inbox")
    )
    pool["run"] = {
        **pool["run"],
        "operations": ["http.call"] if name == "dev" else ["mailbox.inbox"],
        "context": [],
    }
    return pool


@pytest.fixture
def kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Kernel]:
    monkeypatch.setattr(base, "GRANTS", HTTP_GRANTS)
    monkeypatch.setattr(base, "pool", pool_for)
    monkeypatch.setattr(base, "descriptors", descriptors)
    monkeypatch.setattr(base, "handlers", lambda _: handlers(http()))
    instance = base.build_kernel(tmp_path, monkeypatch, SESSION, None)  # type: ignore[arg-type]
    try:
        yield instance
    finally:
        instance.database.close()


def run_member(kernel: Kernel, member: str, arguments: dict[str, Any]) -> Any:
    results: list[Any] = []

    async def script(client: Any, request: Any) -> SessionResult:
        results.append(await call(client, "http-call", **arguments))
        return SessionResult(text="Done.", is_error=False)

    SESSION.scripts.append(script)
    with kernel.database.read() as conn:
        definition = conn.exec_driver_sql(
            "SELECT definition_json FROM triggers WHERE trigger_id=?", (f"{member}.t0",)
        ).scalar_one()
    template = json.loads(definition)["template"]
    request = AgentRunRequest.model_validate(
        {**template, "request_id": f"{member}.run-{next(base.STEPS)}"}
    )
    task_id = kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id
    AgentRunRuntime(kernel).execute(task_id)
    return results[0]


@pytest.mark.loopback
def test_through_the_kernel_a_call_needs_the_grant(kernel: Kernel) -> None:
    arguments = args("create_invoice", body={"cents": 9})
    ok = run_member(kernel, "eng.dev.0", arguments)
    assert not ok.is_error, base.text(ok)
    assert ok.structured_content["json"] == {"created": {"cents": 9}}
    denied = run_member(kernel, "eng.product.0", arguments)
    assert denied.is_error
    assert len(SEEN) == 1
