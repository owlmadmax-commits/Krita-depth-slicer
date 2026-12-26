# Paired Depth KRA Builder

A Krita Python plugin that turns artwork and grayscale depth maps into editable
native Krita documents (`.kra`). Use paired images for a quick near/middle/far
split or interactively extract depth ranges one group at a time.

Created as a continuation of [see-through](https://github.com/shitagaki-lab/see-through) AI pipeline, which provides decent results from the box but for the sake of creation ready to rig v-tuber style avatars amount of layers is not sufficient.
So the goal was to use depth masks that is generated and use them for further separation of art to smaller layers, and fill the gaps with [krita ai diffusion](https://github.com/Acly/krita-ai-diffusion) tool.

When available, a `.json` manifest generated during layer separation supplies
the intended layer order and cropped image bounds. Paired artwork/depth files
can also be imported without a manifest.

## Features

- Builds Krita documents from artwork/depth-map pairs or a `*_layers.json`
  manifest.
- Creates an interactive **Depth Range Slicer** from paired images or a layer
  manifest.
- Can optionally split paired artwork into fixed **Near**, **Middle**, and
  **Far** layers.
- Can reopen the slicer on ready documents, migrate older plugin-generated
  band documents, or guide layer mapping in other KRAs.
- Previews matching depth values as a live Krita selection that can be refined
  with Krita's selection tools before extraction.
- Provides shared Levels clamp and optional quantization controls for depth
  matching, without modifying the source depth maps.
- Keeps the remaining artwork editable so you can extract other depth ranges
  later.

## Example input pair

These sample files are included in [`dango/`](dango/):

| Artwork | Grayscale depth map |
| --- | --- |
| <img src="dango/seethrough_20261220_215204_a1af52e5_topwear.png" alt="Sample topwear artwork" width="320"> | <img src="dango/seethrough_20261220_215204_a1af52e5_topwear_depth.png" alt="Matching grayscale depth map" width="320"> |

The artwork's alpha and the depth map's alpha are both considered when
selecting pixels. The sample [layer manifest](dango/seethrough_20261220_215204_a1af52e5_layers.json)
shows the JSON-based import workflow.

## Requirements

- Krita with Python scripting support enabled.
- No extra Python packages are required; the plugin uses Krita's bundled
  Python and Qt bindings.

## Install on Windows

1. In Krita, choose **Settings → Manage Resources… → Open Resource Folder**.
2. Open or create the `pykrita` directory inside the resource folder. The
   default location is usually `%APPDATA%\krita\pykrita`.
3. Copy `paired_depth_builder.desktop` and the `paired_depth_builder` folder
   from this project into `pykrita`. The result should look like:

   ```text
   pykrita/
   ├── paired_depth_builder.desktop
   └── paired_depth_builder/
       ├── __init__.py
       └── paired_depth_builder.py
   ```

4. Restart Krita. Open **Settings → Configure Krita… → Python Plugin
   Manager**, enable **Paired Depth KRA Builder**, and restart Krita again.
5. Find the commands under **Tools → Scripts**:
   - **Build Layered KRA from Artwork and Depth Maps**
   - **Build Layered KRA from Layer Manifest**
   - **Open Depth Range Slicer for Active Document**

## Workflow A: Build from paired images

### Prepare the files

Put each artwork image and its depth map in the same folder. The depth map
filename must be the artwork filename with `_depth` added before the extension:

```text
character_topwear.png
character_topwear_depth.png
character_hair.png
character_hair_depth.png
```

Supported extensions are BMP, JPG/JPEG, PNG, TIF/TIFF, and WebP. The plugin
scans the selected folder itself, not its subfolders. Each depth-map filename
must match its artwork pair.

### Build the KRA

1. Run **Build Layered KRA from Artwork and Depth Maps**.
2. Choose the folder containing the pairs.
3. Keep **Open the interactive Depth Range Slicer** checked to create a
   slicer-ready KRA. Uncheck it to create fixed depth bands instead; then set
   the middle gray value and middle-band width.
4. Choose where to save the `.kra` document.

The largest input dimensions define the canvas; each pair is centered on it.
Pairs are ordered alphabetically by artwork filename, with the first filename
placed at the bottom of the layer stack. Interactive mode opens the slicer
after saving. Each pair gets its own group with **Depth Map**, **Remaining
Artwork**, and a hidden **Original Artwork (Backup)** layer. In fixed-band mode,
black represents near and white represents far: pixels below the middle band
go to **Near**, pixels in the band go to **Middle**, and pixels above it go to
**Far**.

## Reopen the slicer in an existing KRA

Open or activate a KRA, then run **Tools → Scripts → Open Depth Range Slicer
for Active Document**.

- **Slicer-ready document:** the slicer opens immediately when a group already
  contains **Remaining Artwork** and **Depth Map**. A backup layer is optional.
- **Older plugin fixed-band document:** if groups contain **Original**, **Depth
  Map**, **Near**, **Middle**, and **Far**, the plugin offers to prepare them.
  It adds normalized copies for slicing, keeps the original layers, and hides
  the old fixed-band layers to prevent overlap with the new remaining artwork.
- **Other documents:** a setup dialog lets you map artwork and depth-map paint
  layers. It automatically creates a new top-level group for each pair, adds
  RGBA/U8 copies, and hides the selected inputs; the original pixels are retained.

Cold-start setup is undoable and does not change the document if you cancel.
After setup, save the KRA to keep the prepared groups. The original source
files and JSON manifest are not required. A document needs an actual grayscale
depth-map layer; if it has none, add one or use the paired-image import
workflow.

## Workflow B: Import a layer manifest and slice by depth

1. Run **Build Layered KRA from Layer Manifest**.
2. Select a `*_layers.json` file and choose where to save the `.kra`.
3. In the created document, choose a group in the slicer or use **Previous
   group** / **Next group**. The active group's depth map is isolated for
   sampling.
4. Click **Pick gray from canvas**, then click an opaque pixel on the visible
   depth map. The plugin reads its gray value and immediately previews matching
   artwork pixels as a canvas selection with marching ants.
5. Adjust the selection controls as needed:
   - **Levels black point / white point** clamp and remap the shared grayscale
     input range.
   - **Quantization levels** snap processed values into fewer discrete steps.
     At 256, quantization is effectively off.
   - **Range +/-** sets the tolerance around the processed gray value.
6. Click **Select matching pixels** to refresh the preview. Use Krita's
   polygonal or freehand selection tools to refine it, including add/subtract
   modes.
7. Click **Extract selected depth range** to create a new artwork layer from
   the current selection.
8. Click **Show active depth map for picking** to sample again, or choose
   another group. Save your changes with **Ctrl+S**.

The Levels and quantization transform is used for matching only; source depth
maps are unchanged. Adjusting Levels after refining the selection refreshes the
preview and replaces those manual selection edits. Extraction subtracts the
selected pixels from that group's **Remaining Artwork** layer; it does not
alter the depth map. Re-selecting a gray value can therefore find other
matching pixels that have not yet been extracted, but not pixels already fully
extracted.

The slicer stays above Krita while you work. Use its title-bar minimize button
to fold it into a small bottom-left bar, then click **Restore** to reopen it.
**Show only current group** respects groups selected in Krita's layer stack;
with no stack selection, it uses the active slicer group. **Show composed
artwork** restores the artwork groups and hides depth maps and backups.

### Manifest notes

- Artwork and depth-map paths are resolved relative to the manifest. If a
  manifest includes a directory prefix but the file is beside the JSON, the
  adjacent filename is also tried.
- Images may match their entry bounds or the full manifest canvas dimensions.
- Groups are ordered in reverse manifest order in the layer stack: the first
  JSON entry appears at the bottom.
- Missing files and invalid image dimensions are reported before the KRA is
  saved.

## Troubleshooting

- **The commands are missing:** confirm the plugin is enabled in the Python
  Plugin Manager, then restart Krita.
- **No image pairs are found:** verify `_depth` is in the matching depth-map
  filename and that both files are in the selected folder.
- **No pixels match the selected gray:** check the active group, depth-map
  visibility, Levels, quantization, and range tolerance. Pixels already
  extracted from **Remaining Artwork** are intentionally excluded.
- **Need to refine a preview:** edit the active canvas selection before
  extracting. Re-running **Select matching pixels** or changing Levels
  regenerates the preview.

