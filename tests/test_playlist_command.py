"""Test playlist permissions, confirmation and job scope."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_helpers import MusicEdge, music_job
from redbot.core import Config
from test_background_jobs import Notifications
from watch_helpers import FakeContext

from watch.watch import Watch


@dataclass
class PlaylistBot:
        """Discord/service boundaries for command tests."""

        url: str
        channel: Notifications
        owner: bool = True

        async def is_owner(self, _user: object) -> bool:
                """Return the configured owner permission."""
                return self.owner

        async def get_shared_api_tokens(self, _service: str) -> dict[str, str]:
                """Route service calls to the HTTP edge."""
                return {"url": self.url, "api_key": "test-key"}

        def get_channel(self, _channel_id: int) -> Notifications:
                """Return the notification channel."""
                return self.channel


CommandCase = tuple[Watch, FakeContext, MusicEdge, Notifications, PlaylistBot]


@pytest.fixture
async def playlist_command(
        config: Config, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[CommandCase]:
        """Keep configuration and all service traffic real up to HTTP."""

        class Edge(MusicEdge):
                async def http(self, request: web.Request) -> web.Response:
                        if request.path == "/Users":
                                user = {
                                        "Id": "user-1",
                                        "Name": "doge",
                                        "Policy": {"IsDisabled": False},
                                }
                                return web.json_response([user])
                        return await super().http(request)

        edge = Edge(ready={"Halo", "Enjoy the Silence"})
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", edge.http)
        async with TestServer(app) as server:
                channel = Notifications()
                bot = PlaylistBot(str(server.make_url("/")), channel)
                monkeypatch.setattr(
                        Config, "get_conf", lambda *_a, **_k: config
                )
                cog = Watch(cast("Any", bot))
                ctx = FakeContext()
                ctx.channel = SimpleNamespace(id=10)
                await config.user_from_id(1).jellyfin_user.set("doge")
                yield cog, ctx, edge, channel, bot
                await cog.cog_unload()


async def test_playlist_permission_precedes_service_calls(
        playlist_command: CommandCase,
) -> None:
        """Catch music download permission bypasses."""
        cog, ctx, edge, _channel, bot = playlist_command
        bot.owner = False
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
        )
        assert "permission" in ctx.texts[0].lower()
        assert edge.playlist == {}


async def test_playlist_requires_a_linked_jellyfin_account(
        playlist_command: CommandCase,
) -> None:
        """Catch silently choosing an admin playlist owner."""
        cog, ctx, edge, _channel, _bot = playlist_command
        await cog.config.user_from_id(1).jellyfin_user.clear()
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
        )
        assert "watch link" in ctx.texts[0]
        assert edge.playlist == {}


async def test_playlist_has_username_prefix_and_pings_when_ready(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch acknowledging without importing."""
        from watch.spotify import SpotifyPublic

        cog, ctx, edge, channel, _bot = playlist_command

        async def snapshot(_self: object, _url: str) -> dict[str, Any]:
                return {
                        "id": "7kRUsOsraSiY4fyDcu7Bnb",
                        "name": "My mix",
                        "tracks": music_job()["tracks"],
                        "partial": False,
                }

        async def confirm(*_args: object) -> str:
                return "import"

        monkeypatch.setattr(SpotifyPublic, "snapshot", snapshot)
        monkeypatch.setattr(cog, "_download_choice", confirm)
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb?si=share",
        )
        await asyncio.gather(*cog._pollers)
        assert edge.playlist["Name"] == "doge - My mix"
        assert edge.playlist["IsPublic"] is True
        assert edge.playlist["Ids"] == ["Halo", "Enjoy the Silence", "Halo"]
        assert len(channel.sent) == 1
        assert channel.sent[0][0].startswith("<@1>")
        assert "3/3" in channel.sent[0][0]
        jobs = await cog.config.pending_jobs()
        assert len(jobs) == 1
        assert (
                next(iter(jobs.values()))["source_id"]
                == "7kRUsOsraSiY4fyDcu7Bnb"
        )


async def test_public_limit_requires_an_explicit_visible_subset_confirmation(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch silently treating a capped public playlist as complete."""
        from watch.spotify import SpotifyPublic

        cog, ctx, edge, _channel, _bot = playlist_command
        prompts = []

        async def snapshot(_self: object, _url: str) -> dict[str, Any]:
                return {
                        "id": "7kRUsOsraSiY4fyDcu7Bnb",
                        "name": "Long mix",
                        "tracks": [music_job()["tracks"][0]] * 100,
                        "partial": True,
                }

        async def cancel(
                _ctx: object, text: str, choices: list[tuple[str, str]]
        ) -> None:
                prompts.append((text, choices))
                return

        monkeypatch.setattr(SpotifyPublic, "snapshot", snapshot)
        monkeypatch.setattr(cog, "_download_choice", cancel)
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
        )
        assert "100" in prompts[0][0]
        assert "incomplete" in prompts[0][0].lower()
        assert ("visible", "Import visible 100 only") in prompts[0][1]
        assert edge.playlist == {}
        assert await cog.config.pending_jobs() == {}


async def test_revocation_during_confirmation_does_not_queue_an_import(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch revoked permission after confirmation."""
        from watch.spotify import SpotifyPublic

        cog, ctx, edge, _channel, bot = playlist_command
        bot.owner = False
        await cog.config.user_from_id(1).download_allowed.set(True)

        async def snapshot(_self: object, _url: str) -> dict[str, Any]:
                return {
                        "id": "7kRUsOsraSiY4fyDcu7Bnb",
                        "name": "My mix",
                        "tracks": music_job()["tracks"],
                        "partial": False,
                }

        async def revoke(*_args: object) -> str:
                await cog.config.user_from_id(1).download_allowed.clear()
                return "import"

        monkeypatch.setattr(SpotifyPublic, "snapshot", snapshot)
        monkeypatch.setattr(cog, "_download_choice", revoke)
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
        )
        assert edge.playlist == {}
        assert await cog.config.pending_jobs() == {}
        assert any("permission" in text.lower() for text in ctx.texts)


