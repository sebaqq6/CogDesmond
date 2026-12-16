# musichop

Fork of the core `Audio` cog from
[Red-DiscordBot](https://github.com/Cog-Creators/Red-DiscordBot) 3.5.24.

**License: GPL-3.0** (see `LICENSE` in this folder). This folder is *not*
covered by the MIT license of the rest of this repository.

## How it differs from core Audio

- One FIFO queue per guild. Before each track the bot moves to the voice
  channel its requester is in; it never moves in the middle of a track.
- `play` works from any voice channel. A track is dropped if its requester is
  in no voice channel when its turn comes.
- `skip`: requester, DJ role or mod. No voting.
- `stop`, `disconnect`, `remove`, `queue clear` and `queue clean`: DJ role or
  mod only.
- Track length limit defaults to 10 minutes (`audioset maxlength`), and each
  user can have 3 tracks waiting (`audioset maxperuser`).
- Disconnects after about 60 s with nothing to play (queue ran out, `stop`, `summon`
  or a search with no pick).
- When Lavalink fails on a YouTube video, the audio address is resolved with
  yt-dlp (installed as a requirement; keep it updated).
- `summon`, `bumpplay`, `volume`, `repeat`, `shuffle`, `queue shuffle`, `seek`,
  `prev`, `eq`, `bump` and `shuffle bumped`: DJ role or mod only.
- `pause`: DJ role or mod only.
- Live streams can be queued by the DJ role and mods only.
- A track is skipped 30 s after its requester leaves the channel.
- Slash commands: `/play`, `/skip`, `/stop`, `/pause`, `/now`, `/disconnect`
  and `/queue show`.

Set the DJ role without turning DJ mode on: DJ mode stops everyone else from
queueing.

Status: simulated offline only, not yet tested against Discord.

It keeps the cog name `Audio`, so it cannot be loaded together with core
`audio` and shares its settings.
