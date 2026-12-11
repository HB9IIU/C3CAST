# Receiver source snapshot

Imported on 2026-11-04 from the QOCAST experimental worktree (branch `experimental`, HEAD `190d1c5`).
The source included that worktree's uncommitted changes to `webplayer.py`,
`tuners.py` and `web/embed.html`; this directory preserves the actual imported code.
`webapp/tuner_assignment.py` was also adapted from the uncommitted worktree.
QOCAST itself has not been modified.
`QOCAST-WORKTREE.patch` records those four imported files' original uncommitted
changes against that HEAD, before the C3CAST adaptations.

The C# tuner service is derived from QOCAST Player / Open Tuner (GPL v3).
Full service source and existing third-party notices accompany it in `tuner-service/`.
The RTL receiver uses DATVision's `rtl_iq` and `datvrx`; see `licenses/DATVision-GPL.txt`.

C3CAST adaptations: worker dispatch, parent-pipe shutdown, dynamic ports including
PicoTuner channel 2, per-receiver sound preferences, and RX 2 muted at page load.
The tuner service binary was rebuilt from the accompanying modified C# sources.

The current receiver update adds `av1_ts.py`, a GPL-3.0-or-later port by QOCAST of DH1RK's
OpenTuner AV1 converter. H.264/H.265/H.266 use C3CAST's own `tools/ffmpeg`. AV1 uses the
development QOCAST FFmpeg in `tools/ffmpeg-av1`; its matching source, build instructions and
licence notices have not yet been audited for distribution. Portable packaging is blocked until
that audit is completed. QOCAST's older nonfree/FDK build is not the binary used here.

The corresponding sources of the receiver files are in source/ (map: source/SOURCES.txt).
The DATVision executables are byte-for-byte those of DATVision 1.0.0, whose source is source/DATVision-1.0.0-source.zip.