async def test_reimport_updates_the_existing_playlist(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch creating another public playlist for the same owner/source."""
        from watch.spotify import SpotifyPublic

        cog, ctx, edge, _channel, _bot = playlist_command

        async def snapshot(_self: object, _url: str) -> dict[str, Any]:
                return {
                        "id": "7kRUsOsraSiY4fyDcu7Bnb",
                        "name": "My mix",
                        "tracks": music_job()["tracks"],
                        "partial": False,
                }

        async def confirm(*_args: object) -> str:
                return "import"

        monkeypatch.setattr(SpotifyPublic, "snapshot", snapshot)
        monkeypatch.setattr(cog, "_download_choice", confirm)
        for _ in range(2):
                await Watch.playlist.callback(
                        cog,
                        ctx,
                        url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
                )
                await asyncio.gather(*cog._pollers)
        assert edge.creations == 1


async def test_playlist_status_scopes_jobs_and_lists_review_tracks(
        playlist_command: CommandCase,
) -> None:
        """Catch leaking other users' jobs or hiding unresolved song names."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        cog.background()
        await cog.config.pending_jobs.set(
                {
                        "one": {
                                "owner": 1,
                                "kind": "playlist",
                                "name": "Own mix",
                                "stage": "attention",
                                "ready": 1,
                                "tracks": [
                                        {
                                                "title": "Missing song",
                                                "review": "No match",
                                        },
                                        {},
                                ],
                        },
                        "two": {
                                "owner": 2,
                                "kind": "playlist",
                                "name": "Other user job",
                                "stage": "waiting",
                                "ready": 0,
                                "tracks": [],
                        },
                }
        )
        await Watch.playlist_status.callback(cog, ctx)
        assert "Own mix" in ctx.texts[0]
        assert "1/2" in ctx.texts[0]
        assert "Missing song" in ctx.texts[0]
        assert "Other user" not in ctx.texts[0]


async def test_playlist_identity_survives_completed_job_cleanup(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch duplicates after completion records expire."""
        from watch.spotify import SpotifyPublic

        cog, ctx, edge, _channel, _bot = playlist_command

        async def snapshot(_self: object, _url: str) -> dict[str, Any]:
                return {
                        "id": "7kRUsOsraSiY4fyDcu7Bnb",
                        "name": "My mix",
                        "tracks": music_job()["tracks"],
                        "partial": False,
                }

        async def confirm(*_args: object) -> str:
                return "import"

        monkeypatch.setattr(SpotifyPublic, "snapshot", snapshot)
        monkeypatch.setattr(cog, "_download_choice", confirm)
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
        )
        await asyncio.gather(*cog._pollers)
        await cog.config.pending_jobs.set({})
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
        )
        await asyncio.gather(*cog._pollers)
        assert edge.creations == 1


async def test_uncertain_prior_create_requires_verification_before_reimport(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch silently duplicating a prior unacknowledged playlist create."""
        from watch.spotify import SpotifyPublic

        cog, ctx, edge, _channel, _bot = playlist_command
        cog.background()
        await cog.config.pending_jobs.set(
                {
                        "1:playlist:7kRUsOsraSiY4fyDcu7Bnb": {
                                "owner": 1,
                                "notified": True,
                                "stage": "attention",
                                "kind": "playlist",
                                "mutation": "Jellyfin playlist create",
                        }
                }
        )

        async def snapshot(_self: object, _url: str) -> dict[str, Any]:
                return {
                        "id": "7kRUsOsraSiY4fyDcu7Bnb",
                        "name": "Mix",
                        "tracks": music_job()["tracks"],
                        "partial": False,
                }

        async def confirm(*_args: object) -> str:
                return "import"

        monkeypatch.setattr(SpotifyPublic, "snapshot", snapshot)
        monkeypatch.setattr(cog, "_download_choice", confirm)
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
        )
        await asyncio.gather(*cog._pollers)
        assert edge.creations == 0
        assert any("verification" in text for text in ctx.texts)


async def test_playlist_verify_clears_mutation_and_allows_reimport(
        playlist_command: CommandCase,
) -> None:
        """Catch a dead end after an uncertain playlist write."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "notified": True,
                                "stage": "attention",
                                "kind": "playlist",
                                "mutation": "Jellyfin playlist create",
                        }
                }
        )
        await Watch.playlist_verify.callback(cog, ctx)
        job = (await cog.config.pending_jobs())[key]
        assert "mutation" not in job
        assert any("Verified" in text for text in ctx.texts)


async def test_playlist_status_names_review_reasons_and_retry(
        playlist_command: CommandCase,
) -> None:
        """Catch review output that neither explains nor resolves gaps."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        cog.background()
        await cog.config.pending_jobs.set(
                {
                        "1:playlist:mine": {
                                "owner": 1,
                                "kind": "playlist",
                                "name": "Own mix",
                                "stage": "attention",
                                "ready": 1,
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "resolved": True,
                                                "review": (
                                                        "No unique "
                                                        "artist/album match"
                                                ),
                                        },
                                        {
                                                "title": "Enjoy the Silence",
                                                "resolved": True,
                                                "review": (
                                                        "No unique "
                                                        "artist/album match"
                                                ),
                                        },
                                        {
                                                "title": "Policy of Truth",
                                                "resolved": True,
                                                "review": "Public album "
                                                "metadata unavailable",
                                        },
                                        {
                                                "title": "Ready one",
                                                "resolved": True,
                                        },
                                ],
                        }
                }
        )
        await Watch.playlist_status.callback(cog, ctx)
        text = ctx.texts[0]
        assert "No unique artist/album match (2)" in text
        assert "Public album metadata unavailable (1)" in text
        assert "Halo" in text and "Policy of Truth" in text
        assert "Ready one" not in text
        assert "importplaylist retry" in text


