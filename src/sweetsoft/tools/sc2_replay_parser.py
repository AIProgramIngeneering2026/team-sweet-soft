"""Адаптер SC2Reader для разбора загруженных реплеев."""

from io import BytesIO

from sc2reader import load_replay

from sweetsoft.tools.replays import CorruptedReplay, NotSc2Replay, Outcome, ParsedReplay, PlayerOutcome

OUTCOMES: dict[str, Outcome] = {"Win": "win", "Loss": "loss"}


class SC2ReplayParser:
    def parse(self, content: bytes) -> ParsedReplay:
        if not content.startswith((b"MPQ\x1a", b"MPQ\x1b")):
            raise NotSc2Replay
        try:
            replay = load_replay(BytesIO(content), load_level=2, load_map=False)
            return ParsedReplay(
                map_name=replay.map_name,
                players=tuple(
                    PlayerOutcome(player.name, OUTCOMES.get(player.result, "draw"))
                    for player in replay.players
                ),
            )
        except Exception as exc:
            # SC2Reader и его MPQ-ридер используют разные исключения для повреждённых файлов.
            raise CorruptedReplay from exc
