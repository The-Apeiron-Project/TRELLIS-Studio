# TRELLIS Studio 3.16.0

Animation Studio now offers **17 playable presets across eight creature families** in Desktop and Server. Select a rig, open **Creatures → Presets** and choose **Try on my model**. You can check how the paws meet the ground or how the wings fold on your own mesh before saving the clip. This release also fixes the Windows certificate error reported during Pixal3D and Hi3D setup.

## Added

The gallery includes 12 new presets alongside the five introduced in 3.15.4. Each card has an animated reference. Studio checks the selected skeleton and skin to determine which motions it can apply.

| Creature family | Available presets |
| --- | --- |
| Quadruped | Four-beat walk, diagonal trot, alert stance, walk and stop |
| Bird | Flapping flight, glide, three wingbeats into a glide |
| Serpent | Serpentine wave, straight crawl, S-slither |
| Jellyfish | Swim, slow pulse, turning swim |
| Fish | Forward swim driven by the spine and tail |
| Six-legged insect | Walk with alternating three-foot support |
| Dragon | Three synchronized wingbeats into a forward glide on four-legged, two-winged rigs |
| Centaur | Four-beat walk with planted hooves and movement in the human shoulders and arms |

- **Preview on the selected model.** Preview runs locally on CPU and uses zero generation credits. **Cancel preview** discards the trial. **Add to model** saves the motion alongside the model's existing clips. Loops repeat, and one-shot motions such as walk and stop hold their final pose.
- **Hybrid anatomies.** Studio can distinguish a dragon's four supporting legs from its two wings, and a centaur's equine legs from its upright torso, head and arms. For a fresh centaur rig missing its forelegs, Studio can fit the two chains before skinning when four separate hoof contacts and the upper body are identifiable.
- **REST API.** `POST /api/v1/models/{id}/creature-motions/preview` returns the fitted glTF tracks, key times, playback mode and root node. Use the same model revision and motion settings to save the clip. [API guide](https://github.com/yoslo59/TRELLIS-Studio/blob/v3.16.0/docs/API.md)

## Changed

- Bird flight also fits compatible perched birds with hanging wings. It pitches the torso forward, stabilizes the head and tucks the feet when the rig provides the corresponding anatomy. Traveling clips can be followed in the viewer, and one-shot previews retain their final pose.
- UniMate now accepts compatible dragon and centaur rigs in addition to birds and quadrupeds. It conditions on a dragon's wings and legs or a centaur's arms and hooves separately. Generated clips remain bound to the same rest skeleton, with 60 poses at 30 fps. The GPU monitor reads whole-board VRAM throughout inference and stops the generation if readings go stale or the budget is reached.
- The repository README now includes examples from the Studio viewport, a workflow graph and updated Windows getting-started and community links.

## Fixed

- **Pixal3D and Hi3D download failures on Windows.** When Python cannot validate the certificate for a pinned download, Setup can retry over HTTPS using Windows' system curl and Schannel certificate validation. Setup still verifies the expected size and SHA-256 before accepting the file. Verified files can be reused and interrupted transfers can resume. [Issue #30](https://github.com/yoslo59/TRELLIS-Studio/issues/30)
- **Intermittent Windows status errors while applying a clip.** Studio retries a transient sharing violation when the animation worker replaces its status file during a read.
- The regression tests for applying generated clips now include their workspace fixture and can run from a clean checkout with the project's Python dependencies.

## Windows Setup

Use **TRELLIS-Studio-3.16.0-Setup-x64.exe** for either Desktop or Server. To update, close Desktop or stop Server after your queue is idle, run Setup in the existing installation folder and select your edition. If Pixal3D or Hi3D previously failed, use **Repair or resume components** after updating. The release includes `SHA256SUMS.txt` to verify the installer.

The creature presets run on CPU. UniMate remains an optional component for compatible NVIDIA GPUs with WSL2. Its model weights are licensed under CC BY-NC 4.0. Desktop and Server qualification used a 12 GB RTX 4070 Ti. [Windows Setup guide](https://github.com/yoslo59/TRELLIS-Studio/blob/v3.16.0/docs/WINDOWS_SETUP.md)

## Creature animation quality

**UniMate remains experimental for creatures.** On the centaur used in testing, the Studio walk advanced 97 cm in four seconds with at most 1.3 mm of hoof movement during stable contact. An English-prompt UniMate take on the same rig moved backward by 5 cm and put a hind hoof almost 10 cm below the floor. On the dragon, the preset produced three synchronized wingbeats and a glide. The generated take did not reproduce that sequence. Review contact, posture and timing on your own model before keeping a take. [Motion generation guide](https://github.com/yoslo59/TRELLIS-Studio/blob/v3.16.0/docs/MOTION_GENERATION.md)

Animation is a work in progress. Future versions will continue to improve rig coverage, presets and generated motion.
