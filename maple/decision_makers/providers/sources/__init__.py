"""
The destination sources: one rotation each, one module each (#571).

`DestinationProvider` (`maple/decision_makers/providers/destination.py`) serves
the one the profile's `rotation` names, from its registry, `SOURCES`. A source
is the targeting policy (#708): from each Observation it decides a `Target`
(`target.py`), where the character goes and why, never how: Paths are planned
to it as to any destination.

- `random`: random points on the platforms a Path reaches.
- `smart`: towards the side most mobs are on.
- `hunting_area`: the spot inside the Hunting Area whose attacks reach the most
  mobs per second of travel, else around the area.
"""
