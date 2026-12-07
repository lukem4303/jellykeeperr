from __future__ import annotations

import asyncio
import json
import re
import time
from types import SimpleNamespace

from jellybot.dashboard import metrics, widgets
from jellybot.dashboard.types import DashboardContext, Widget
from jellybot.models import (
    ApprovalKind,
    Availability,
    EventCode,
    EventDelivery,
    MediaType,
    RequestSource,
    Severity,
)
from jellybot.models import RequestState as S

GUID = "0123456789abcdef0123456789abcdef"
LEAK_URL = "http://10.0.0.5/api?apikey=SECRET123"
EXPECTED_IDS = [
    "availability", "mode", "active_requests", "pending_approvals", "vpn", "services",
    "requests", "recent", "events", "system",
]
STATUSES = {"ok", "warn", "bad", "idle"}


class FakeHealth:
    """Stands in for workers.health.HealthMonitor: `state` plus the cached `summary()`."""

    def __init__(self, state=Availability.ONLINE, components=None, checked=True):
        self._state = state
        self._checked = checked
        now = time.time()
        self._components = components if components is not None else {
            "lmstudio": {"ok": True, "last_check_ok": True, "reachable": True, "consecutive_failures": 0,
                         "detail": "model loaded", "last_ok_at": now, "checked_at": now},
            "hermes": {"ok": True, "last_check_ok": True, "reachable": True, "consecutive_failures": 0,
                       "detail": "ok", "last_ok_at": now, "checked_at": now},
            "radarr": {"ok": True, "last_check_ok": True, "reachable": True, "consecutive_failures": 0,
                       "detail": "ok", "last_ok_at": now, "checked_at": now},
            # raw detail on purpose: the widget must redact it again before display
            "qbittorrent": {"ok": False, "last_check_ok": False, "reachable": False, "consecutive_failures": 2,
                            "detail": f"unreachable: {LEAK_URL}", "last_ok_at": None, "checked_at": now},
        }

    @property
    def state(self):
        return self._state

    def summary(self):
        return {"availability": self._state.value, "public": self._state.public, "model": "qwen-test",
                "require_model_loaded": True, "checked": self._checked, "components": self._components}


def make_ctx(settings, repo, health=None) -> DashboardContext:
    core = SimpleNamespace(s=settings, repo=repo)
    return DashboardContext(core=core, clients={}, health=health or FakeHealth(), hermes=None, telegram=None,
                            discord=None, started_at=time.time() - 3725)


