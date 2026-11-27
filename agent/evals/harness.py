"""Shared harness for the acceptance tests and the eval runner.

Builds a throwaway catalogue from the TEST FIXTURES (never ``agent/data``), and an engine adapter
that runs the REAL ``engine.run_turn`` (real ADK runner, tools, guard, safety) with a scripted
``FakeLlm`` per (business_id, session_id). Plug it into the REAL FastAPI app with
``create_app(engine=...)`` and talk to it over ``httpx.ASGITransport``: no network, no API key.

    h = Harness.build(tmp_path)
    h.script("demo", SID, call("search_products", query="oily"), final("Try this.", pick_skus=[...]))
    async with h.client() as c:
        r = await c.post("/v1/chat", json=h.body("which serum for oily skin?"))
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path
from typing import Any, Callable

import httpx

from ijoms_agent import engine as engine_mod
from ijoms_agent.catalogue import CatalogueRepo, JsonCatalogueRepo
from ijoms_agent.config import Settings
from ijoms_agent.models import Business, SessionState, TurnResult
from ijoms_agent.service import create_app
from ijoms_agent.testing.fake_llm import FakeLlm

AGENT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = AGENT_ROOT / "tests" / "fixtures"
DEMO_FIXTURE = FIXTURES / "businesses" / "demo"
DEMO2_FIXTURE = FIXTURES / "demo2"

SID = "qa_session_00000000001"
SID2 = "qa_session_00000000002"
IP = "198.51.100.7"

ORDER_ALL: dict[str, Any] = dict(
    items=[{"sku": "GR-SERUM-30", "qty": 2}], name="Ada", phone="0803 123 4567",
    city="Lagos", address="1 Allen Avenue",
)


def build_catalogue(dest: Path, mutate: Callable[[list[dict]], None] | None = None) -> Path:
    """Copy demo + demo2 fixtures into ``dest`` (a tmp dir). ``mutate`` may edit demo products."""
    shutil.copytree(DEMO_FIXTURE, dest / "demo")
    shutil.copytree(DEMO2_FIXTURE, dest / "demo2")
    if mutate is not None:
        path = dest / "demo" / "products.json"
        products = json.loads(path.read_text(encoding="utf-8"))
        mutate(products)
        path.write_text(json.dumps(products), encoding="utf-8")
    return dest


def null_field(sku: str, *fields: str) -> Callable[[list[dict]], None]:
    """A catalogue mutation: set ``fields`` of product ``sku`` to null (missing information)."""
    def _m(products: list[dict]) -> None:
        for p in products:
            if p["sku"] == sku:
                for f in fields:
                    p[f] = None
    return _m


def qa_settings(data_dir: Path, **kw: Any) -> Settings:
    base = Settings(
        google_api_key="", data_dir=data_dir, retry_attempts=3, model_attempt_timeout_s=5,
        request_timeout_s=10, rate_limit_ip_per_min=1000, rate_limit_session_per_min=1000,
        daily_ai_call_cap=100_000,
    )
    return dataclasses.replace(base, **kw)


class RealEngine:
    """The real engine with a scripted model per session. ``llm=None`` means a real Gemini call
    (only the live eval runner does that)."""

    def __init__(self, settings: Settings, live: bool = False) -> None:
        self.settings = settings
        self.live = live
        self.fakes: dict[tuple[str, str], FakeLlm] = {}
        self.results: list[TurnResult] = []

    def fake(self, business_id: str, session_id: str) -> FakeLlm:
        return self.fakes.setdefault((business_id, session_id), FakeLlm())

    def script(self, business_id: str, session_id: str, *steps: Any) -> FakeLlm:
        return self.fake(business_id, session_id).add(*steps)

    async def run_turn(self, business: Business, repo: CatalogueRepo, state: SessionState,
                       message: str) -> TurnResult:
        llm = None if self.live else self.fake(business.business_id, state.session_id)
        res = await engine_mod.run_turn(business, repo, state, message, llm=llm, settings=self.settings)
        self.results.append(res)
        return res


@dataclasses.dataclass
class Harness:
    data_dir: Path
    settings: Settings
    repo: JsonCatalogueRepo
    engine: RealEngine
    app: Any

    @classmethod
    def build(cls, tmp_path: Path, mutate: Callable[[list[dict]], None] | None = None,
              live: bool = False, **settings_kw: Any) -> "Harness":
        data = build_catalogue(tmp_path / "catalogue", mutate)
        settings = qa_settings(data, **settings_kw)
        repo = JsonCatalogueRepo(data)
        eng = RealEngine(settings, live=live)
        app = create_app(settings, repo=repo, engine=eng, configure_logging=False)
        return cls(data, settings, repo, eng, app)

    def script(self, *steps: Any, bid: str = "demo", sid: str = SID) -> FakeLlm:
        return self.engine.script(bid, sid, *steps)

    def client(self, ip: str = IP) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app, client=(ip, 41000))
        return httpx.AsyncClient(transport=transport, base_url="http://qa.test")

    @staticmethod
    def body(message: str, sid: str = SID, bid: str = "demo") -> dict[str, str]:
        return {"business_id": bid, "session_id": sid, "message": message}

    @property
    def last(self) -> TurnResult:
        return self.engine.results[-1]

    async def chat(self, c: httpx.AsyncClient, message: str, *steps: Any, sid: str = SID,
                   bid: str = "demo", status: int = 200) -> tuple[dict, list[Any]]:
        """POST one turn with ``steps`` scripted for the model. Returns (json, model requests of
        THIS turn). Asserts the status and that every scripted step was used."""
        fake = self.script(*steps, bid=bid, sid=sid)
        before = len(fake.requests)
        r = await c.post("/v1/chat", json=self.body(message, sid, bid))
        assert r.status_code == status, r.text
        assert fake.remaining == 0, "the engine did not use every scripted step"
        return r.json(), fake.requests[before:]


def dump(req: Any) -> str:
    """Everything the model was sent in one request (messages and tool results) as text."""
    return json.dumps([c.model_dump(mode="json") for c in (req.contents or [])], ensure_ascii=False)
