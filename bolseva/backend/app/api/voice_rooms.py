"""Voice calls from the web app: one LiveKit room per BolSeva session.

    browser --POST /api/voice/sessions--> backend
       backend: create room "bolseva-<session_id>" and dispatch the voice agent into it, with the
                session in the dispatch metadata (the agent joins THIS conversation, not a new one)
       backend --> {url, token, room, session_id}
    browser joins with the token, publishes the mic; the agent (Silero VAD, Sarvam STT/TTS) talks
    to the backend for every turn and speaks; browser actions stream on /ws/tasks/{tid}/live.

The room is created explicitly (not on first join) so the agent is already warming up while
the browser connects, which takes about 100 ms off the first reply.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timedelta

from livekit import api

log = logging.getLogger("bolseva.voice")

AGENT_NAME = "bolseva-voice"  # must match voice/config.yaml livekit.agent_name


@dataclass(frozen=True)
class VoiceTicket:
    url: str
    token: str
    room: str
    identity: str


class VoiceRooms:
    def __init__(self, *, server_url: str, public_url: str, api_key: str, api_secret: str,
                 agent_name: str = AGENT_NAME, token_ttl_s: int = 3600):
        self._http_url = server_url.replace("ws://", "http://", 1).replace("wss://", "https://", 1)
        self.public_url = public_url
        self._key, self._secret = api_key, api_secret
        self.agent_name = agent_name
        self.token_ttl_s = token_ttl_s

    async def open(self, *, session_id: str, user_id: str, lang: str, greeting: list[str]) -> VoiceTicket:
        room = f"bolseva-{session_id}"
        meta = json.dumps({"session_id": session_id, "user_id": user_id, "lang": lang, "greeting": greeting},
                          ensure_ascii=False)
        async with api.LiveKitAPI(self._http_url, self._key, self._secret) as lk:
            existing = await lk.room.list_rooms(api.ListRoomsRequest(names=[room]))
            if existing.rooms:
                # Re-joining a live room (page reload): the agent may still be there; dispatch again
                # only if it left, so two agents never talk over each other.
                dispatches = await lk.agent_dispatch.list_dispatch(room_name=room)
                if not any(d.agent_name == self.agent_name for d in dispatches):
                    await lk.agent_dispatch.create_dispatch(api.CreateAgentDispatchRequest(
                        agent_name=self.agent_name, room=room, metadata=meta))
            else:
                await lk.room.create_room(api.CreateRoomRequest(
                    name=room, empty_timeout=120, departure_timeout=20, max_participants=4, metadata=meta,
                    agents=[api.RoomAgentDispatch(agent_name=self.agent_name, metadata=meta)]))
        identity = f"user-{user_id}"
        token = (api.AccessToken(self._key, self._secret)
                 .with_identity(identity).with_name(user_id).with_ttl(timedelta(seconds=self.token_ttl_s))
                 .with_grants(api.VideoGrants(room_join=True, room=room, can_publish=True, can_subscribe=True,
                                              can_publish_data=True,
                                              can_publish_sources=["microphone"])))
        log.info("voice room %s ready for user %s", room, user_id)
        return VoiceTicket(self.public_url, token.to_jwt(), room, identity)

    async def close(self, room: str) -> None:
        async with api.LiveKitAPI(self._http_url, self._key, self._secret) as lk:
            try:
                await lk.room.delete_room(api.DeleteRoomRequest(room=room))
            except api.TwirpError as e:
                if e.code != "not_found":
                    raise
