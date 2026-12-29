"""Discord + Telegram front-ends: authorization, rendering safety, throttle, owner gate, callbacks.

Real Core + Repo (SQLite in tmp_path); Discord/Telegram I/O replaced by small fakes. Nothing
connects to the network.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from jellybot import approvals, db
from jellybot.bots import render
from jellybot.bots.discord_bot import (
    REFUSAL,
    Caller,
    DiscordBot,
    EditThrottle,
    build_embed,
    idempotency_key,
    is_authorized,
)
from jellybot.bots.telegram_bot import TelegramBot
from jellybot.core import OFFLINE_MESSAGE, Core
from jellybot.models import ApprovalKind, Availability, MediaType, RequestSource
from jellybot.models import RequestState as S
from jellybot.sanitize import discord_escape, html_escape

SECRET = b"t" * 32
HOSTILE = "<b>x</b> & @everyone"
ENTITY_OK = ("&amp;", "&lt;", "&gt;")


# --- fakes -----------------------------------------------------------------------------

class FakeAvail:
    def __init__(self, st: Availability = Availability.ONLINE):
        self.state = st

    def summary(self) -> dict:
        return {"hermes": "up"}


class FakeTG:
    """Stands in for telegram.Bot: records every outgoing call."""

    def __init__(self):
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.markup_edits: list[dict] = []
        self._next_id = 100

    async def send_message(self, *, chat_id, text, reply_markup=None, **kw):
        self._next_id += 1
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, *, chat_id, message_id, text, reply_markup=None, **kw):
        self.edits.append({"message_id": message_id, "text": text, "reply_markup": reply_markup})

    async def edit_message_reply_markup(self, *, chat_id, message_id, reply_markup=None, **kw):
        self.markup_edits.append({"message_id": message_id, "reply_markup": reply_markup})


class FakeQuery:
    def __init__(self, data: str, user_id: int, chat_id: int, text_html: str = "CARD"):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=7, text_html=text_html)
        self.answers: list[str | None] = []

    async def answer(self, text=None, **kw):
        self.answers.append(text)


class FakeRow:
    """Stands in for db.RequestRow: the attributes render.py reads."""

    def __init__(self, **overrides):
        self.data = {
            "public_id": "R1",
            "title": "Nosferatu",
            "canonical_title": None,
            "year": 1922,
            "season": None,
            "media_type": "movie",
            "requester_name": "Alice",
            "state": "awaiting_approval",
            "source": "discord",
            "requester_id": "1",
            "progress": None,
            "eta_seconds": None,
            "error_code": None,
            "error_message": None,
            "release_title": None,
            "subtitle_status": None,
            "retries": 0,
            "tmdb_id": None,
            "tvdb_id": None,
            "imdb_id": None,
        }
        self.data.update(overrides)

    def __getattr__(self, k):
        try:
            return self.data[k]
        except KeyError as e:
            raise AttributeError(k) from e

    @property
    def state_enum(self) -> S:
        return S(self.data["state"])


def make_core(settings, repo, st: Availability = Availability.ONLINE):
    core = Core(settings, repo, FakeAvail(st))
    core.set_callback_secret(SECRET)
    tg = FakeTG()
    owner = TelegramBot(core, settings, bot=tg)
    core.owner = owner
    return core, owner, tg


def dsettings(settings, **overrides):
    base = {"discord_guild_ids": [1], "discord_channel_ids": [], "discord_user_ids": [], "discord_role_ids": []}
    base.update(overrides)
    return settings.model_copy(update=base)


def caller(**overrides) -> Caller:
    base = {"user_id": 42, "user_name": "Alice", "guild_id": 1, "channel_id": 10, "parent_channel_id": None,
            "role_ids": frozenset(), "event_id": 555}
    base.update(overrides)
    return Caller(**base)


def card_buttons(tg: FakeTG) -> tuple[str, str, str]:
    ok_btn, no_btn = tg.sent[-1]["reply_markup"].inline_keyboard[0][:2]
    token = approvals.decode_callback(SECRET, ok_btn.callback_data).token
    return ok_btn.callback_data, no_btn.callback_data, token


def embed_text(e) -> str:
    parts = [e.title or "", e.description or "", e.footer.text or ""]
    parts += [f"{f.name} {f.value}" for f in e.fields]
    return "\n".join(parts)


def entities_ok(text: str) -> bool:
    """Every '&' in Telegram HTML starts a complete entity (no split `&am`)."""
    return all(m in ENTITY_OK for m in re.findall(r"&\w*;?", text))


async def active_count(repo) -> int:
    return len(await repo.list_by_state(db.ACTIVE_STATES))


async def submit_discord(core, bot, *, event_id=555, title="Nosferatu", year=1922, media_type=MediaType.MOVIE,
                         season=None):
    return await bot.submit(caller(event_id=event_id), title=title, year=year, media_type=media_type,
                            season=season)


async def submit_telegram_request(core, repo, key="discord:9", title="Nosferatu"):
    """Submitted request (RESOLVING). No owner card exists yet: see propose_card."""
    res = await core.submit_request(source=RequestSource.DISCORD, idempotency_key=key, requester_id="42",
                                    requester_name="Alice", media_type=MediaType.MOVIE, title=title,
                                    year=1922, season=None)
    return res.request


async def propose_card(core, repo, req):
    """What the pipeline does after a search: SEARCHING -> AWAITING_APPROVAL with the REQUEST card (+ Find another)."""
    req = await repo.transition(req.id, S.SEARCHING, actor="test")
    req = await repo.transition(req.id, S.AWAITING_APPROVAL, actor="test", expect=S.SEARCHING)
    await core.create_approval_quietly(req, ApprovalKind.ALTERNATIVE, {"action": "alternative"},
                                       proposed_by="system", supersede=False)
    body = {"requester": "Alice", "source": "discord", "media_type": "movie", "title": req.title, "year": 1922,
            "season": None, "release": {"guid": "g1", "title": "Nosferatu.1922.1080p.WEB-DL.x265", "size_bytes": 1,
                                        "seeders": 50}, "policy_checks": []}
    await core.propose(req, ApprovalKind.REQUEST, body, proposed_by="system", supersede=False)
    return await repo.get(req.id)


async def move(repo, rid, *states):
    for target in states:
        await repo.transition(rid, target, actor="test")


# --- Discord: authorization --------------------------------------------------------------

@pytest.mark.parametrize(
    "cfg, who, expected",
    [
        ({"discord_guild_ids": []}, {}, False),                      # empty guild list refuses everything
        ({}, {"guild_id": 2}, False),                                 # guild not allowlisted
        ({}, {"guild_id": None}, False),                              # direct message
        ({}, {}, True),                                               # allowed guild, no further lists
        ({"discord_channel_ids": [99]}, {}, False),                   # channel list excludes this channel
        ({"discord_channel_ids": [10]}, {}, True),
        ({"discord_channel_ids": [99]}, {"parent_channel_id": 99}, True),  # thread under an allowed channel
        ({"discord_user_ids": [7]}, {}, False),                       # user list excludes caller
        ({"discord_user_ids": [42]}, {}, True),
        ({"discord_role_ids": [5]}, {}, False),                       # role list, caller lacks it
        ({"discord_role_ids": [5]}, {"role_ids": frozenset({5})}, True),
        ({"discord_channel_ids": [10], "discord_user_ids": [7]}, {}, False),  # lists combine with AND
    ],
)
def test_authorization_matrix(settings, cfg, who, expected):
    s = dsettings(settings, **cfg)
    assert is_authorized(s, caller(**who)) is expected


async def test_unauthorized_command_writes_nothing(settings, repo):
    s = dsettings(settings)
    core, _owner, tg = make_core(s, repo)
    bot = DiscordBot(core, s)
    bad = caller(guild_id=2)
    res = await bot.submit(bad, title="Nosferatu", year=1922, media_type=MediaType.MOVIE, season=None)
    assert not res.ok and res.message == REFUSAL and res.request is None
    assert await active_count(repo) == 0
    assert tg.sent == []
    assert bot.status_text(bad) == REFUSAL
    assert await bot.requests_text(bad) == REFUSAL
    assert bot.help_text(bad) == REFUSAL
    assert await bot.autocomplete(bad, "Du") == []


async def test_submit_is_idempotent_on_interaction_id(settings, repo):
    s = dsettings(settings)
    core, _owner, tg = make_core(s, repo)
    bot = DiscordBot(core, s)
    c = caller(event_id=555)
    assert idempotency_key(c) == "discord:555"
    first = await bot.submit(c, title="Nosferatu", year=1922, media_type=MediaType.MOVIE, season=None)
    again = await bot.submit(c, title="Nosferatu", year=1922, media_type=MediaType.MOVIE, season=None)
    assert first.ok and again.ok
    assert first.request.id == again.request.id
    assert (await repo.get(first.request.id)).idempotency_key == "discord:555"
    assert await active_count(repo) == 1
    assert tg.sent == []  # nothing is sent to the owner at submit; the card comes after the search


async def test_offline_message_passes_through_exactly(settings, repo):
    s = dsettings(settings, ai_required_for_requests=True)
    core, _owner, tg = make_core(s, repo, Availability.OFFLINE)
    bot = DiscordBot(core, s)
    res = await bot.submit(caller(), title="Nosferatu", year=1922, media_type=MediaType.MOVIE, season=None)
    assert res.message == "Jellykeeperr is currently offline. Please try again later."
    assert res.message == OFFLINE_MESSAGE
    assert res.request is None and tg.sent == []
    assert bot.status_text(caller()) == "Jellykeeperr is **offline**."


async def test_ai_offline_does_not_block_requests_by_default(settings, repo):
    s = dsettings(settings)
    core, _owner, _tg = make_core(s, repo, Availability.OFFLINE)
    bot = DiscordBot(core, s)
    res = await bot.submit(caller(), title="Nosferatu", year=1922, media_type=MediaType.MOVIE, season=None)
    assert res.ok and res.request is not None
    assert bot.status_text(caller()) == "Jellykeeperr is **online**."


async def test_tv_without_season_is_refused_before_any_write(settings, repo):
    s = dsettings(settings)
    core, _owner, tg = make_core(s, repo)
    bot = DiscordBot(core, s)
    res = await submit_discord(core, bot, media_type=MediaType.TV, season=None)
    assert not res.ok and "season" in res.message
    assert await active_count(repo) == 0 and tg.sent == []


# --- Discord: rendering never leaks internals -----------------------------------------------

async def test_status_hides_release_tracker_url_and_secrets(settings, repo):
    s = dsettings(settings)
    core, _owner, _tg = make_core(s, repo)
    bot = DiscordBot(core, s)
    res = await submit_discord(core, bot)
    rid = res.request.id
    await move(repo, rid, S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.DOWNLOADING)
    await repo.update_fields(
        rid, release_title="Movie.2020.1080p-GRP[tracker.org]", release_guid="guid-1",
        error_message="connect failed at http://10.0.0.5:7878/api?apikey=abc", error_code="HTTP_500",
        progress=0.42, eta_seconds=600,
    )
    req = await repo.get(rid)
    rendered = [embed_text(build_embed(req)), render.public_status_line(req)]
    await move(repo, rid, S.FAILED)
    failed = await repo.get(rid)
    rendered += [embed_text(build_embed(failed)), render.public_status_line(failed)]
    for text in rendered:
        assert "Nosferatu" in text  # the render really happened
        for leak in ("Movie.2020", "GRP", "tracker", "10.0.0.5", "7878", "apikey", "abc", "http", "HTTP_500"):
            assert leak not in text, leak


@pytest.mark.parametrize(
    "code, friendly",
    [
        ("not_found", "Couldn't find that title. Check the name and year."),
        ("dry_run", "Test mode: approved but not downloaded"),
    ],
)
def test_known_failure_codes_get_friendly_public_text(code, friendly):
    row = FakeRow(state="failed", error_code=code, error_message="secret http://10.0.0.5/x?apikey=abc")
    embed = render.discord_status_embed(row)
    assert ("Details", friendly, False) in embed["fields"]
    assert friendly in render.public_status_line(row)
    for text in (embed_text(build_embed_from(row)), render.public_status_line(row)):
        assert "10.0.0.5" not in text and "apikey" not in text and "abc" not in text
    assert render.public_status_label("failed") == render.FAILED_PUBLIC


def test_unknown_failure_code_stays_generic_and_never_shows_error_message():
    row = FakeRow(state="failed", error_code="weird_internal_thing", error_message="boom http://10.0.0.5")
    embed = render.discord_status_embed(row)
    assert [f[0] for f in embed["fields"]] == ["Status"]
    assert embed["fields"][0][1] == render.FAILED_PUBLIC
    assert "boom" not in render.public_status_line(row) and "10.0.0.5" not in embed_text(build_embed_from(row))
    assert render.FAILED_PUBLIC in render.public_status_line(row)


def build_embed_from(row) -> object:
    """discord.Embed built from a FakeRow (build_embed reads the same render data)."""
    import discord

    data = render.discord_status_embed(row)
    e = discord.Embed(title=data["title"], description=data["description"], colour=data["colour"])
    for name, value, inline in data["fields"]:
        e.add_field(name=name, value=value, inline=inline)
    e.set_footer(text=data["footer"])
    return e


def test_hostile_title_is_escaped_for_discord_and_telegram():
    row = FakeRow(title=HOSTILE, requester_name="<b>mallory</b>", year=2022)
    embed = render.discord_status_embed(row)
    assert "@everyone" not in embed["title"]  # neutralized with a zero-width space
    assert "**" not in embed["title"]
    assert discord_escape("@here") != "@here"

    card = render.tg_card_html(row, ApprovalKind.REQUEST, {
        "title": HOSTILE, "requester": "<b>mallory</b>", "source": "discord", "media_type": "movie", "year": 2022,
    })
    assert "<b>x</b>" not in card
    assert html_escape(HOSTILE) in card
    assert card.count("<b>") == card.count("</b>")
    alert = render.tg_alert_html(HOSTILE)
    assert "<b>x</b>" not in alert and html_escape(HOSTILE) in alert


def test_telegram_clip_never_splits_entities_or_tags():
    long = "&" * 6000
    row = FakeRow(title=long)
    card = render.tg_card_html(row, ApprovalKind.REQUEST, {"title": long, "requester": "a", "source": "discord",
                                                           "media_type": "movie", "year": None})
    assert len(card) <= render.TG_MAX
    assert entities_ok(card)
    assert card.count("<b>") == card.count("</b>")
    outcome = render.tg_card_outcome_html(card, "Approved: request for R1.")
    assert len(outcome) <= render.TG_MAX
    assert entities_ok(outcome)
    assert outcome.endswith("Approved: request for R1.</b>")


# --- Discord: approval card text for consequential actions ----------------------------------

def test_alternative_card_says_what_approval_does():
    row = FakeRow(state="stalled")
    text = render.tg_card_html(row, ApprovalKind.ALTERNATIVE, {})
    assert ("Approving removes the current download from the client (blocklisted so it is not re-grabbed) "
            "and searches again.") in text
    assert "dry run" not in text


def test_cancel_card_says_what_approval_does_and_dry_run_suffix():
    row = FakeRow(state="downloading")
    text = render.tg_card_html(row, ApprovalKind.CANCEL, {})
    assert "Approving cancels the request and removes any active download from the client." in text
    assert "(dry run: nothing will be removed)" not in text
    dry = render.tg_card_html(row, ApprovalKind.CANCEL, {}, dry_run=True)
    assert "Approving cancels the request and removes any active download from the client. " \
           "(dry run: nothing will be removed)" in dry
    alt_dry = render.tg_card_html(FakeRow(state="stalled"), ApprovalKind.ALTERNATIVE, {}, dry_run=True)
    assert alt_dry.count("(dry run: nothing will be removed)") == 1


# --- Discord: edit throttle --------------------------------------------------------------------

def test_edit_throttle_suppresses_fast_progress_but_not_state_change():
    t = EditThrottle(10.0)
    assert t.should_edit(1, "downloading", "p1", None, now=100.0)  # nothing known yet
    t.record(1, "downloading", "p1", now=100.0)
    assert not t.should_edit(1, "downloading", "p2", None, now=103.0)  # progress within interval
    assert not t.should_edit(1, "downloading", "p1", None, now=200.0)  # identical content
    assert not t.should_edit(1, "downloading", "p2", None, now=110.5)  # first 5 min of a download: 30 s cadence
    assert t.should_edit(1, "downloading", "p2", None, now=130.5)      # interval elapsed
    assert t.should_edit(1, "stalled", "p2", None, now=101.0)          # state change is never suppressed
    assert not t.should_edit(1, "downloading", "p3", 104.0, now=105.0)  # persisted edit time also counts


class RecordingDiscordBot(DiscordBot):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.edits: list[str] = []

    async def _edit_message(self, channel_id, message_id, embed):
        self.edits.append(embed_text(embed))


async def test_status_message_edits_are_throttled_per_request(settings, repo):
    s = dsettings(settings, discord_edit_min_interval_s=3600.0)
    core, _owner, _tg = make_core(s, repo)
    bot = RecordingDiscordBot(core, s)
    res = await submit_discord(core, bot)
    rid = res.request.id
    await move(repo, rid, S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED)

    async def send(embed):
        return SimpleNamespace(id=900, channel=SimpleNamespace(id=5))

    assert await bot.publish_status(await repo.get(rid), send)  # posted while QUEUED
    await move(repo, rid, S.DOWNLOADING)
    await repo.update_fields(rid, progress=0.1)
    await bot.update_status(await repo.get(rid))
    assert len(bot.edits) == 1  # state changed: edited even though within the interval
    await repo.update_fields(rid, progress=0.5)
    await bot.update_status(await repo.get(rid))
    assert len(bot.edits) == 1  # second progress update inside the interval: suppressed
    bot.throttle.min_interval_s = 0.0
    bot.throttle.DOWNLOAD_SCHEDULE = ((float("inf"), 0.0),)  # simulate the download cadence having elapsed
    await bot.update_status(await repo.get(rid))
    assert len(bot.edits) == 2  # interval elapsed: progress goes through


async def test_status_message_shows_a_result_that_arrived_before_it_was_posted(settings, repo):
    """'Already in Jellyfin' resolves within a second: the first post must show it, not the submit snapshot."""
    s = dsettings(settings)
    core, _owner, _tg = make_core(s, repo)
    bot = RecordingDiscordBot(core, s)
    res = await submit_discord(core, bot)
    rid = res.request.id
    await repo.transition(rid, S.FAILED, actor="test", error_code="already_available")
    await bot.update_status(await repo.get(rid))  # the pipeline's edit: no message yet, skipped
    posted: list[str] = []

    async def send(embed):
        posted.append(embed_text(embed))
        return SimpleNamespace(id=901, channel=SimpleNamespace(id=5))

    assert await bot.publish_status(res.request, send)  # stale submit-time row, as the slash command passes it
    assert "Already in Jellyfin" in posted[0]


async def test_status_message_catches_up_on_a_change_during_posting(settings, repo):
    s = dsettings(settings)
    core, _owner, _tg = make_core(s, repo)
    bot = RecordingDiscordBot(core, s)
    res = await submit_discord(core, bot)
    rid = res.request.id

    async def send(embed):
        await repo.transition(rid, S.FAILED, actor="test", error_code="already_available")  # races the post
        return SimpleNamespace(id=902, channel=SimpleNamespace(id=5))

    assert await bot.publish_status(res.request, send)
    assert len(bot.edits) == 1 and "Already in Jellyfin" in bot.edits[0]


# --- Telegram: owner gate ---------------------------------------------------------------------

async def test_wrong_user_or_chat_is_ignored_and_changes_nothing(settings, repo):
    core, owner, tg = make_core(settings, repo)
    req = await propose_card(core, repo, await submit_telegram_request(core, repo))
    ok_data, _no, _token = card_buttons(tg)
    sent_before = len(tg.sent)

    assert await owner.handle_callback(ok_data, user_id=222, chat_id=111) == "Not authorized."
    assert await owner.handle_callback(ok_data, user_id=111, chat_id=-100123) == "Not authorized."
    assert await owner.handle_text("/pending", 222, 111) is None
    assert await owner.handle_text("/cancel " + req.public_id, 111, -100123) is None

    q = FakeQuery(ok_data, user_id=222, chat_id=111)
    await owner._on_callback_update(SimpleNamespace(callback_query=q), None)
    assert q.answers == [None]  # spinner stopped, nothing said
    assert tg.edits == [] and tg.markup_edits == []
    assert len(tg.sent) == sent_before
    assert (await repo.get(req.id)).state == S.AWAITING_APPROVAL.value
    cur = await repo.conn.execute("SELECT COUNT(*) FROM audit WHERE action LIKE '%not_owner%' OR action LIKE "
                                  "'telegram.ignored%'")
    assert (await cur.fetchone())[0] >= 2


async def test_callback_end_to_end_approve_then_replay(settings, repo):
    core, owner, tg = make_core(settings, repo)
    req = await propose_card(core, repo, await submit_telegram_request(core, repo, key="discord:10"))
    ok_data, no_data, token = card_buttons(tg)
    assert len(ok_data.encode()) <= 64 and ok_data.startswith("j1:ok:" + token)

    q = FakeQuery(ok_data, user_id=111, chat_id=111)
    await owner._on_callback_update(SimpleNamespace(callback_query=q), None)
    assert (await repo.get(req.id)).state == S.GRABBING.value
    assert q.answers[0].startswith("Approved")
    assert tg.markup_edits == []
    assert tg.edits[-1]["reply_markup"] is None  # keyboard removed from the card
    assert "CARD" in tg.edits[-1]["text"] and "Approved" in tg.edits[-1]["text"]

    replay = FakeQuery(ok_data, user_id=111, chat_id=111)
    await owner._on_callback_update(SimpleNamespace(callback_query=replay), None)
    assert "no longer valid" in replay.answers[0]
    assert (await repo.get(req.id)).state == S.GRABBING.value

    tampered = no_data[:-1] + ("0" if no_data[-1] != "0" else "1")
    assert await owner.handle_callback(tampered, 111, 111) == "Invalid or tampered action."


# --- Telegram: owner commands -------------------------------------------------------------------

async def test_alt_is_offered_for_queued_stalled_failed_and_exception_only(settings, repo):
    core, owner, _tg = make_core(settings, repo)
    queued = await submit_telegram_request(core, repo, key="k-queued", title="Nosferatu")
    await move(repo, queued.id, S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED)
    assert (await owner.handle_text(f"/alt {queued.public_id}", 111, 111)).startswith("Confirm alternative")

    failed = await submit_telegram_request(core, repo, key="k-failed", title="Charade")
    await move(repo, failed.id, S.SEARCHING, S.FAILED)
    assert (await owner.handle_text(f"/alt {failed.public_id}", 111, 111)).startswith("Confirm alternative")

    pending = await submit_telegram_request(core, repo, key="k-pending", title="Detour")
    assert "cannot get an alternative" in await owner.handle_text(f"/alt {pending.public_id}", 111, 111)


async def test_cancel_is_offered_while_awaiting_exception(settings, repo):
    core, owner, _tg = make_core(settings, repo)
    req = await submit_telegram_request(core, repo)
    await move(repo, req.id, S.SEARCHING, S.AWAITING_EXCEPTION)
    reply = await owner.handle_text(f"/cancel {req.public_id}", 111, 111)
    assert reply.startswith("Confirm cancellation of " + req.public_id)


async def test_help_mentions_cancel_rejects_exception_requests(settings, repo):
    _core, owner, _tg = make_core(settings, repo)
    text = await owner.handle_text("/help", 111, 111)
    assert "/cancel" in text and "exception decision" in text


async def test_hermes_reply_is_escaped_and_offline_text_is_fixed(settings, repo):
    async def hermes(text: str) -> str:
        return "<script>&</script>"

    settings.hermes_webhook_url = "http://hermes.test/webhooks/jellybot"
    core, _owner, tg = make_core(settings, repo)
    assert await TelegramBot(core, settings, bot=tg).handle_text("hello there", 111, 111) == (
        "Hermes is offline; deterministic commands still work: /help")
    owner = TelegramBot(core, settings, bot=tg, hermes_chat=hermes)
    out = await owner.handle_text("status?", 111, 111)
    assert "<script>" not in out and "&lt;script&gt;&amp;&lt;/script&gt;" in out


# --- F-18: bounded in-memory tables in the Discord bot -------------------------------------------

async def test_status_lock_entries_are_removed_on_every_exit_path(settings, repo):
    import discord

    s = dsettings(settings, discord_edit_min_interval_s=3600.0)
    core, _owner, _tg = make_core(s, repo)
    bot = RecordingDiscordBot(core, s)
    res = await submit_discord(core, bot)
    rid = res.request.id

    async def send(embed):
        return SimpleNamespace(id=901, channel=SimpleNamespace(id=5))

    await bot.publish_status(await repo.get(rid), send)
    await bot.update_status(await repo.get(rid))  # identical content: early return
    assert bot._locks == {}
    await move(repo, rid, S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED)
    bot.throttle.min_interval_s = 0.0
    await bot.update_status(await repo.get(rid))  # edit path
    assert len(bot.edits) == 1 and bot._locks == {}

    async def not_found(channel_id, message_id, embed):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found", headers={}), "gone")

    bot._edit_message = not_found
    await move(repo, rid, S.DOWNLOADING)
    await bot.update_status(await repo.get(rid))  # NotFound early return
    assert bot._locks == {}

    async def explode(channel_id, message_id, embed):
        raise RuntimeError("boom")

    bot._edit_message = explode
    await repo.update_fields(rid, discord_message_id="901", discord_channel_id="5")
    await move(repo, rid, S.CANCELLED)  # terminal state: the old code only popped the lock here
    with pytest.raises(RuntimeError):
        await bot.update_status(await repo.get(rid))
    assert bot._locks == {}  # released even when the edit raised


async def test_report_cooldown_table_is_bounded_and_drops_expired_entries(settings, repo):
    import time as _time

    core, _owner, _tg = make_core(settings, repo)
    bot = DiscordBot(core, dsettings(settings))
    await submit_discord(core, bot, event_id=777)
    req = await repo.get_by_public_id((await repo.list_active_for(RequestSource.DISCORD, "42"))[0].public_id)

    # 1200 users reported long ago (cooldown expired): all dropped, only the reporter remains.
    stale = _time.monotonic() - 10_000
    bot._last_report = {10_000 + i: stale for i in range(1200)}
    text = await bot.report(caller(user_id=42), req.public_id, "no audio")
    assert text.startswith("Thanks")
    assert len(bot._last_report) == 1 and 42 in bot._last_report

    # 1200 users all inside the cooldown: the table is still capped, oldest entries go first.
    fresh = _time.monotonic()
    bot._last_report = {20_000 + i: fresh for i in range(1200)}
    await bot.report(caller(user_id=42), req.public_id, "still no audio")
    assert len(bot._last_report) <= 1000
    assert 42 in bot._last_report and 20_000 not in bot._last_report


# --- F-09: /pending tells the owner that undeliverable cards were re-sent -------------------------

async def test_pending_reply_mentions_that_undeliverable_cards_were_resent(settings, repo):
    core, owner, tg = make_core(settings, repo)
    await propose_card(core, repo, await submit_telegram_request(core, repo, key="discord:pend"))
    reply = await owner.handle_text("/pending", 111, 111)
    assert "re-sent" in reply and "undeliverable" in reply
    assert len(tg.sent) >= 2  # the original card plus the re-sent one


def test_every_state_has_a_discord_colour_and_label():
    from jellybot.bots.render import STATE_COLOUR
    from jellybot.models import RequestState
    from jellybot.state_machine import PUBLIC_LABEL

    assert set(STATE_COLOUR) == set(RequestState)
    assert set(PUBLIC_LABEL) == set(RequestState)


async def test_available_pings_only_the_requester_in_the_request_channel(settings, repo):
    s = dsettings(settings)
    s.discord_ping_on_available, s.discord_dm_on_available = True, False
    core, _owner, _tg = make_core(s, repo)
    bot = DiscordBot(core, s)
    pings, dms = [], []

    async def fake_ping(channel_id, message_id, user_id, text):
        pings.append((channel_id, message_id, user_id, text))

    async def fake_dm(user_id, text):
        dms.append((user_id, text))

    bot._send_ping, bot._send_dm = fake_ping, fake_dm
    req = await repo.create(source=RequestSource.DISCORD, idempotency_key="d:ping", requester_id="4242",
                            requester_name="alice", media_type=MediaType.MOVIE, title="Nosferatu", year=1922, season=None)
    await repo.update_fields(req.id, discord_channel_id="10", discord_message_id="99")
    req = await repo.get(req.id)
    await bot.notify_requester(req, "Nosferatu (1922) @everyone has been imported")
    assert len(pings) == 1 and not dms
    channel_id, message_id, user_id, text = pings[0]
    assert (channel_id, message_id, user_id) == (10, "99", 4242)
    assert "@everyone" not in text.replace("@\u200beveryone", "")  # neutralised


async def test_send_ping_allows_only_the_requester_mention():
    import discord

    sent = {}

    class _Ch:
        def get_partial_message(self, mid):
            class _M:
                def to_reference(self, fail_if_not_exists=True):
                    return ("ref", mid, fail_if_not_exists)
            return _M()

        async def send(self, **kw):
            sent.update(kw)

    class _Client:
        def get_partial_messageable(self, cid):
            return _Ch()

    bot = DiscordBot.__new__(DiscordBot)
    bot.client = _Client()
    await DiscordBot._send_ping(bot, 10, "99", 4242, "ready")
    am = sent["allowed_mentions"]
    assert sent["content"].startswith("<@4242> ")
    assert am.everyone is False and am.roles is False and am.replied_user is False
    assert [u.id for u in am.users] == [4242]
    assert sent["reference"] == ("ref", 99, False)
    assert isinstance(am, discord.AllowedMentions)


def test_download_progress_edit_schedule():
    from jellybot.bots.discord_bot import EditThrottle

    t = EditThrottle(10.0)
    t0 = 1_000_000.0
    # first sighting while downloading starts the clock
    assert t.should_edit(1, "downloading", "a", None, t0)
    t.record(1, "downloading", "a", t0)

    def due(now, prev, fp):
        return t.should_edit(1, "downloading", fp, prev, now)

    # 0-5 min: every 30 s
    assert not due(t0 + 20, t0, "b") and due(t0 + 30, t0, "b")
    # 5-15 min: every 60 s
    assert not due(t0 + 6 * 60 + 30, t0 + 6 * 60, "c") and due(t0 + 7 * 60, t0 + 6 * 60, "c")
    # after 15 min: every 5 min
    assert not due(t0 + 20 * 60 + 120, t0 + 20 * 60, "d") and due(t0 + 25 * 60, t0 + 20 * 60, "d")
    # a state change is always shown immediately
    assert t.should_edit(1, "importing", "e", t0 + 25 * 60, t0 + 25 * 60 + 1)


# --- owner /say (Telegram -> Discord) ------------------------------------------------------------

class _SayDiscord(DiscordBot):
    def __init__(self, core, s, targets):
        super().__init__(core, s)
        self._targets = targets
        self.sent: list[tuple[int, str, int | None]] = []
        self.client.is_ready = lambda: True

    def say_targets(self):
        return self._targets

    async def _send_text(self, channel_id, text, reply_to=None):
        self.sent.append((channel_id, text, reply_to))


async def test_say_lists_channels_and_posts(settings, repo):
    s = dsettings(settings)
    core, owner, _tg = make_core(s, repo)
    d = _SayDiscord(core, s, [("Server A › #general", 100), ("Server A › #movies", 101), ("Server B › #movies", 200)])
    owner.discord = d
    listing = await owner.handle_text("/say", 111, 111)
    assert "1. Server A › #general" in listing and "3. Server B › #movies" in listing
    assert await owner.handle_text("/say 2 hello\nsecond line", 111, 111) == "Sent to Server A › #movies."
    assert d.sent[-1] == (101, "hello\nsecond line", None)
    assert await owner.handle_text("/say #general hi", 111, 111) == "Sent to Server A › #general."
    assert "several servers" in await owner.handle_text("/say #movies hi", 111, 111)
    assert "Unknown channel" in await owner.handle_text("/say 999 hi", 111, 111)
    assert await owner.handle_text("/say 200 hi", 111, 111) == "Sent to Server B › #movies."
    assert "Usage" in await owner.handle_text("/say 1", 111, 111)
    assert len(d.sent) == 3


async def test_say_replies_under_request_and_ignores_non_owner(settings, repo):
    s = dsettings(settings)
    core, owner, _tg = make_core(s, repo)
    d = _SayDiscord(core, s, [("Server A › #general", 100)])
    owner.discord = d
    res = await d.submit(caller(), title="Nosferatu", year=1922, media_type=MediaType.MOVIE, season=None)
    await repo.update_fields(res.request.id, discord_channel_id="100", discord_message_id="777")
    pid = res.request.public_id
    assert await owner.handle_text(f"/say {pid} almost done", 111, 111) == f"Sent to {pid} (Nosferatu)."
    assert d.sent[-1] == (100, "almost done", 777)
    assert await owner.handle_text("/say 1 hi", 999, 999) is None  # non-owner: no reply, nothing sent
    assert len(d.sent) == 1


def test_already_in_jellyfin_is_a_clear_green_answer_not_a_failure():
    row = FakeRow(state="failed", error_code="already_available", error_message="internal")
    embed = render.discord_status_embed(row)
    assert embed["colour"] == 0x2ECC71 and ("Status", "\u2705 Already in Jellyfin", True) in embed["fields"]
    assert "already in Jellyfin" in embed["description"] and "Failed" not in embed_text(build_embed_from(row))
    assert "Already in Jellyfin" in render.public_status_line(row)
    tv = FakeRow(state="failed", error_code="already_available", media_type="tv", season=2, episode=None)
    assert "Season 2 is already in Jellyfin" in render.discord_status_embed(tv)["description"]
