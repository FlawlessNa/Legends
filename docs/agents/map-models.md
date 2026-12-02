# A detection model for a map

The bot sees a map through one YOLO model per map. Its classes are the map's
mobs, `Character` (every other player) and `MyCharacter` (the player's own
character). It is trained on synthetic scenes only, drawn from the client's
files (`docs/agents/game-data.md`, "Composing a scene"), so the player brings
no screenshots. They bring their character's look, and their judgement at two
**gates**. Every other step is yours.

A model is the player's own: `MyCharacter` is their outfit, so models aren't
published to the repo's Releases. Each player trains their own.

The player talks to you through one lavish page for the whole run
(`.lavish/map-model/<map id>/index.html`, gitignored): every question, every
picture, every gate. Paste its session URL each time you update it.

## The player's name stays on this machine

The player's in-game name lives in one file, `configs/synthetic/my_character.json`
(gitignored). The recipe a model is trained from records only `"name": "set"`,
and the samples it ships with black out the tag. The lavish page and its
images may show it; commits, PRs, issues and logs carry neither the name nor
a picture showing it.

## Steps

### 1. The map and the extraction

- Resolve the map the player names: `python -m game_data show map "<name>"`
  gives its ID; `search` helps when the name is loose.
- `python -m game_data status` must say `fresh`. Otherwise run
  `python -m game_data extract`: about 16 minutes the first time, seconds
  after a patch.

Done when you hold the map ID and the extraction is fresh.

### 2. The player's character (gate 1)

Skip to the gate when `configs/synthetic/my_character.json` exists: show its
render and ask whether it still matches.

Otherwise ask, on the page:

- Their in-game name, and whether their name tag is plain (the usual) or a
  decorated one.
- Each equipped item by its in-game name, as the game's tooltip shows it:
  hat, top or overall, bottom, shoes, weapon, gloves, cape, shield,
  earrings, face accessory, eye accessory. A slot left empty is fine.
- Their gender, and the colour of their eyes and hair, to filter the sheets
  below.

Turn names into IDs with `python -m toolkit.my_character find "<name>" ...`.
When a name matches several items, pick the one the composer draws in the
slot they named, and ask when that still leaves several. Skin, face and hair
have names few players know, so show them as sheets instead and let the
player pick by eye:

```
python -m toolkit.my_character sheet skins --out <page>/skins.png
python -m toolkit.my_character sheet faces --gender female --colour 0 --out <page>/faces.png
python -m toolkit.my_character sheet hairs --gender female --colour 0 --out <page>/hairs.png
```

A face's colour is its ID's hundreds digit (eye colour), a hair's its last
digit. A hat that hides the hair (`Bronze Koif` does) makes the hair moot:
any hair ID does. Write the file as you learn each piece:

```json
{
  "name": "<in-game name>",
  "tag": null,
  "share": 0.8,
  "outfit": {"skin": 2, "face": 21001, "hair": 31000, "cap": 1002016,
             "coat": 1041006, "pants": 1061001, "shoes": 1072003,
             "weapon": 1402002}
}
```

The outfit keys are `Outfit`'s fields (`game_data/scenes/players.py`); a
cash weapon also needs `weapon_type`. Then render every pose the character is
drawn in, with its tag:

```
python -m toolkit.my_character poses --out <page>/poses.png
```

**Gate 1:** put `poses.png` on the page and ask: "Is this your character, in
the game, piece by piece?" Correct what the player names and render again.
Done when the player says the render matches.

### 3. The map's scene settings

`configs/synthetic/<map id>.json` holds them. When it's missing, write one
from `configs/synthetic/10003061.json`, changing only:

- `drops.pool`: what drops in this map. The client holds no drop tables, so
  keep mesos (`meso:9000000`, `meso:9000001`) unless the player names the
  map's drops, and leave out an item whose ID you can't find.
- `damage.values`: the range of the damage numbers the player sees when
  hitting these mobs. Ask; keep `[50, 350]` when they don't know.
- `interface.client`: the player's game window size (1920x1080 unless they
  say otherwise).

Each key is documented in `docs/agents/game-data.md`, "Composing a scene".
Done when the file exists and `synth` would read it without a warning.

### 4. Sample scenes (gate 2)

Render three scenes as training will draw them, with their boxes:

```
python -m toolkit.synthetic_scene <map id> --seed 1 --boxes --out <page>/scene1.png
```

(and seeds 2 and 3). Put them on the page with this, in your words:

- The boxes are what the model learns: each mob, `Character`, `MyCharacter`.
- **There are more players than a map would normally hold, on purpose.**
  Players vary far more than mobs, so the model sees many of them to learn
  them well.
- The player's own character appears in most scenes, where the camera
  follows; the UI is drawn on top, as in the game.

**Gate 2:** ask whether the scenes look like their game (the map, the mobs,
their character, the UI). Fix what they name in the scene settings and
render again. Done when the player approves.

### 5. Training

```
python -m ml_training synth <map id>
```

It generates 3000 scenes (~10 minutes), trains for up to 100 epochs on the
GPU (about an hour on an RTX 2080 SUPER; far slower without a CUDA GPU), then
writes `ml_training/data/models/production/<map id>/` and deletes the
dataset. Run it in the background and tell the player it has started and how
long it takes.

`synth` refuses an existing model folder of the map trained on other
classes. That is the player's previous model: ask before deleting it, or pass
`--name` to keep both.

Done when the command exits 0 and its last table shows each class's mAP50.

### 6. Hand it over

On the page and in your reply:

- Each class's precision, recall and mAP50 from the final table. These are
  scores on synthetic scenes; only the live check says how it does on the
  player's screen.
- The profile setting that uses it, in the player's `profiles/<name>.yaml`:

  ```yaml
  models_path:
    All: ml_training/data/models/production/<map id>
  ```

- The live check, with the game open in that map:
  `python -m toolkit.live_detector --model ml_training/data/models/production/<map id>`.
  Its window opens on another monitor, as it copies the screen. Ask the
  player to look for their character boxed `MyCharacter`, others boxed
  `Character`, every mob found, and nothing boxed on the UI.

Done when the player has the scores, the profile line and the live-check
command.
