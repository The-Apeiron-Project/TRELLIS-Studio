# TRELLIS Studio 3.15.4

Refine humanoid rigs, browse animated creature presets, and try UniMate’s local text-to-motion engine. This release also improves reference-based framing in the Collection, the model viewer and Texture Projection.

## Added

- **Humanoid rig refinement.** Open **Animate → Edit rig** on a compatible, completed humanoid. Move joint pivots with axis handles or enter their coordinates in metres. Compare **Original** and **Adjusted** at the same elbow bend. **Save rig copy** creates a linked copy with the existing mesh, textures, skin weights and clips. Advanced forearm twist joints follow the corrected elbow and wrist positions. Use **Export → Blender** to take the refined rig and its clips into Blender.
- **Creature rig recognition.** Studio can identify quadrupeds and birds in a predicted Creature skeleton or in the skin of an imported GLB. When the anatomy is clear, it suggests a compatible first clip. A completed skin is saved even if the chosen motion fails its compatibility checks.
- **New procedural motions.** **Quadruped walk** fits a four-beat walk to the skinned paws. **Quadruped trot** alternates diagonal pairs. Both clips include forward root motion and check paw contacts on flat ground. **Bird flight** adds an in-place flapping loop with gentle lift using the rig’s wing chains.
- **Animated creature presets.** Browse five playable cards for walk, trot, bird flight, jellyfish swimming and serpentine motion. Filter by type and play the previews before selecting a model. On a compatible rig, **Use preset** opens the motion settings. The model’s supported recipes determine which presets can be applied.
- **UniMate text-to-motion, experimental.** In **Humanoids → My animations**, choose Kimodo or UniMate. In **Creatures → My animations**, select a supported rigged model to generate with UniMate. The current integration supports compatible humanoid, bird and quadruped rigs and produces about two seconds of motion at 30 fps. Preview the saved clip and use **Add to model** on the same rest skeleton. Prompt adherence and movement quality vary by rig. [Motion generation guide](https://github.com/yoslo59/TRELLIS-Studio/blob/v3.15.4/docs/MOTION_GENERATION.md)
- **Remove a personal animation card.** Delete completed, failed or cancelled cards from **My animations**. Clips already embedded in models remain available in **Added**.

## Changed

- **Animation Studio** separates **Humanoids** and **Creatures**. Each has its own **My animations** library and a model-specific **Added** tab. Kimodo is the default humanoid engine and generates reusable CPU motions with an adjustable duration of 2–10 seconds.
- **Collection and model framing** use the source silhouette to determine the front when a transparent reference gives a clear match. The same orientation is available to Collection thumbnails, the model viewer and Texture Projection.
- **Texture Projection** fits the overlay to the content of transparent references and refits it after camera changes while it is still in automatic placement. The source preview also uses a sharper render at higher zoom levels.
- **Animation API and MCP.** The personal library identifies the engine, rig family and source model when applicable. The REST API also exposes model eligibility for UniMate, the creature preset catalogue, rig refinement and personal card deletion. MCP motion generation accepts both engines. [API guide](https://github.com/yoslo59/TRELLIS-Studio/blob/v3.15.4/docs/API.md)

## Fixed

- Texture Projection uses premultiplied-alpha sampling to reduce colour fringes around cutout edges.
- Collection previews are keyed to the reference image as well as the model when one is available. The earlier previews remain readable while refreshed previews are prepared.
- The model viewer recomputes skinned bounds when framing an animated model.
- Windows animation edits use regular file copies for backups and rollback.

## Windows Setup

The same x64 Setup serves **Desktop** and **Server**. **Install UniMate text-to-motion (non-commercial use)** is optional and off by default in both Workshop and Full Studio. It requires an initialized x64 WSL2 environment and exactly one NVIDIA GPU visible to Windows and WSL2. The GPU needs compute capability 8.6 or 8.9, at least 6,000 MiB of VRAM and Windows driver 551.61 or newer. The integration was tested on an NVIDIA RTX 4070 Ti with 12 GB of VRAM. [Windows Setup guide](https://github.com/yoslo59/TRELLIS-Studio/blob/v3.15.4/docs/WINDOWS_SETUP.md)

Setup downloads and verifies approximately 2.18 GB of model files plus runtime packages after you accept both model licences. The UniMate checkpoint is under **CC BY-NC 4.0**. The FLAN-T5 text encoder is under **Apache 2.0**. Use **Install UniMate motion generation** or **Repair or resume components** in the Start menu to add or resume the component. [UniMate model card](https://huggingface.co/Linzhan/UniMate) · [FLAN-T5 model card](https://huggingface.co/google/flan-t5-base)

For an update, close Studio or stop Server and run Setup in the existing installation folder. Verify the installer against the published `SHA256SUMS.txt`.

Animation is a work in progress. More rig types, more motions and improvements to editing and generation are planned for future releases.