async def test_playlist_status_keeps_the_retry_hint_on_long_lists(
        playlist_command: CommandCase,
) -> None:
        """Catch truncation cutting off the only instruction that helps."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        cog.background()
        reasons = [
                "No unique artist/album match",
                "Public album metadata unavailable",
                "Catalogue lookup failed",
        ]
        await cog.config.pending_jobs.set(
                {
                        f"1:playlist:{i}": {
                                "owner": 1,
                                "kind": "playlist",
                                "name": f"Long mix {i}",
                                "stage": "attention",
                                "ready": 0,
                                "tracks": [
                                        {
                                                "title": "Reviewed song "
                                                f"{reason[:8]} {n}",
                                                "resolved": True,
                                                "review": reason,
                                        }
                                        for reason in reasons
                                        for n in range(10)
                                ],
                        }
                        for i in range(5)
                }
        )
        await Watch.playlist_status.callback(cog, ctx)
        text = ctx.texts[0]
        assert len(text) <= 1900
        assert text.endswith("to try reviewed songs again.")
        assert "importplaylist retry" in text


async def test_retry_recovers_review_tracks_end_to_end(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch a review list with no way to turn it into a finished import."""
        import watch.jobs as job_module
        from watch.spotify import SpotifyPublic

        cog, ctx, edge, channel, _bot = playlist_command
        tracks = music_job()["tracks"][:2]

        async def snapshot(_self: object, _url: str) -> dict[str, Any]:
                return {
                        "id": "7kRUsOsraSiY4fyDcu7Bnb",
                        "name": "My mix",
                        "tracks": tracks,
                        "partial": False,
                }

        async def confirm(*_args: object) -> str:
                return "import"

        class Catalogue:
                def __init__(self, *_args: object, **_kwargs: object) -> None:
                        pass

                async def album_for_track(self, _track: str) -> dict[str, str]:
                        return {
                                "id": "spotify-album",
                                "title": "Violator",
                                "artist": "Depeche Mode",
                        }

        monkeypatch.setattr(SpotifyPublic, "snapshot", snapshot)
        monkeypatch.setattr(job_module, "SpotifyPublic", Catalogue)
        monkeypatch.setattr(cog, "_download_choice", confirm)
        edge.ready = set()
        edge.lookup_available = False
        await Watch.playlist.callback(
                cog,
                ctx,
                url="https://open.spotify.com/playlist/7kRUsOsraSiY4fyDcu7Bnb",
        )
        await asyncio.gather(*cog._pollers)
        jobs = cog.background()
        for _ in range(2):
                await jobs.tick()
        state = next(iter((await cog.config.pending_jobs()).values()))
        assert state["stage"] == "attention"
        assert {track["review"] for track in state["tracks"]} == {
                "Catalogue lookup failed"
        }
        assert len(channel.sent) == 1
        await Watch.playlist_status.callback(cog, ctx)
        assert "Catalogue lookup failed (2)" in ctx.texts[-1]

        edge.lookup_available = True
        await Watch.playlist_retry.callback(cog, ctx)
        await asyncio.gather(*cog._pollers)
        assert edge.searches == [[7]]
        assert edge.creations == 1
        edge.ready = {"Halo", "Enjoy the Silence"}
        await jobs.tick()
        state = next(iter((await cog.config.pending_jobs()).values()))
        assert state["stage"] == "complete"
        assert state["ready"] == 2
        assert all("review" not in track for track in state["tracks"])
        assert edge.playlist["Ids"] == ["Halo", "Enjoy the Silence"]
        assert edge.creations == 1
        assert len(channel.sent) == 2
        assert "2/2" in channel.sent[-1][0]


@pytest.mark.parametrize(
        ("request_text", "lookup_term"),
        [
                ("Halo", "Halo Depeche Mode"),
                ("Halo | Violator Depeche Mode", "Violator Depeche Mode"),
        ],
)
async def test_match_assigns_the_chosen_album_end_to_end(
        playlist_command: CommandCase,
        monkeypatch: pytest.MonkeyPatch,
        request_text: str,
        lookup_term: str,
) -> None:
        """Catch an album choice that never reaches the import."""
        from datetime import UTC, datetime

        cog, ctx, edge, channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "username": "doge",
                                "channel": 10,
                                "user_id": "user-1",
                                "kind": "playlist",
                                "name": "My mix",
                                "stage": "attention",
                                "ready": 0,
                                "notified": True,
                                "partial": False,
                                "created": datetime.now(UTC).timestamp(),
                                "tracks": [
                                        {
                                                "id": "6kwEU2hLQpMToj1PHsBrOE",
                                                "title": "Halo",
                                                "artist": "Depeche Mode",
                                                "duration": 270186,
                                                "resolved": True,
                                                "review": "No unique "
                                                "artist/album match",
                                        }
                                ],
                        }
                }
        )

        async def choose(
                _ctx: object, _text: str, options: list[tuple[str, str]]
        ) -> str:
                assert ("mb-album", "Violator (?) · Depeche Mode") in options
                return "mb-album"

        monkeypatch.setattr(cog, "_download_choice", choose)
        original_call = cog._arr_call

        async def check_lookup(
                kind: str,
                path: str,
                *,
                body: dict[str, Any] | None = None,
                params: dict[str, str] | None = None,
                method: str | None = None,
        ) -> object:
                if (kind, path) == ("music", "album/lookup"):
                        assert params == {"term": lookup_term}
                return await original_call(
                        kind, path, body=body, params=params, method=method
                )

        monkeypatch.setattr(cog, "_arr_call", check_lookup)
        edge.ready = set()
        await Watch.playlist_match.callback(cog, ctx, song=request_text)
        await asyncio.gather(*cog._pollers)
        job = (await cog.config.pending_jobs())[key]
        assert job["tracks"][0]["album_id"] == 7
        assert "review" not in job["tracks"][0]
        assert job["notified"] is False
        assert edge.albums[0]["monitored"] is True
        assert edge.searches == [[7]]
        edge.ready = {"Halo"}
        await cog.background().tick()
        job = (await cog.config.pending_jobs())[key]
        assert job["stage"] == "complete"
        assert len(channel.sent) == 1
        assert "1/1" in channel.sent[0][0]


async def test_match_ignores_another_users_reviewed_song(
        playlist_command: CommandCase,
) -> None:
        """Catch choosing an album for someone else's import."""
        cog, ctx, edge, _channel, _bot = playlist_command
        key = "2:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 2,
                                "kind": "playlist",
                                "name": "Their mix",
                                "stage": "attention",
                                "notified": True,
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "resolved": True,
                                                "review": "No unique "
                                                "artist/album match",
                                        }
                                ],
                        }
                }
        )
        await Watch.playlist_match.callback(cog, ctx, song="Halo")
        job = (await cog.config.pending_jobs())[key]
        assert "album_id" not in job["tracks"][0]
        assert job["tracks"][0]["review"] == "No unique artist/album match"
        assert edge.albums == []
        assert any("no reviewed song" in text.lower() for text in ctx.texts)


