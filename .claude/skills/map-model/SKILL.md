---
name: map-model
description: Train a detection model for a map (its mobs, other players and the player's own character) from synthetic scenes, walking the player through their character's look and two approvals on a lavish page. Use when the player wants a model for a map, wants their own character detected, or invokes /map-model.
argument-hint: <map name or ID>
---

# /map-model: a detection model for one map

The steps live in `docs/agents/map-models.md`. Read it first, then run them
in order for the map named in the argument (ask for one when there is none).

The player should do as little as possible: they answer questions and pass
two gates on one lavish page, and you run every command. Use the `lavish`
skill's CLI guidance for opening, polling and replying on the page.

Training starts only after both gates pass: the player has said their
character's render matches (gate 1) and approved the sample scenes (gate 2).