async def seed(repo) -> None:
    async def new(title, key, media=MediaType.MOVIE, season=None):
        return await repo.create(source=RequestSource.DISCORD, idempotency_key=key, requester_id="111222333",
                                requester_name="Alice", media_type=media, title=title, year=2020, season=season)

    async def to(req, *states, **fields):
        for i, st in enumerate(states):
            await repo.transition(req.id, st, actor="test", **(fields if i == len(states) - 1 else {}))

    # downloading, with a secret-bearing release title, a guid and a download id
    alpha = await new("Alpha Movie", "k-alpha")
    await to(alpha, S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.DOWNLOADING)
    await repo.update_fields(alpha.id, progress=0.426, eta_seconds=3900, release_guid=GUID,
                             release_title=f"{LEAK_URL} Alpha.1080p", download_id="ABCDEF0123",
                             canonical_title="Alpha Movie (2020)")
    # failed with a leaky error message
    beta = await new("Beta Show", "k-beta", media=MediaType.TV, season=2)
    await to(beta, S.FAILED, error_code="not_found", error_message=f"{LEAK_URL} refused")
    # terminal: rejected, cancelled, available
    gamma = await new("Gamma", "k-gamma")
    await to(gamma, S.SEARCHING, S.AWAITING_APPROVAL, S.REJECTED)
    delta = await new("Delta", "k-delta")
    await to(delta, S.CANCELLED)
    epsilon = await new("Epsilon", "k-epsilon")
    await to(epsilon, S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.IMPORTING, S.AVAILABLE)
    # active: awaiting approval (with a pending approval), stalled, awaiting approval with a title secret
    zeta = await new("Zeta", "k-zeta")
    await to(zeta, S.SEARCHING, S.AWAITING_APPROVAL)
    await repo.create_approval(zeta.id, ApprovalKind.REQUEST, {"title": "Zeta"}, "hash1",
                               proposed_by="system", ttl_s=3600)
    eta = await new("Eta", "k-eta")
    await to(eta, S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.DOWNLOADING, S.STALLED)
    theta = await new("Theta apikey=SECRET999", "k-theta")
    await to(theta, S.SEARCHING, S.AWAITING_APPROVAL)

    await repo.enqueue_event(code=EventCode.NO_QUALIFYING_RELEASE, severity=Severity.WARNING,
                             request_id=alpha.id, state="downloading", payload={"x": 1},
                             fingerprint="f1", cooldown_s=0)
    eid = await repo.enqueue_event(code=EventCode.SERVICE_UNREACHABLE, severity=Severity.ERROR,
                                   request_id=None, state=None, payload={}, fingerprint="f2", cooldown_s=0)
    await repo.set_event_delivery(eid, EventDelivery.ANSWERED)

    for key in ("n1", "n2", "n3"):
        await repo.enqueue_notification("telegram", key, {"text": key})
    due = await repo.due_notifications(limit=1)
    await repo.mark_notification(due[0]["id"], sent=True)  # leaves 2 unsent


def check_shape(w: Widget) -> None:
    d = w.data
    if w.kind == "stat":
        assert {"value", "unit", "status"} <= d.keys(), w.id
        assert d["status"] in STATUSES
    elif w.kind == "health":
        for it in d["items"]:
            assert {"name", "status", "detail"} <= it.keys()
            assert it["status"] in STATUSES
    elif w.kind == "table":
        assert d["columns"]
        for row in d["rows"]:
            assert len(row) == len(d["columns"])
        assert "empty" in d
    elif w.kind == "list":
        for it in d["items"]:
            assert {"text", "status"} <= it.keys()
            assert it["status"] in STATUSES
    else:  # pragma: no cover
        raise AssertionError(f"unknown kind {w.kind}")


async def test_every_widget_present_with_contract_shape(settings, repo):
    await seed(repo)
    ws = await widgets.collect_widgets(make_ctx(settings, repo))
    assert [w.id for w in ws] == EXPECTED_IDS  # sorted by order
    for w in ws:
        check_shape(w)
    by = {w.id: w for w in ws}

    assert by["availability"].kind == "stat" and by["availability"].data["value"] == "online"
    assert by["availability"].data["status"] == "ok"
    assert by["mode"].data["value"] == "DRY RUN"  # settings default
    assert by["active_requests"].data["value"] == 4  # alpha, zeta, eta, theta
    assert by["pending_approvals"].data["value"] == 1
    assert by["pending_approvals"].data["trend"].startswith("oldest ")

    services = {it["name"]: it for it in by["services"].data["items"]}
    assert services["LM Studio model"]["status"] == "ok"
    assert services["LM Studio model"]["detail"].startswith("qwen-test: ")
    assert services["qBittorrent"]["status"] == "bad"
    assert services["OpenSubtitles"]["detail"] == "not configured"

    table = by["requests"].data
    assert table["columns"] == ["ID", "Title", "State", "Progress %", "ETA"]
    rows = {r[1]: r for r in table["rows"]}
    assert set(rows) == {"Alpha Movie (2020)", "Zeta", "Eta", "Theta apikey=[REDACTED]"}
    assert rows["Alpha Movie (2020)"][2:] == ["Downloading", 43, "1h 05m"]
    assert rows["Zeta"][3] == "n/a"

    recent_items = {it["text"]: it for it in by["recent"].data["items"]}
    assert set(recent_items) == {"Beta Show", "Gamma", "Delta", "Epsilon"}
    assert recent_items["Beta Show"]["status"] == "bad"
    assert "not_found" in recent_items["Beta Show"]["meta"]
    assert recent_items["Gamma"]["status"] == "warn"
    assert recent_items["Delta"]["status"] == "idle"
    assert recent_items["Epsilon"]["status"] == "ok"

    events_items = by["events"].data["items"]
    assert {it["text"] for it in events_items} == {"NO_QUALIFYING_RELEASE", "SERVICE_UNREACHABLE"}

    system = dict(by["system"].data["rows"])
    assert system["Uptime"] == "1h 02m"
    assert system["Outbox backlog"] == 2
    assert system["Version"] == "0.1.0"
    assert system["DB size"] != "n/a"
    assert system["Process RSS"] != "n/a"


