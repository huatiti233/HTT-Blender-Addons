# HTT Blender Add-ons

[简体中文](./README.md) · [English](./README_EN.md) · [Changelog](./CHANGELOG.md) · [License (GPL-3.0-or-later)](./LICENSE)

A collection of standalone open-source add-ons for **Blender 4.2 – 5.2**, maintained by `huatiti`.

This repository uses a **monorepo with per-add-on downloads**: grab only the individual `.zip` package you need from [GitHub Releases](https://github.com/huatiti233/HTT-Blender-Addons/releases) and install it directly in Blender.

---

## Add-ons & Individual Downloads

| Add-on | Version | Blender | Highlights | Direct Download | Docs & Source |
| --- | :---: | :---: | --- | :---: | :---: |
| **HTT Toolbox** | `v1.10.0` | `4.2 – 5.2` | Render test frames/ranges, PNG sequence inspection & lossless MOV export, 30→60 FPS animation retiming, final-frame shadow check, light aiming / bone follow / specular highlight control, and character ground-snap tools | [htt_toolbox_v1.10.0.zip](https://github.com/huatiti233/HTT-Blender-Addons/releases/latest/download/htt_toolbox_v1.10.0.zip) | [addons/htt_toolbox](./addons/htt_toolbox/README.md) |
| **Cloth Assistant** | `v3.6.0` | `4.2 – 5.2` | Fast / Simple / Pro / Detect UI modes, cloth presets & scale calibration, pin vertex binding, proxy colliders, one-way multilayer garment baking, penetration diagnostics, and MMD bone physics helpers | [cloth_assistant_v3.6.0.zip](https://github.com/huatiti233/HTT-Blender-Addons/releases/latest/download/cloth_assistant_v3.6.0.zip) | [addons/cloth_assistant](./addons/cloth_assistant/README.md) |
| **Environment Assistant** | `v1.3.0` | `4.2 – 5.2` | 30 directional portrait lighting presets tuned for EEVEE + AgX, inverse-square distance compensation & face-priority aiming, 10 procedural worlds, 15 bundled offline 1K/2K Poly Haven (CC0) HDRIs, and light-rig keyframing | [environment_assistant_v1.3.0.zip](https://github.com/huatiti233/HTT-Blender-Addons/releases/latest/download/environment_assistant_v1.3.0.zip) | [addons/environment_assistant](./addons/environment_assistant/README.md) |

---

## Installation

1. Download the `.zip` for the add-on you want from the table above or [GitHub Releases](https://github.com/huatiti233/HTT-Blender-Addons/releases) (**do not unzip**).
2. If upgrading from an older version, uninstall the old add-on and restart Blender first.
3. Open **Edit → Preferences → Add-ons**, click the top-right menu → **Install from Disk…**, and pick the `.zip` file.
4. Enable the add-on and press `N` in the 3D Viewport to open its sidebar tab.

---

## Building Packages & Verification

Build all three standalone `.zip` packages and `SHA256SUMS.txt` into `dist/`:

```powershell
python scripts/pack.py
```

Run clean install / enable / smoke / disable / uninstall verification against a local Blender executable:

```powershell
python scripts/verify_blender.py --blender "D:\blender5.2\blender.exe"
```

---

## License & Third-Party Assets

- **Add-on Source Code**: **[GNU General Public License v3.0 or later (GPL-3.0-or-later)](./LICENSE)**. Each individual `.zip` package bundles a copy of `LICENSE`.
- **Bundled HDRI Textures (Environment Assistant)**: All 15 offline 1K/2K equirectangular HDRIs under `addons/environment_assistant/resources/hdri/` are sourced from **[Poly Haven](https://polyhaven.com/)** under **[CC0](https://polyhaven.com/license)**. See [HDRI_FILES.md](./addons/environment_assistant/resources/hdri/HDRI_FILES.md) for the complete file list and attribution notes.