async def test_match_cancelled_album_choice_changes_nothing(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch acting after the requester cancels the album menu."""
        cog, ctx, edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "kind": "playlist",
                                "name": "My mix",
                                "stage": "attention",
                                "notified": True,
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "resolved": True,
                                                "review": "No unique "
                                                "artist/album match",
                                        }
                                ],
                        }
                }
        )

        async def cancel(*_args: object) -> None:
                return None

        monkeypatch.setattr(cog, "_download_choice", cancel)
        await Watch.playlist_match.callback(cog, ctx, song="Halo")
        job = (await cog.config.pending_jobs())[key]
        assert "album_id" not in job["tracks"][0]
        assert job["tracks"][0]["review"] == "No unique artist/album match"
        assert job["notified"] is True
        assert edge.albums == []
        assert edge.searches == []


async def test_status_offers_youtube_or_ignoring_a_missing_artist(
        playlist_command: CommandCase,
) -> None:
        """Catch naming a dead end without the two ways out of it."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        cog.background()
        await cog.config.pending_jobs.set(
                {
                        "1:playlist:mine": {
                                "owner": 1,
                                "kind": "playlist",
                                "name": "Own mix",
                                "stage": "attention",
                                "ready": 0,
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "artist": "Depeche Mode",
                                                "resolved": True,
                                                "review": (
                                                        "Artist not in "
                                                        "MusicBrainz"
                                                ),
                                        }
                                ],
                        }
                }
        )
        await Watch.playlist_status.callback(cog, ctx)
        text = ctx.texts[0]
        assert "Artist not in MusicBrainz (1)" in text
        assert "importplaylist youtube" in text
        assert "importplaylist ignore" in text
        assert text.endswith("to try reviewed songs again.")


async def test_ignore_skips_the_song_and_retry_leaves_it_alone(
        playlist_command: CommandCase,
) -> None:
        """Catch a skipped song coming back on every retry."""
        cog, ctx, edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "kind": "playlist",
                                "name": "My mix",
                                "username": "doge",
                                "user_id": "user-1",
                                "stage": "attention",
                                "ready": 0,
                                "notified": True,
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "artist": "Depeche Mode",
                                                "resolved": True,
                                                "review": (
                                                        "Artist not in "
                                                        "MusicBrainz"
                                                ),
                                        }
                                ],
                        }
                }
        )
        await Watch.playlist_ignore.callback(cog, ctx, song="Halo")
        await asyncio.gather(*cog._pollers)
        job = (await cog.config.pending_jobs())[key]
        assert job["tracks"][0]["skipped"] is True
        assert "review" not in job["tracks"][0]
        assert any("skip" in text.lower() for text in ctx.texts)
        edge.lookup_available = True
        await Watch.playlist_retry.callback(cog, ctx, target="My mix")
        await asyncio.gather(*cog._pollers)
        job = (await cog.config.pending_jobs())[key]
        assert job["tracks"][0]["skipped"] is True
        assert edge.albums == []
        assert any("no songs" in text.lower() for text in ctx.texts)


async def test_youtube_download_joins_the_playlist(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch a fetched song that never reaches the playlist."""
        import watch.jobs as job_module

        cog, ctx, edge, channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        jellyfin_path = (
                "/mnt/MediaDisk/Music/YouTube Imports/Depeche Mode/Halo.opus"
        )
        edge.path_items = {jellyfin_path: "yt-1"}
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "username": "doge",
                                "channel": 10,
                                "user_id": "user-1",
                                "kind": "playlist",
                                "name": "My mix",
                                "stage": "attention",
                                "ready": 0,
                                "notified": True,
                                "partial": False,
                                "tracks": [
                                        {
                                                "id": "6kwEU2hLQpMToj1PHsBrOE",
                                                "title": "Halo",
                                                "artist": "Depeche Mode",
                                                "duration": 270186,
                                                "resolved": True,
                                                "review": (
                                                        "Artist not in "
                                                        "MusicBrainz"
                                                ),
                                        }
                                ],
                        }
                }
        )
        monkeypatch.setenv("PLAYLIST_YOUTUBE_DIR", "/yt")
        monkeypatch.setenv(
                "PLAYLIST_YOUTUBE_JELLYFIN_DIR",
                "/mnt/MediaDisk/Music/YouTube Imports",
        )

        class FakeYoutube:
                def __init__(self, *_args: object, **_kwargs: object) -> None:
                        pass

                async def ready(self) -> str | None:
                        return None

                async def download(
                        self, _url: str, _artist: str, _title: str
                ) -> object:
                        from pathlib import Path

                        return Path("/yt/Depeche Mode/Halo.opus")

        monkeypatch.setattr(job_module, "Youtube", FakeYoutube)
        await Watch.playlist_youtube.callback(
                cog,
                ctx,
                song="Halo https://youtu.be/dQw4w9WgXcQ",
        )
        results = await asyncio.gather(*cog._pollers, return_exceptions=True)
        assert all(result is None for result in results)
        job = (await cog.config.pending_jobs())[key]
        assert job["tracks"][0]["item_id"] == "yt-1"
        assert "review" not in job["tracks"][0]
        assert job["stage"] == "complete"
        assert edge.scans == [jellyfin_path]
        assert edge.playlist["Ids"] == ["yt-1"]
        assert any("Halo" in text for text, _ in channel.sent)


async def test_youtube_leaves_review_alone_when_not_deployed(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch skipping a song forever because yt-dlp is missing."""
        import watch.jobs as job_module

        cog, ctx, _edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "username": "doge",
                                "user_id": "user-1",
                                "kind": "playlist",
                                "name": "My mix",
                                "stage": "attention",
                                "ready": 0,
                                "notified": True,
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "artist": "Depeche Mode",
                                                "resolved": True,
                                                "review": (
                                                        "Artist not in "
                                                        "MusicBrainz"
                                                ),
                                        }
                                ],
                        }
                }
        )

        class MissingYoutube:
                def __init__(self, *_args: object, **_kwargs: object) -> None:
                        pass

                async def ready(self) -> str | None:
                        return "yt-dlp is not installed"

        monkeypatch.setattr(job_module, "Youtube", MissingYoutube)
        await Watch.playlist_youtube.callback(
                cog,
                ctx,
                song="Halo https://youtu.be/dQw4w9WgXcQ",
        )
        job = (await cog.config.pending_jobs())[key]
        row = job["tracks"][0]
        assert row["review"] == "Artist not in MusicBrainz"
        assert "skipped" not in row
        assert cog._pollers == set()
        assert any("not available" in text for text in ctx.texts)