async def test_secrets_urls_and_guids_never_leave_the_widgets(settings, repo):
    await seed(repo)
    ws = await widgets.collect_widgets(make_ctx(settings, repo))
    blob = json.dumps([w.to_dict() for w in ws])
    for needle in ("SECRET123", "SECRET999", "10.0.0.5", "http://", GUID, "ABCDEF0123", "111222333", "Alice"):
        assert needle not in blob, needle
    assert "<http-url>" in blob  # the redacted URL is still visibly marked


async def test_provider_exception_is_isolated(settings, repo, monkeypatch):
    @widgets.widget_provider("boom", "Boom", order=5)
    async def boom(ctx):
        raise RuntimeError(f"leaky message {LEAK_URL}")

    async def good(ctx):
        return [Widget(id="good", title="Good", kind="stat", data={"value": 1, "unit": "", "status": "ok"},
                       order=6)]

    monkeypatch.setattr(widgets, "PROVIDERS", [boom, good])
    ws = await widgets.collect_widgets(make_ctx(settings, repo))
    assert [w.id for w in ws] == ["boom", "good"]
    assert ws[0].kind == "list" and ws[0].title == "Boom"
    assert ws[0].data == {"items": [{"text": "unavailable", "status": "bad"}]}
    assert "10.0.0.5" not in json.dumps([w.to_dict() for w in ws])


async def test_hanging_provider_times_out(settings, repo, monkeypatch):
    monkeypatch.setattr(widgets, "PROVIDER_TIMEOUT_S", 0.05)

    @widgets.widget_provider("hang", "Hang", order=1)
    async def hang(ctx):
        await asyncio.sleep(30)
        return []

    async def good(ctx):
        return [Widget(id="good", title="Good", kind="stat", data={"value": 1, "unit": "", "status": "ok"},
                       order=2)]

    monkeypatch.setattr(widgets, "PROVIDERS", [hang, good])
    t0 = time.monotonic()
    ws = await widgets.collect_widgets(make_ctx(settings, repo))
    assert time.monotonic() - t0 < 5
    assert [w.id for w in ws] == ["hang", "good"]
    assert ws[0].data["items"][0]["text"] == "unavailable"


def test_default_provider_timeout_is_three_seconds():
    assert widgets.PROVIDER_TIMEOUT_S == 3.0
    assert len(widgets.PROVIDERS) == len(EXPECTED_IDS)


def test_helpers_format_values():
    assert widgets.duration(3900) == "1h 05m"
    assert widgets.duration(59) == "59s"
    assert widgets.duration(None) == "n/a"
    assert widgets.bytes_human(2 * 1024**3) == "2.0 GB"
    assert widgets.bytes_human(None) == "n/a"
    assert widgets.percent(0.426) == 43
    assert widgets.percent(None) == "n/a"
    assert widgets.percent(2.0) == 100


def test_memory_limit_from_cgroup_file(tmp_path, monkeypatch):
    f = tmp_path / "memory.max"
    monkeypatch.setattr(widgets, "CGROUP_MEMORY_MAX", str(f))
    assert widgets.memory_limit_text() == "n/a"  # missing file degrades, never raises
    f.write_text("max\n")
    assert widgets.memory_limit_text() == "unlimited"
    f.write_text(f"{512 * 1024**2}\n")
    assert widgets.memory_limit_text() == "512 MB"


