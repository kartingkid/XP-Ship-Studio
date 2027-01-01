# XP Ship Studio

<!-- XPSS-v3.7-release -->

**Current release: XP Ship Studio v3.7**

The integrated FSX Browser provides exact model and livery selection, automatic generation of self-contained vessel thumbnails, and direct selection into the converter.

- [FSX Browser guide](FSX-Browser-Guide.md)
- [v3.7 release notes](RELEASE-NOTES-v3.7.md)


**SeaTraffic v3.6 companion:** Supports Sailing vessel (sail), extended FS70 DXT1/DXT3/DXT5 BMP decoding and automatic fitting of texture atlases within 4096 × 4096 without changing source textures. Use the [independent SeaTraffic Studio](https://github.com/kartingkid/SeaTraffic-Studio) to register and deploy compatible OBJ8 vessels. Convert only models you have permission to use.

Independent FSX MDLX to X-Plane OBJ8 ship model converter and preview tool.

XP Ship Studio converts supported static ship models, previews their geometry and textures, and can export a combined OBJ8 model with its associated resources ready for registration in SeaTraffic Studio. It is the standalone distribution of the converter previously supplied as an optional SeaTraffic v3.5 companion. The underlying converter functionality is unchanged.

The application can be used without SeaTraffic or SeaTraffic Studio. If you already have a compatible OBJ8 model, you do not need this converter to add it to SeaTraffic Studio.

## Requirements and installation

Developed and tested on Debian 13 using Python 3.13.5. The application requires Python 3 with Tkinter, NumPy and Pillow. On Debian with the system Python, the Python Tk and venv packages may be required. A separate pyenv interpreter must have been built with Tk support.

Download or clone this repository into a writable project directory. Keep `xp_ship_studio.py` and `seatraffic_export.py` together. From the project directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python xp_ship_studio.py
```

Launch without positional OBJ8 paths for a blank preview. No example third-party models or textures are included.

## Convert, preview and export

1. Select a static FSX MDLX model you are authorised to use, matching texture directory or files, and a new conversion output folder. Use Auto LOD where available.
2. Convert and inspect the source components in Preview. Check bow direction, waterline, top and side views, day/night textures and UV orientation. Adjust day texture gamma only if necessary.
3. In Export to SeaTraffic, choose a display name, the intended vessel category, confirm the source bow direction and choose the Studio incoming folder. Leave the thumbnail option selected if you want a local model-matched preview.
4. Inspect the saved Final OBJ8, including deck and landing-area textures. Verify waterline and orientation. The combined export has a bow at Z=0 and waterline at Y=0. Import the final combined OBJ8, not the separate source components.

The export produces the combined model, referenced textures, vessel metadata and an optional marked thumbnail. Keep the associated files together. The thumbnail is for local identification; the SeaTraffic v3.5 runtime uses its shared vessel category map symbols.

The sample fleet generator remains available under Tools if required.

## Using SeaTraffic Studio

If you intend to use the exported vessel in SeaTraffic for X-Plane:

1. Open [SeaTraffic Studio](https://github.com/kartingkid/SeaTraffic-Studio).
2. Import the final model from the incoming vessel folder, choose the vessel category and complete catalogue registration.
3. Review its appearance, dimensions, wakes and configuration, and enable the registered vessel.
4. Assign it to an appropriate route and save the route configuration.
5. With X-Plane closed, deploy the vessel resources and the route configuration to the intended SeaTraffic plugin folder. Review the deployment result before restarting X-Plane.

The converter does not install the SeaTraffic plugin or assign vessels to routes. Follow the standalone Studio user guide and v3.5 vessel integration supplement for detailed configuration and deployment.

### Companion applications

- [SeaTraffic for X-Plane 12](https://github.com/kartingkid/SeaTraffic-XP12) — the in-simulator vessel traffic plugin.
- [SeaTraffic Studio](https://github.com/kartingkid/SeaTraffic-Studio) — the optional route, fleet and configuration manager.
- [SeaTraffic-compatible Little Xpconnect](https://github.com/kartingkid/SeaTraffic-XP12/releases/tag/connector-1.4.5-r1) — optional simulator connector for displaying SeaTraffic traffic in Little Navmap.

Each application is independently maintained and installed. The SeaTraffic v3.5.1 main distribution was a repository/documentation cleanup rather than a change to the accepted v3.5 runtime and Studio programs.

## Scope and permissions

Static FSX MDLX conversion is supported. Older FS2004 formats, animated/skinned parts and unimplemented material or effect features may require other tools or additional development. Inspect the final exported model; Preview and actual X-Plane lighting can differ.

Keep your source models, textures, and exported vessels in your own asset collection. This repository supplies application source code, not third-party models or textures. Convert, use and redistribute only material for which you have the necessary permission. Conversion does not establish a licence to redistribute the original artwork.

See [LICENSE.txt](LICENSE.txt) for the converter software licence (MIT), and [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt) for the separate applicable notices.

## Development and updates

The source repository is managed separately from personal conversion resources. The local `converted/` folder, model and texture files, archives, caches and environments are excluded from Git synchronisation. Keep backups of your personal conversion work independently of Git.

When updating, close XP Ship Studio, review the source changes and preserve your personal source models and outputs.