async def test_a_failed_youtube_download_is_skipped_for_good(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch retrying a video the downloader cannot fetch."""
        import watch.jobs as job_module
        from watch.youtube import YoutubeError

        cog, ctx, edge, channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "username": "doge",
                                "channel": 10,
                                "user_id": "user-1",
                                "kind": "playlist",
                                "name": "My mix",
                                "stage": "attention",
                                "ready": 0,
                                "notified": True,
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "artist": "Depeche Mode",
                                                "resolved": True,
                                                "review": (
                                                        "Artist not in "
                                                        "MusicBrainz"
                                                ),
                                        }
                                ],
                        }
                }
        )

        class BrokenYoutube:
                def __init__(self, *_args: object, **_kwargs: object) -> None:
                        pass

                async def ready(self) -> str | None:
                        return None

                async def download(
                        self, _url: str, _artist: str, _title: str
                ) -> object:
                        message = "ERROR: Video unavailable"
                        raise YoutubeError(message)

        monkeypatch.setattr(job_module, "Youtube", BrokenYoutube)
        await Watch.playlist_youtube.callback(
                cog,
                ctx,
                song="Halo https://youtu.be/dQw4w9WgXcQ",
        )
        await asyncio.gather(*cog._pollers)
        job = (await cog.config.pending_jobs())[key]
        assert job["tracks"][0]["skipped"] is True
        assert job["tracks"][0]["review"] == "YouTube download failed"
        assert edge.playlist == {}
        assert len(channel.sent) == 1
        await Watch.playlist_retry.callback(cog, ctx, target="My mix")
        await asyncio.gather(*cog._pollers)
        job = (await cog.config.pending_jobs())[key]
        assert job["tracks"][0]["skipped"] is True


async def test_retry_only_touches_the_callers_imports(
        playlist_command: CommandCase,
) -> None:
        """Catch one person retrying another person's review tracks."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        key = "2:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 2,
                                "kind": "playlist",
                                "name": "Their mix",
                                "stage": "attention",
                                "ready": 0,
                                "notified": True,
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "resolved": True,
                                                "review": "No unique "
                                                "artist/album match",
                                        }
                                ],
                        }
                }
        )
        await Watch.playlist_retry.callback(cog, ctx)
        job = (await cog.config.pending_jobs())[key]
        assert job["stage"] == "attention"
        assert job["tracks"][0]["review"] == "No unique artist/album match"
        assert any("no " in text.lower() for text in ctx.texts)


async def test_retry_refuses_an_uncertain_write(
        playlist_command: CommandCase,
) -> None:
        """Catch retrying around a create whose acknowledgement was lost."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "kind": "playlist",
                                "name": "My mix",
                                "stage": "attention",
                                "ready": 0,
                                "notified": True,
                                "mutation": "Jellyfin playlist create",
                                "tracks": [
                                        {
                                                "title": "Halo",
                                                "resolved": True,
                                                "review": "No unique "
                                                "artist/album match",
                                        }
                                ],
                        }
                }
        )
        await Watch.playlist_retry.callback(cog, ctx)
        job = (await cog.config.pending_jobs())[key]
        assert job["mutation"] == "Jellyfin playlist create"
        assert job["tracks"][0]["review"] == "No unique artist/album match"
        assert any("verify" in text.lower() for text in ctx.texts)


async def test_playlist_verify_is_owner_only(
        playlist_command: CommandCase,
) -> None:
        """Catch a non-owner clearing an uncertain write."""
        cog, ctx, _edge, _channel, bot = playlist_command
        bot.owner = False
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {
                        key: {
                                "owner": 1,
                                "notified": True,
                                "stage": "attention",
                                "kind": "playlist",
                                "mutation": "Jellyfin playlist create",
                        }
                }
        )
        await Watch.playlist_verify.callback(cog, ctx)
        job = (await cog.config.pending_jobs())[key]
        assert job["mutation"] == "Jellyfin playlist create"
        assert any("Only the bot owner" in text for text in ctx.texts)


def _reviewed_job(
        *titles: str, name: str = "My mix", owner: int = 1
) -> dict[str, Any]:
        """Build a persisted import whose songs still need a decision."""
        return {
                "owner": owner,
                "username": "doge",
                "channel": 10,
                "user_id": "user-1",
                "kind": "playlist",
                "name": name,
                "stage": "attention",
                "ready": 0,
                "notified": True,
                "partial": False,
                "tracks": [
                        {
                                "id": f"id-{title}",
                                "title": title,
                                "artist": "Depeche Mode",
                                "duration": 270186,
                                "resolved": True,
                                "review": "No unique artist/album match",
                        }
                        for title in titles
                ],
        }


class FakeInteraction:
        """Just enough of a component interaction to click a button."""

        def __init__(self, user_id: int) -> None:
                """Stand in for the clicking user."""
                self.user = SimpleNamespace(id=user_id)
                self.deferred = False
                self.response = SimpleNamespace(
                        defer=self._defer, send_message=self._send
                )

        async def _defer(self) -> None:
                self.deferred = True

        async def _send(self, *_args: object, **_kwargs: object) -> None:
                return None


def _button(view: Any, label: str) -> Any:  # noqa: ANN401
        return next(
                item
                for item in view.children
                if getattr(item, "label", None) == label
        )


async def test_track_card_view_reports_the_clicked_action() -> None:
        """Catch a card button that never tells the review loop its choice."""
        from watch.watch import TrackCardView

        view = TrackCardView(cast("Any", SimpleNamespace(id=1)))
        interaction = FakeInteraction(1)
        await _button(view, "Skip song").callback(interaction)
        assert view.action == "skip"
        assert interaction.deferred is True
        assert view.is_finished() is True


async def test_track_card_view_refuses_another_user() -> None:
        """Catch one member deciding another member's songs."""
        from watch.watch import TrackCardView

        view = TrackCardView(cast("Any", SimpleNamespace(id=1)))
        interaction = FakeInteraction(2)
        await _button(view, "Skip song").callback(interaction)
        assert view.action is None
        assert view.is_finished() is False


