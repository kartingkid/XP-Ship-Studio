# XP Ship Studio v3.7 — FSX Browser guide

XP Ship Studio integrates the AI Ship Browser with its FSX MDL to X-Plane OBJ8
conversion workflow. A model-first catalogue identifies the vessel by its
actual MDL and associated texture folder, not by guessing from a photograph.

## Prerequisites

Python 3, Tkinter, NumPy and Pillow are required. On Debian/Linux, Tkinter is
provided by the Python installation (and may require the distribution's
Python Tk package). Install the Python dependencies in your preferred
environment with `python -m pip install -r requirements.txt`.

Use `python xp_ship_studio.py` to start the graphical application, or
`python xp_ship_studio.py --version` to display the installed release.
The FSX models and textures are supplied by the user and are not distributed
with XP Ship Studio.

## 1. Find vessels

1. Open **1. Convert**, next to **FSX model (.mdl)** click **Browse...**.
2. Click **Add folder** and choose the parent FSX collection (for example
   a SimObjects/Boats tree) or one individual vessel folder. Subfolders
   are scanned recursively.
3. The complete list of active scan roots is displayed under the toolbar.
   **Add folder** appends a folder; **Clear folders** removes all saved
   scan roots without deleting any FSX assets or images. To scan just one
   collection, clear the roots first, then add only that collection.
4. The scan opens an exact model/livery catalogue. Use Search, page controls
   and thumbnail size as desired. **With thumbnails only** hides model
   entries without an available image; untick it to see all resolved models.
5. PNG is selected by default. JPG, BMP and DDS can be enabled for existing
   previews. The browser tries to exclude textures from the photo catalogue
   and does not guess associations from ambiguous external screenshots.
   Generated catalogue thumbnails use PNG.

The scan folder list is remembered in `~/.ai_ship_browser.json`. No generated
thumbnails are stored in a central hidden image cache from v3.7 onward.

## 2. Generate the visual library

On completion of an explicit scan, or the initial scan of a saved collection,
the browser reports the total resolved model/livery combinations, available
previews and missing previews. These counts reflect the selected image formats
and scan roots, not the page or current search.

Choose **Yes** to generate the missing images automatically. The application
converts each model using its exact textures into a temporary directory,
renders a daylight image and removes the temporary conversion files.
Choose **No** to continue browsing without generating.

The **Generate missing thumbnails...** button can also operate on models
matching the current search, even when missing images are hidden by the
thumbnail-only filter. Select **Stop generation** to finish the current vessel
and preserve the images already completed. Rescan to continue the remaining
models. Generation failures are reported individually and do not stop the batch.

### Self-contained FSX storage

For example, a vessel folder will contain:

    AI_Example/
        Model/
        Texture/
        sim.cfg
        XPShipStudio_<model>_<texture>_<key>_thumbnail.png

Each exact MDL and texture-folder pair gets a separate image. The PNG metadata
contains the relative source paths, source fingerprints and conversion settings.
Copy the entire vessel package with unchanged assets to preserve the association.
If its model or textures are changed, the thumbnail must be generated again.
Normal FSX Model, Texture and configuration files are not edited. Generated
images are added to the vessel root, which must be writable. Existing user
images are not overwritten.

## 3. Select a vessel or fleet

Click a model card to open its livery family. Select one livery, several
liveries or the entire fleet. The browser returns the actual MDL and texture
folder directly to the conversion fields. It never substitutes a similarly
named model. Each queued livery has its own conversion output directory and
is converted individually with the usual Convert controls.

**Browse manually...** remains available for vessels that cannot be discovered
or have no image. Keep **Save thumbnail in FSX vessel folder** enabled to
build the catalogue after manual conversion. If the family lies outside
the current scan roots, its folder is added to the existing browser list.
If manual conversion uses textures outside the vessel package or cannot
reproduce them from one exact folder, the conversion may still succeed but
the self-contained preview is not saved.

## 4. Convert, preview and export

1. Confirm the selected FSX MDL, texture folder, output location and LOD.
   Convert the vessel. Repeat for each selected livery as needed.
2. Use **2. Preview** to inspect geometry, day/night textures, waterline
   and brightness. Check the bow orientation.
3. Use **3. Export to SeaTraffic** to choose the vessel name, category,
   bow direction and incoming folder. Export the visible components as one
   vessel. The optional final preview image is stored with the exported OBJ8;
   it is separate from the FSX catalogue thumbnail.
4. Inspect the saved **Final OBJ8** in day and night modes before importing
   the completed output into SeaTraffic Studio. XP Ship Studio does not deploy
   routes or modify the SeaTraffic runtime.

## Troubleshooting

- **Unexpectedly large catalogue:** clear the saved scan roots first and
  select just the intended source folder.
- **Missing thumbnail:** enable PNG, then generate the missing images.
  Check Scan issues for unresolved model/livery configurations.
- **Generation fails for one vessel:** check whether the FSX MDLX model is
  supported, its material textures exist in the exact folder and its vessel
  directory is writable. Some legacy/animated models are unsupported.
- **Photo does not match:** use the exact model/livery selection rather than
  a generic external image. Confirm only photographs known to depict the
  exact model and livery.
- **Old central thumbnails:** development releases before O2.7 used
  `~/.local/share/xp_ship_studio/fsx_thumbnails/`. v3.7 no longer reads or
  writes that folder. The accepted transition deliberately leaves those old
  files untouched; they are not required for the new catalogue.

Software previews do not reproduce every X-Plane lighting or material effect.
Only distribute FSX models and textures where you have permission to do so.