SAMPLE_LINE = re.compile(
    r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{(?:[^"}\\]|"(?:[^"\\]|\\.)*")*\})? (-?[0-9.eE+-]+|NaN|\+Inf|-Inf)$'
)


def _samples(text: str) -> tuple[dict[tuple[str, str], float], set[str]]:
    samples: dict[tuple[str, str], float] = {}
    declared: set[str] = set()
    for line in text.splitlines():
        if line.startswith("# HELP "):
            declared.add(line.split()[2])
            continue
        if line.startswith("# TYPE "):
            parts = line.split()
            assert parts[3] in {"gauge", "counter"}, line
            continue
        assert not line.startswith("#"), line
        m = SAMPLE_LINE.match(line)
        assert m, f"not exposition format: {line!r}"
        samples[(m.group(1), m.group(2) or "")] = float(m.group(3))
    return samples, declared


async def test_prometheus_output_parses_and_has_expected_values(settings, repo):
    await seed(repo)
    text = await metrics.render_prometheus(make_ctx(settings, repo))
    assert text.endswith("\n")
    samples, declared = _samples(text)

    assert samples[("jellybot_up", "")] == 1
    assert samples[("jellybot_requests", '{state="downloading"}')] == 1
    assert samples[("jellybot_requests", '{state="awaiting_approval"}')] == 2  # zeta and theta
    assert samples[("jellybot_requests", '{state="available"}')] == 1
    assert samples[("jellybot_requests", '{state="stalled"}')] == 1
    assert samples[("jellybot_requests", '{state="cancelled"}')] == 1
    assert samples[("jellybot_availability", '{state="online"}')] == 1
    assert samples[("jellybot_availability", '{state="offline"}')] == 0
    assert samples[("jellybot_pending_approvals", "")] == 1
    assert samples[("jellybot_service_up", '{service="qbittorrent"}')] == 0
    assert samples[("jellybot_service_up", '{service="lmstudio"}')] == 1
    assert samples[("jellybot_events", '{delivery="answered"}')] == 1
    assert samples[("jellybot_outbox_backlog", "")] == 2
    assert samples[("jellybot_dry_run", "")] == 1
    assert ("jellybot_process_resident_bytes", "") in samples  # linux CI / dev hosts have /proc
    for name in ("jellybot_up", "jellybot_availability", "jellybot_requests", "jellybot_pending_approvals",
                 "jellybot_service_up", "jellybot_events", "jellybot_outbox_backlog", "jellybot_dry_run"):
        assert name in declared, name
    for needle in ("SECRET123", "10.0.0.5", GUID, "111222333"):
        assert needle not in text, needle


async def test_prometheus_label_values_are_escaped(settings, repo):
    comps = {'odd"name\\x': {"ok": False, "last_check_ok": False, "reachable": False, "consecutive_failures": 1,
                             "detail": "down", "checked_at": time.time()}}
    ctx = make_ctx(settings, repo, FakeHealth(components=comps))
    text = await metrics.render_prometheus(ctx)
    assert 'jellybot_service_up{service="odd\\"name\\\\x"} 0' in text
    samples, _ = _samples(text)  # still parses line by line
    assert ("jellybot_service_up", '{service="odd\\"name\\\\x"}') in samples


async def test_failing_metric_is_omitted_not_raised(settings, repo):
    class BrokenSummary(FakeHealth):
        def summary(self):
            raise RuntimeError("health summary unavailable")

    text = await metrics.render_prometheus(make_ctx(settings, repo, BrokenSummary()))
    assert "jellybot_up 1" in text
    assert "jellybot_availability" in text
    assert "jellybot_service_up" not in text  # omitted, with its HELP/TYPE lines
