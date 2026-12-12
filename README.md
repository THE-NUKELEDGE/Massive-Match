# Massive Match
It's called Massive Match because I originally only intended this to search Massive. I guess the name still
makes sense though.

Supported synths: NI Massive and FM8, Omnisphere 1 (SphereOne), Trilian, Access Virus C (Osirus),
Jade (JD-990), AIR Xpand!2 and Vacuum, Roland JV-1080 and XV-5080, KORG TRITON, Trinity, M1 and
Wavestation, Steinberg HALionOne, reFX Vanguard, Novation V-Station, LennarDigital Sylenth1 and
Dexed. I only made this for Windows because I use Windows. Feel free to port it but I have no idea how.

## Install

Requires Python 3.13 (64-bit). In the project folder run `setup.cmd`, or:

```
py -3.13 -m venv .venv
.venv\Scripts\pip install -e .
.venv\Scripts\massive-match setup
```

`setup` writes a writes a config file and installs a 32-bit
Python runtime used to host 32-bit plugins (SphereOne, HALionOne, Vanguard).

## Use

```
massive-match synths                                   # synths that were found
massive-match search clip.wav --synth massive --note E7
massive-match search clip.wav -s osirus --library "Access Virus" --category Lead --top 10 --open
massive-match search clip.wav -s dexed --presets "D:\DX7 Patches" --only
massive-match libraries -s fm8                         # libraries and categories to filter by
massive-match list -s triton --filter piano
massive-match doctor                                   # setup-check
massive-match paths vanguard                           # default plugin and preset locations
massive-match clear-cache
```

Notes use FL Studo names (C5 = MIDI 60) because I use FL. `--hold` defaults to the length of the
reference, and the comparison bandwidth defaults to half its sample rate.
`--midi phrase.mid` plays a phrase instead of
one note. You can run `massive-match search --help` for every option.

Each search writes an HTML report with audition audio (to `runs/` in the data folder). Renders
are cached so repeating a search doesn't use any more storage. The cache is cleared when the
reference file is changed.

## Configuration

Plugins and presets are located automatically from the registry, the default VST folders, and
each plugin maker's install folders. You can use `massive-match paths` to list them. 
You can run `massive-match setup` and edit `config.toml` in the data folder to change paths but I've never tested
this so it might not work. I wrote the PC-agnostic code today because I never intended anyone else to use this besides me.

```toml
vst_folders = ['D:/Plugins/VST']        # extra folders to look for plugins in

[plugins]
massive = 'D:/Plugins/Massive.dll'      # a plugin file (THIS DOES NOT SEARCH NON-SUPPORTED VSTS EVEN IF YOU ADD THEM).

[presets]
vanguard = ['D:/Sounds/Vanguard Banks'] # extra preset folders
```

The data folder is `%LOCALAPPDATA%\MassiveMatch`, or a `data` folder next to the project if one
exists (portable install), or `MASSIVE_MATCH_HOME` if set.

## AI

I didn't personally use AI to write this (which is why it's not written very well) but I don't care if you
add support for more plugins via AI. Programming is dead anyway. Any AI-looking code (though there shouldn't be any)
would be from PyCharm's autocomplete and auto-refactor which I do abuse heavily.