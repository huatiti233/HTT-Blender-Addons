"""Verify each standalone ZIP in dist/ inside a clean headless Blender session.

Installs into an isolated temporary BLENDER_USER_SCRIPTS directory so the host
user's real Blender preferences and add-ons are never modified.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DIST_DIR = ROOT / "dist"

BLENDER_PROBE = r'''
import addon_utils
import bpy
import sys

argv = sys.argv[sys.argv.index("--") + 1:]
zip_path, module_name = argv[0], argv[1]

bpy.ops.preferences.addon_install(filepath=zip_path, overwrite=True)
bpy.ops.preferences.addon_enable(module=module_name)

loaded_default, loaded_state = addon_utils.check(module_name)
assert loaded_state, f"Add-on failed to stay enabled: {module_name}"

mod = sys.modules[module_name]
print(f"ENABLED {module_name} v{mod.bl_info['version']} author={mod.bl_info['author']}")
assert mod.bl_info["author"] == "huatiti", f"Unexpected author: {mod.bl_info['author']}"

# Verify registered scene properties and bottom footer panel
if module_name == "htt_toolbox":
    assert hasattr(bpy.context.scene, "htt_toolbox")
    assert hasattr(bpy.types, "HTT_PT_footer")
    assert hasattr(bpy.types, "HTT_PT_toolbox")
elif module_name == "cloth_assistant":
    assert hasattr(bpy.context.scene, "cloth_distance_advisor")
    assert hasattr(bpy.types, "CDA_PT_footer")
    assert hasattr(bpy.types, "CDA_PT_panel")
    # Smoke-test cloth preset on default Cube
    cube = bpy.data.objects.get("Cube")
    if cube is not None:
        bpy.context.view_layer.objects.active = cube
        cube.select_set(True)
        res = bpy.ops.cloth_distance.analyze()
        assert "FINISHED" in res, f"analyze failed: {res}"
elif module_name == "environment_assistant":
    assert hasattr(bpy.context.scene, "htt_environment_assistant")
    assert hasattr(bpy.types, "EA_PT_footer")
    assert hasattr(bpy.types, "EA_PT_main")
    # Verify all 15 bundled HDRIs exist inside installed add-on directory
    from pathlib import Path
    hdris = list(Path(mod.HDRI_RESOURCE_DIR).glob("*.hdr"))
    assert len(hdris) == 15, f"Expected 15 bundled HDRIs, got {len(hdris)}"
    res = bpy.ops.htt_environment.apply_style()
    assert "FINISHED" in res, f"apply_style failed: {res}"
    res_w = bpy.ops.htt_environment.apply_world()
    assert "FINISHED" in res_w, f"apply_world failed: {res_w}"
    res2 = bpy.ops.htt_environment.clear_lights()
    assert "FINISHED" in res2, f"clear_lights failed: {res2}"

# Verify clean disable -> re-enable -> disable -> remove lifecycle
bpy.ops.preferences.addon_disable(module=module_name)
_, state_off = addon_utils.check(module_name)
assert not state_off, f"Add-on failed to disable: {module_name}"

bpy.ops.preferences.addon_enable(module=module_name)
_, state_on2 = addon_utils.check(module_name)
assert state_on2, f"Add-on failed to re-enable: {module_name}"

bpy.ops.preferences.addon_disable(module=module_name)
with bpy.context.temp_override(area=bpy.context.screen.areas[0]):
    bpy.ops.preferences.addon_remove(module=module_name)
print(f"PASS_BLENDER_VERIFY {module_name}")
'''


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--blender", default=r"D:\blender5.2\blender.exe", help="Path to blender.exe")
    args = parser.parse_args()
    blender = Path(args.blender)
    if not blender.is_file():
        raise SystemExit(f"Blender executable not found: {blender}")

    zips = sorted(DIST_DIR.glob("*.zip"))
    if not zips:
        raise SystemExit("No ZIPs in dist/. Run scripts/pack.py first.")

    for zp in zips:
        module_name = zp.name.split("_v", 1)[0]
        with tempfile.TemporaryDirectory(prefix=f"htt-blender-{module_name}-") as tmp:
            probe_file = Path(tmp) / "probe.py"
            probe_file.write_text(BLENDER_PROBE, encoding="utf-8")
            env = os.environ.copy()
            env["BLENDER_USER_SCRIPTS"] = str(Path(tmp) / "scripts")
            env["BLENDER_USER_CONFIG"] = str(Path(tmp) / "config")
            Path(env["BLENDER_USER_SCRIPTS"]).mkdir(parents=True, exist_ok=True)
            Path(env["BLENDER_USER_CONFIG"]).mkdir(parents=True, exist_ok=True)

            proc = subprocess.run(
                [str(blender), "--background", "--factory-startup", "--python-exit-code", "1",
                 "--python", str(probe_file), "--", str(zp), module_name],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
            if proc.returncode != 0 or f"PASS_BLENDER_VERIFY {module_name}" not in proc.stdout:
                print(proc.stdout)
                print(proc.stderr, file=sys.stderr)
                raise SystemExit(f"Blender verification failed for {zp.name} (rc={proc.returncode})")
            for line in proc.stdout.splitlines():
                if line.startswith(("ENABLED ", "PASS_BLENDER_VERIFY ")):
                    print(" ", line)
    print("ALL_BLENDER_ADDONS_VERIFIED=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