async def test_resolve_walks_tracks_one_at_a_time(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch a review that skips songs or stops after the first."""
        from datetime import UTC, datetime

        cog, ctx, _edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        job = _reviewed_job("Halo", "Enjoy the Silence")
        job["created"] = datetime.now(UTC).timestamp()
        await cog.config.pending_jobs.set({key: job})

        asked: list[str] = []

        async def ask(
                _ctx: object,
                _message: object,
                _job: dict[str, Any],
                track: dict[str, Any],
                _position: int,
                _total: int,
        ) -> str:
                asked.append(str(track["title"]))
                return "skip"

        monkeypatch.setattr(cog, "_ask_track_action", ask)
        await Watch.playlist_resolve.callback(cog, ctx)
        await asyncio.gather(*cog._pollers)
        saved = (await cog.config.pending_jobs())[key]
        assert asked == ["Halo", "Enjoy the Silence"]
        assert all(track["skipped"] for track in saved["tracks"])
        assert ctx.sent[0].edits, "the review card should be updated"
        assert "decided" in str(ctx.sent[0].edits[-1]["content"])


async def test_track_card_shows_song_and_reason(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch a card that hides which song or why it needs review."""
        from watch.watch import TrackCardView

        cog, ctx, _edge, _channel, _bot = playlist_command
        job = _reviewed_job("Halo")
        edits: list[dict[str, Any]] = []

        class Card:
                async def edit(self, **changes: Any) -> None:  # noqa: ANN401
                        edits.append(changes)

        async def timed_out(_self: object) -> bool:
                return True

        monkeypatch.setattr(TrackCardView, "wait", timed_out)
        result = await cog._ask_track_action(
                cast("Any", ctx),
                Card(),
                job,
                job["tracks"][0],
                1,
                1,
        )
        assert result is None
        content = str(edits[0]["content"])
        assert "Halo" in content
        assert "Depeche Mode" in content
        assert "No unique artist/album match" in content
        assert edits[0]["view"] is not None


async def test_resolve_matches_an_album_from_the_card(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch a Match choice that never reaches Lidarr."""
        cog, ctx, edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set({key: _reviewed_job("Halo")})

        async def ask(*_args: object) -> str:
                return "match"

        async def choose(
                _ctx: object, _text: str, options: list[tuple[str, str]]
        ) -> str:
                assert ("mb-album", "Violator (?) · Depeche Mode") in options
                return "mb-album"

        monkeypatch.setattr(cog, "_ask_track_action", ask)
        monkeypatch.setattr(cog, "_download_choice", choose)
        await Watch.playlist_resolve.callback(cog, ctx)
        await asyncio.gather(*cog._pollers)
        saved = (await cog.config.pending_jobs())[key]
        assert saved["tracks"][0]["album_id"] == 7
        assert "review" not in saved["tracks"][0]
        assert edge.albums[0]["monitored"] is True
        assert edge.searches == [[7]]


async def test_resolve_fetches_from_youtube_from_the_card(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch a YouTube choice that leaves the song unresolved."""
        import watch.jobs as job_module

        cog, ctx, edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        jellyfin_path = (
                "/mnt/MediaDisk/Music/YouTube Imports/Depeche Mode/Halo.opus"
        )
        edge.path_items = {jellyfin_path: "yt-1"}
        await cog.config.pending_jobs.set({key: _reviewed_job("Halo")})
        monkeypatch.setenv("PLAYLIST_YOUTUBE_DIR", "/yt")
        monkeypatch.setenv(
                "PLAYLIST_YOUTUBE_JELLYFIN_DIR",
                "/mnt/MediaDisk/Music/YouTube Imports",
        )

        class FakeYoutube:
                def __init__(self, *_args: object, **_kwargs: object) -> None:
                        pass

                async def ready(self) -> str | None:
                        return None

                async def download(
                        self, _url: str, _artist: str, _title: str
                ) -> object:
                        from pathlib import Path

                        return Path("/yt/Depeche Mode/Halo.opus")

        async def ask(*_args: object) -> str:
                return "youtube"

        async def pick(*_args: object) -> str:
                return "https://youtu.be/dQw4w9WgXcQ"

        monkeypatch.setattr(job_module, "Youtube", FakeYoutube)
        monkeypatch.setattr(cog, "_ask_track_action", ask)
        monkeypatch.setattr(cog, "_youtube_choice", pick)
        await Watch.playlist_resolve.callback(cog, ctx)
        await asyncio.gather(*cog._pollers, return_exceptions=True)
        saved = (await cog.config.pending_jobs())[key]
        assert saved["tracks"][0]["item_id"] == "yt-1"
        assert "review" not in saved["tracks"][0]
        assert edge.scans == [jellyfin_path]


async def test_resolve_pauses_and_resumes_where_it_left_off(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch a pause that loses progress or a resume that restarts."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {key: _reviewed_job("Halo", "Enjoy the Silence", "Policy")}
        )
        actions = iter(["skip", "pause"])

        async def first(*_args: object) -> str:
                return next(actions)

        monkeypatch.setattr(cog, "_ask_track_action", first)
        await Watch.playlist_resolve.callback(cog, ctx)
        saved = (await cog.config.pending_jobs())[key]
        assert saved["tracks"][0]["skipped"] is True
        assert "review" in saved["tracks"][1]
        assert "review" in saved["tracks"][2]
        assert "resolve" in str(ctx.sent[0].edits[-1]["content"])

        resumed: list[str] = []

        async def again(
                _ctx: object,
                _message: object,
                _job: dict[str, Any],
                track: dict[str, Any],
                _position: int,
                _total: int,
        ) -> str:
                resumed.append(str(track["title"]))
                return "skip"

        monkeypatch.setattr(cog, "_ask_track_action", again)
        await Watch.playlist_resolve.callback(cog, ctx)
        saved = (await cog.config.pending_jobs())[key]
        assert resumed == ["Enjoy the Silence", "Policy"]
        assert all(track["skipped"] for track in saved["tracks"])


async def test_resolve_without_review_songs_says_so(
        playlist_command: CommandCase,
) -> None:
        """Catch starting a wizard with nothing to review."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        job = _reviewed_job("Halo")
        job["tracks"][0].pop("review")
        await cog.config.pending_jobs.set(
                {"1:playlist:7kRUsOsraSiY4fyDcu7Bnb": job}
        )
        await Watch.playlist_resolve.callback(cog, ctx)
        assert any("no songs" in text.lower() for text in ctx.texts)


async def test_resolve_refuses_an_uncertain_write(
        playlist_command: CommandCase,
) -> None:
        """Catch reviewing around a create whose acknowledgement was lost."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        job = _reviewed_job("Halo")
        job["mutation"] = "Jellyfin playlist create"
        await cog.config.pending_jobs.set(
                {"1:playlist:7kRUsOsraSiY4fyDcu7Bnb": job}
        )
        await Watch.playlist_resolve.callback(cog, ctx)
        assert any("verify" in text.lower() for text in ctx.texts)


async def test_resolve_only_touches_the_callers_imports(
        playlist_command: CommandCase,
) -> None:
        """Catch one person reviewing another person's songs."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        key = "2:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set({key: _reviewed_job("Halo", owner=2)})
        await Watch.playlist_resolve.callback(cog, ctx)
        saved = (await cog.config.pending_jobs())[key]
        assert "review" in saved["tracks"][0]
        assert any("no songs" in text.lower() for text in ctx.texts)


async def test_match_picker_only_offers_albums_by_the_track_artist(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch offering every same-titled album on MusicBrainz."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        track = {
                "id": "7kRUsOsraSiY4fyDcu7Bnb",
                "title": "Moonlight",
                "artist": "Azaleh",
                "duration": 200000,
        }

        async def lookup(kind: str, path: str, **_kwargs: object) -> object:
                assert (kind, path) == ("music", "album/lookup")
                return [
                        {
                                "foreignAlbumId": "other",
                                "title": "Moonlight",
                                "artist": {"artistName": "Someone Else"},
                        },
                        {
                                "foreignAlbumId": "mine",
                                "title": "Moonlight",
                                "artist": {"artistName": "Azaleh"},
                        },
                ]

        seen: dict[str, list[tuple[str, str]]] = {}

        async def choose(
                _ctx: object, _text: str, options: list[tuple[str, str]]
        ) -> str:
                seen["options"] = options
                return "mine"

        async def never(*_args: object) -> set[str]:
                message = "MusicBrainz must not run when Lidarr matches"
                raise AssertionError(message)

        monkeypatch.setattr(cog, "_arr_call", lookup)
        monkeypatch.setattr(cog, "_mb_track_albums", never)
        monkeypatch.setattr(cog, "_download_choice", choose)
        album = await cog._lidarr_album(cast("Any", ctx), track)
        assert album is not None
        assert album["foreignAlbumId"] == "mine"
        assert [value for value, _ in seen["options"]] == ["mine"]
        assert "Someone Else" not in " ".join(
                label for _, label in seen["options"]
        )


async def test_match_picker_says_when_no_album_matches_the_artist(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch a dead end or wrong-artist albums when none match."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        track = {
                "id": "7kRUsOsraSiY4fyDcu7Bnb",
                "title": "Moonlight",
                "artist": "Azaleh",
                "duration": 200000,
        }

        async def lookup(*_args: object, **_kwargs: object) -> object:
                return [
                        {
                                "foreignAlbumId": "other",
                                "title": "Moonlight",
                                "artist": {"artistName": "Someone Else"},
                        }
                ]

        async def no_picker(*_args: object) -> str:
                message = "the picker must not appear without an artist match"
                raise AssertionError(message)

        async def no_credits(*_args: object) -> list[dict[str, str]]:
                return []

        monkeypatch.setattr(cog, "_arr_call", lookup)
        monkeypatch.setattr(cog, "_mb_track_albums", no_credits)
        monkeypatch.setattr(cog, "_download_choice", no_picker)
        album = await cog._lidarr_album(cast("Any", ctx), track)
        assert album is None
        assert any(
                "no album" in text.lower() and "Azaleh" in text
                for text in ctx.texts
        )


async def test_match_picker_uses_musicbrainz_track_credit_when_none_match(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch missing a comp the track is credited on, not the album."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        track = {
                "id": "7kRUsOsraSiY4fyDcu7Bnb",
                "title": "Moonlight",
                "artist": "Azaleh",
                "duration": 200000,
        }

        async def lookup(*_args: object, **_kwargs: object) -> object:
                return [
                        {
                                "foreignAlbumId": "comp",
                                "title": "Moonlight",
                                "artist": {"artistName": "Various Artists"},
                        }
                ]

        asked: dict[str, tuple[str, str]] = {}

        async def mb(artist: str, title: str) -> list[dict[str, str]]:
                asked["args"] = (artist, title)
                return [{"id": "comp", "title": "Moonlight"}]

        seen: dict[str, list[tuple[str, str]]] = {}

        async def choose(
                _ctx: object, _text: str, options: list[tuple[str, str]]
        ) -> str:
                seen["options"] = options
                return "comp"

        monkeypatch.setattr(cog, "_arr_call", lookup)
        monkeypatch.setattr(cog, "_mb_track_albums", mb)
        monkeypatch.setattr(cog, "_download_choice", choose)
        album = await cog._lidarr_album(cast("Any", ctx), track)
        assert album is not None
        assert album["foreignAlbumId"] == "comp"
        assert asked["args"] == ("Azaleh", "Moonlight")
        assert [value for value, _ in seen["options"]] == ["comp"]


async def test_musicbrainz_track_albums_are_cached_locally(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch hitting MusicBrainz again for the same track."""
        import watch.watch as watch_module

        cog, _ctx, _edge, _channel, _bot = playlist_command
        calls: list[tuple[str, str]] = []

        class FakeMusicBrainz:
                def __init__(self, *_args: object) -> None:
                        pass

                async def release_groups(
                        self, artist: str, title: str
                ) -> object:
                        calls.append((artist, title))
                        return [
                                {
                                        "foreignAlbumId": "comp",
                                        "title": "Reflections",
                                }
                        ]

        monkeypatch.setattr(watch_module, "MusicBrainz", FakeMusicBrainz)
        first = await cog._mb_track_albums("Azaleh", "Moonlight")
        second = await cog._mb_track_albums("Azaleh", "Moonlight")
        assert first == [{"id": "comp", "title": "Reflections"}]
        assert second == first
        assert calls == [("Azaleh", "Moonlight")]


async def test_match_picker_looks_up_the_musicbrainz_album_title(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch an album whose title differs from the track title."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        track = {
                "id": "7kRUsOsraSiY4fyDcu7Bnb",
                "title": "Transcend",
                "artist": "TWO LANES",
                "duration": 200000,
        }
        terms: list[str] = []

        async def lookup(
                kind: str,
                path: str,
                *,
                params: dict[str, str] | None = None,
                **_kwargs: object,
        ) -> object:
                assert (kind, path) == ("music", "album/lookup")
                term = (params or {}).get("term", "")
                terms.append(term)
                if term == "Transcend TWO LANES":
                        return [
                                {
                                        "foreignAlbumId": "other",
                                        "title": "Transcend",
                                        "artist": {
                                                "artistName": "Someone Else"
                                        },
                                }
                        ]
                return [
                        {
                                "foreignAlbumId": "rg-reflections",
                                "title": "Reflections",
                                "artist": {"artistName": "TWO LANES"},
                        }
                ]

        async def mb(_artist: str, _title: str) -> list[dict[str, str]]:
                return [{"id": "rg-reflections", "title": "Reflections"}]

        async def choose(
                _ctx: object, _text: str, options: list[tuple[str, str]]
        ) -> str:
                assert [value for value, _ in options] == ["rg-reflections"]
                return "rg-reflections"

        monkeypatch.setattr(cog, "_arr_call", lookup)
        monkeypatch.setattr(cog, "_mb_track_albums", mb)
        monkeypatch.setattr(cog, "_download_choice", choose)
        album = await cog._lidarr_album(cast("Any", ctx), track)
        assert album is not None
        assert album["foreignAlbumId"] == "rg-reflections"
        assert terms == ["Transcend TWO LANES", "Reflections TWO LANES"]


async def test_resolve_youtube_does_not_block_the_next_decision(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch waiting for a YouTube download before the next card."""
        import watch.jobs as job_module

        cog, ctx, _edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        await cog.config.pending_jobs.set(
                {key: _reviewed_job("Halo", "Policy")}
        )
        monkeypatch.setenv("PLAYLIST_YOUTUBE_DIR", "/yt")
        monkeypatch.setenv(
                "PLAYLIST_YOUTUBE_JELLYFIN_DIR",
                "/mnt/MediaDisk/Music/YouTube Imports",
        )
        release = asyncio.Event()
        second_card = asyncio.Event()
        asked: list[str] = []
        second = 2

        async def ask(
                _ctx: object,
                _message: object,
                _job: dict[str, Any],
                track: dict[str, Any],
                _position: int,
                _total: int,
        ) -> str:
                asked.append(str(track["title"]))
                if len(asked) == second:
                        second_card.set()
                        return "skip"
                return "youtube"

        async def pick(*_args: object) -> str:
                return "https://youtu.be/dQw4w9WgXcQ"

        class SlowYoutube:
                def __init__(self, *_args: object, **_kwargs: object) -> None:
                        pass

                async def ready(self) -> str | None:
                        return None

                async def download(
                        self, _url: str, _artist: str, _title: str
                ) -> object:
                        await release.wait()
                        from pathlib import Path

                        return Path("/yt/Depeche Mode/Halo.opus")

        monkeypatch.setattr(job_module, "Youtube", SlowYoutube)
        monkeypatch.setattr(cog, "_ask_track_action", ask)
        monkeypatch.setattr(cog, "_youtube_choice", pick)
        task = asyncio.create_task(Watch.playlist_resolve.callback(cog, ctx))
        await asyncio.wait_for(second_card.wait(), timeout=3)
        blocked = (await cog.config.pending_jobs())[key]
        assert blocked["tracks"][0].get("downloading") is True
        release.set()
        await task
        await asyncio.gather(*cog._pollers, return_exceptions=True)
        saved = (await cog.config.pending_jobs())[key]
        assert "downloading" not in saved["tracks"][0]
        assert (
                saved["tracks"][0]["youtube_url"]
                == "https://youtu.be/dQw4w9WgXcQ"
        )
        assert saved["tracks"][1]["skipped"] is True


async def test_interrupted_youtube_downloads_return_to_review(
        playlist_command: CommandCase,
) -> None:
        """Catch a restart stranding a song that was mid-download."""
        cog, _ctx, _edge, _channel, _bot = playlist_command
        key = "1:playlist:7kRUsOsraSiY4fyDcu7Bnb"
        job = _reviewed_job("Halo")
        job["tracks"][0].pop("review")
        job["tracks"][0]["downloading"] = True
        await cog.config.pending_jobs.set({key: job})
        await cog.background().clear_downloading()
        saved = (await cog.config.pending_jobs())[key]
        row = saved["tracks"][0]
        assert "downloading" not in row
        assert row["review"] == "YouTube download interrupted"


async def test_resolve_opens_the_playlist_the_user_picks(
        playlist_command: CommandCase, monkeypatch: pytest.MonkeyPatch
) -> None:
        """Catch the picker opening a different import than the one chosen."""
        cog, ctx, _edge, _channel, _bot = playlist_command
        first_key = "1:playlist:first"
        second_key = "1:playlist:second"
        await cog.config.pending_jobs.set(
                {
                        first_key: _reviewed_job("Halo", name="First mix"),
                        second_key: _reviewed_job("Policy", name="Second mix"),
                }
        )
        asked: list[str] = []

        async def choose(
                _ctx: object, _text: str, options: list[tuple[str, str]]
        ) -> str:
                assert {value for value, _ in options} == {
                        first_key,
                        second_key,
                }
                return first_key

        async def ask(
                _ctx: object,
                _message: object,
                job: dict[str, Any],
                _track: dict[str, Any],
                _position: int,
                _total: int,
        ) -> str:
                asked.append(str(job.get("name")))
                return "skip"

        monkeypatch.setattr(cog, "_download_choice", choose)
        monkeypatch.setattr(cog, "_ask_track_action", ask)
        await Watch.playlist_resolve.callback(cog, ctx)
        await asyncio.gather(*cog._pollers, return_exceptions=True)
        saved = await cog.config.pending_jobs()
        assert asked == ["First mix"]
        assert saved[first_key]["tracks"][0]["skipped"] is True
        assert "review" in saved[second_key]["tracks"][0]
