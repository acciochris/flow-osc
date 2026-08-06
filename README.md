# FLOW OSC: Behringer FLOW 8 as an OSC Control Surface

There are six physical faders on your Behringer FLOW 8 mixer. If you've ever wondered if it's
possible to control a DAW with these faders, you've come to the right place! This is a Python bridge
that allows you to use FLOW 8 to control any device that supports the OSC protocol.

Currently only REAPER is supported. To try it out, run:

```
uv sync
uv run ./main.py
```
