"""Macro O2 regression checks: use only temporary synthetic FSX directories."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
import ast
import struct
import sys
import types
import queue
import threading
import shutil
import json

from PIL import Image

from fsx_vessel_resolver import Vessel, GalleryItem, discover, resolve_family, model_texture_stems, discover_gallery
from ai_ship_browser import App, choose_vessels, show_modal
from fsx_image_associations import AssociationStore
from fsx_thumbnail_catalogue import ThumbnailStore, CatalogueItem, discover_catalogue, identity, replayable_vessel, register_scan_family, TAG


class ResolverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.family = self.root / "AI Cargo Fleet"
        self.family.mkdir()

    def model(self, folder="model", name="ship.mdl"):
        d = self.family / folder
        d.mkdir(exist_ok=True)
        p = d / name
        p.write_bytes(b"fixture")
        return p

    def texture(self, folder, image="thumbnail.png"):
        d = self.family / folder
        d.mkdir(exist_ok=True)
        if image:
            Image.new("RGB", (20, 10), "blue").save(d / image)
        return d

    def test_shared_model_and_liveries(self):
        p = self.model()
        red = self.texture("texture.red")
        blue = self.texture("Texture.BLUE")
        rows, warnings = resolve_family(self.family)
        self.assertFalse(warnings)
        self.assertEqual({v.model for v in rows}, {p})
        self.assertEqual({v.texture for v in rows}, {red, blue})
        self.assertEqual(len({v.output_name for v in rows}), 2)
        self.assertTrue(all(v.thumbnail.parent == v.texture for v in rows))

    def test_numbered_exact_pair_case_insensitive(self):
        m1 = self.model("Model.15", "first.MDL")
        m2 = self.model("model.16", "second.mdl")
        t1 = self.texture("Texture.15")
        t2 = self.texture("texture.16")
        rows, warnings = resolve_family(self.family)
        self.assertFalse(warnings)
        self.assertEqual({v.key for v in rows}, {(str(m1),str(t1)), (str(m2),str(t2))})

    def test_config_overrides_folder_suffix_and_chooses_normal_mdl(self):
        wanted = self.model("Model.15", "Wanted.MDL")
        self.model("Model.15", "wrong.mdl")
        (wanted.parent / "MODEL.CFG").write_text("[MODELS]\nnormal=wanted ; comment\n")
        tex = self.texture("Texture.red")
        (self.family / "SIM.CFG").write_text("[fltsim.0]\ntitle=My red vessel\nmodel=15\ntexture=RED\n"
                                             "[fltsim.1]\ntitle=Duplicate\nmodel=15\ntexture=red\n"
                                             "[fltsim.2]\ntitle=Broken\nmodel=15\ntexture=missing\n")
        rows, warnings = resolve_family(self.family)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].key, (str(wanted), str(tex)))
        self.assertEqual(rows[0].name, "My red vessel")
        self.assertEqual(len(warnings), 1)
        self.assertIn("missing", warnings[0])

    def test_do_not_guess_ambiguous_model(self):
        self.model("model.1")
        self.model("model.2")
        self.texture("texture.red")
        rows, warnings = resolve_family(self.family)
        self.assertFalse(rows)
        self.assertTrue(warnings)

    def test_do_not_guess_first_model_when_several_mdls(self):
        self.model()
        self.model(name="other.mdl")
        self.texture("texture")
        rows, warnings = resolve_family(self.family)
        self.assertFalse(rows)
        self.assertTrue(warnings)

    def test_no_thumbnail_still_selectable(self):
        mdl = self.model()
        tex = self.texture("texture", None)
        rows, warnings = discover([self.root])
        self.assertFalse(warnings)
        self.assertEqual(rows[0].key, (str(mdl), str(tex)))
        self.assertIsNone(rows[0].thumbnail)

    def test_root_thumbnail_for_single_livery(self):
        self.model()
        self.texture("texture", None)
        image = self.family / "thumbnail.png"
        Image.new("RGB", (20, 10), "green").save(image)
        rows, warnings = resolve_family(self.family)
        self.assertFalse(warnings)
        self.assertEqual(rows[0].thumbnail, image)

    def test_skip_night_image_and_respect_file_type(self):
        self.model()
        tex = self.texture("texture", "hull_LM.png")
        Image.new("RGB", (20, 10)).save(tex / "hull.bmp")
        rows, _ = resolve_family(self.family, (".png",), True)
        self.assertIsNone(rows[0].thumbnail)
        rows, _ = resolve_family(self.family, (".bmp",), True)
        self.assertIsNone(rows[0].thumbnail)
        Image.new("RGB", (20, 10)).save(tex / "thumbnail.bmp")
        rows, _ = resolve_family(self.family, (".bmp",), True)
        self.assertEqual(rows[0].thumbnail.name, "thumbnail.bmp")

    def with_texture_table(self, model, *names):
        def chunk(tag, data):
            return tag + struct.pack("<I", len(data)) + data
        records = b"".join(n.encode("latin1").ljust(64, b"\0") for n in names)
        payload = b"MDLX" + chunk(b"MDLD", chunk(b"TEXT", records))
        model.write_bytes(b"RIFF" + struct.pack("<I", len(payload)) + payload)

    def test_no_atlas_fallback_even_when_only_png(self):
        model = self.model()
        tex = self.texture("texture", "hull.png")
        self.with_texture_table(model, "hull.dds")
        Image.new("RGB", (20, 10)).save(tex / "deck.png")
        rows, _ = resolve_family(self.family, (".png",))
        self.assertIsNone(rows[0].thumbnail)
        self.assertEqual(rows[0].texture, tex)

    def test_reference_excludes_even_preview_named_png(self):
        model = self.model()
        tex = self.texture("texture", "thumbnail.png")
        self.with_texture_table(model, r"Texture\THUMBNAIL.DDS")
        self.assertEqual(model_texture_stems(model), {"thumbnail"})
        rows, _ = resolve_family(self.family, (".png",))
        self.assertIsNone(rows[0].thumbnail)
        Image.new("RGB", (20, 10)).save(tex / "preview.png")
        rows, _ = resolve_family(self.family, (".png",))
        self.assertEqual(rows[0].thumbnail.name, "preview.png")

    def test_root_vessel_named_png_preferred_over_texture_atlas(self):
        model = self.model(name="CargoShip.mdl")
        self.texture("texture", "hull.png")
        self.with_texture_table(model, "hull.dds")
        image = self.family / "CargoShip.png"
        Image.new("RGB", (20, 10)).save(image)
        rows, _ = resolve_family(self.family, (".png",))
        self.assertEqual(rows[0].thumbnail, image)

    def test_named_previews_of_multiple_liveries(self):
        model = self.model()
        self.with_texture_table(model, "hull.dds")
        red = self.texture("texture.red", "hull.png")
        blue = self.texture("texture.blue", "hull.png")
        a = self.family / "red_preview.png"
        b = blue / "thumbnail.png"
        for image in (a, b, self.family / "thumbnail.png"):
            Image.new("RGB", (20, 10)).save(image)
        rows, _ = resolve_family(self.family, (".png",))
        self.assertEqual({v.texture: v.thumbnail for v in rows}, {red: a, blue: b})

    def test_fleet_generic_root_image_not_assigned_to_all_liveries(self):
        self.model()
        self.texture("texture.red", None)
        self.texture("texture.blue", None)
        Image.new("RGB", (20, 10)).save(self.family / "thumbnail.png")
        rows, _ = resolve_family(self.family, (".png",))
        self.assertTrue(all(v.thumbnail is None for v in rows))

    def test_corrupt_thumbnail_skipped(self):
        self.model()
        tex = self.texture("texture", None)
        (tex / "thumbnail.png").write_bytes(b"bad image")
        Image.new("RGB", (20, 10)).save(tex / "preview.jpg")
        rows, _ = resolve_family(self.family, (".png",))
        self.assertIsNone(rows[0].thumbnail)
        rows, _ = resolve_family(self.family, (".png", ".jpg"))
        self.assertEqual(rows[0].thumbnail.name, "preview.jpg")

    def test_dds_option_does_not_accept_regular_atlases(self):
        model = self.model()
        self.with_texture_table(model, "hull.dds")
        tex = self.texture("texture", None)
        Image.new("RGB", (20, 10)).save(tex / "hull.dds")
        rows, _ = resolve_family(self.family, (".dds",))
        self.assertIsNone(rows[0].thumbnail)
        Image.new("RGB", (20, 10)).save(tex / "preview.dds")
        rows, _ = resolve_family(self.family, (".dds",))
        self.assertEqual(rows[0].thumbnail.name, "preview.dds")

    def test_no_image_formats_keeps_liveries_selectable(self):
        self.model()
        self.texture("texture")
        rows, _ = resolve_family(self.family, ())
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].thumbnail)

    def test_overlapping_roots_deduplicated(self):
        self.model()
        self.texture("texture")
        rows, _ = discover([self.root, self.family, self.family / "texture"])
        self.assertEqual(len(rows), 1)

    def test_cancelled_discovery(self):
        self.model()
        rows, warnings = discover([self.root], cancelled=lambda: True)
        self.assertEqual((rows, warnings), ([], []))

    def test_no_config_direct_mdl(self):
        mdl = self.model(folder=".")
        tex = self.texture("texture")
        rows, _ = resolve_family(self.family)
        self.assertEqual(rows[0].key, (str(mdl),str(tex)))

    def test_config_missing_model_does_not_fallback(self):
        self.model()
        self.texture("texture")
        (self.family / "sim.cfg").write_text("[fltsim.0]\nmodel=missing\ntexture=\n")
        rows, warnings = resolve_family(self.family)
        self.assertFalse(rows)
        self.assertTrue(warnings)

    def test_standalone_module_and_embedded_entrypoint(self):
        self.assertTrue(callable(choose_vessels))
        self.assertTrue(hasattr(App, "select_group"))


class GalleryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.boats = self.root / "Simobjects" / "Boats"
        self.boats.mkdir(parents=True)

    def model(self, family, title=None, variants=("",), texture_names=("hull.dds",)):
        f = self.boats / family
        d = f / "model"
        d.mkdir(parents=True)
        model = d / (family + ".mdl")
        def chunk(tag, data):
            return tag + struct.pack("<I", len(data)) + data
        records = b"".join(n.encode("latin1").ljust(64, b"\0") for n in texture_names)
        data = b"MDLX" + chunk(b"MDLD", chunk(b"TEXT", records))
        model.write_bytes(b"RIFF" + struct.pack("<I", len(data)) + data)
        for variant in variants:
            texture = f / ("texture" + ("." + variant if variant else ""))
            texture.mkdir()
            self.image(texture / "hull.png", (512, 512))
        if title:
            (f / "sim.cfg").write_text("[fltsim.0]\ntitle=" + title + "\nmodel=\ntexture=\n")
        return f

    def image(self, path, size=(640, 480)):
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, "blue").save(path)
        return path

    def test_patino_exact_user_layout_and_jpg_option(self):
        family = self.model("AI_A14_PATINO", "AI_A14_Patino")
        preview = self.image(family / "pati6ve4.jpg", (880, 660))
        gallery, vessels, issues = discover_gallery([self.root], (".jpg",))
        self.assertFalse(issues)
        photos = [g for g in gallery if g.thumbnail]
        self.assertEqual(len(photos), 1)
        self.assertEqual(photos[0].thumbnail, preview)
        self.assertEqual(photos[0].preferred.family, family)
        self.assertEqual(photos[0].preferred.texture, family / "texture")
        self.assertEqual(photos[0].preferred.model.parent, family / "model")
        png_only, _, _ = discover_gallery([self.root], (".png",))
        self.assertFalse(any(g.thumbnail for g in png_only))

    def test_shared_images_recursive_and_ai_prefix_alias(self):
        family = self.model("AI_Anne_Kjersti")
        preview = self.image(self.root / "Images" / "Subfolder" / "Anne_Kjersti.png")
        gallery, vessels, _ = discover_gallery([self.root], (".png",))
        matches = [g for g in gallery if g.thumbnail == preview]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].preferred.family, family)
        self.assertEqual(vessels[0].thumbnail, preview)

    def test_shared_images_separate_scan_roots_and_unmatched_visible(self):
        family = self.model("AI_CBO_Flamengo")
        a = self.image(self.root / "Images" / "CBO Flamengo.png")
        b = self.image(self.root / "Images" / "Unknown Ship.png")
        gallery, vessels, issues = discover_gallery([self.boats, self.root / "Images"], (".png",))
        self.assertFalse(issues)
        by_image = {g.thumbnail: g for g in gallery if g.thumbnail}
        self.assertEqual(by_image[a].preferred.family, family)
        self.assertFalse(by_image[b].candidates)
        self.assertEqual(len(vessels), 1)

    def test_no_models_yet_images_still_visible(self):
        p = self.image(self.root / "Images" / "Freighter.png")
        gallery, vessels, issues = discover_gallery([p.parent], (".png",))
        self.assertEqual(gallery[0].thumbnail, p)
        self.assertFalse(vessels)
        self.assertFalse(gallery[0].candidates)

    def test_generic_fleet_image_matches_all_liveries_without_preselect(self):
        family = self.model("AI_Bardu", variants=("red", "blue"))
        p = self.image(self.root / "Images" / "Bardu.png")
        gallery, vessels, _ = discover_gallery([self.root])
        g = next(g for g in gallery if g.thumbnail == p)
        self.assertEqual({v.texture.name for v in g.candidates}, {"texture.red", "texture.blue"})
        self.assertIsNone(g.preferred)
        self.assertTrue(all(v.thumbnail is None for v in vessels))

    def test_numbered_screenshot_family_suggestion(self):
        family = self.model("AI_Brazilian_Navy_Salvador", variants=("1", "2"))
        p = self.image(self.root / "Images" / "Brazilian_Navy_Salvador_P3D_3.png")
        gallery, _, _ = discover_gallery([self.root])
        g = next(g for g in gallery if g.thumbnail == p)
        self.assertEqual(len(g.candidates), 2)
        self.assertIsNone(g.preferred)
        self.assertTrue(all(v.family == family for v in g.candidates))

    def test_shared_directory_duplicates_unambiguous_manual_choice(self):
        f1 = self.model("AI_DDG_151")
        f2 = self.model("DDG_151")
        p = self.image(self.root / "Images" / "DDG_151_P3D.png")
        gallery, _, _ = discover_gallery([self.root])
        g = next(g for g in gallery if g.thumbnail == p)
        self.assertEqual({v.family for v in g.candidates}, {f1, f2})
        self.assertIsNone(g.preferred)

    def test_atlas_and_mdl_reference_not_gallery_images(self):
        f = self.model("AI_Patrouilleur_Halong", texture_names=("PATROUILLEUR.dds",))
        self.image(f / "texture" / "face.png", (128, 128))
        self.image(f / "texture" / "camo.png", (512, 512))
        self.image(f / "texture" / "PATROUILLEUR.png", (880, 660))
        self.image(f / "texture" / "deck_LM.png", (880, 660))
        self.image(f / "texture" / "unused.dds", (512, 512))
        good = self.image(f / "patrol_view.png", (880, 660))
        gallery, _, _ = discover_gallery([self.root], (".png", ".dds"))
        self.assertEqual({g.thumbnail for g in gallery if g.thumbnail}, {good})

    def test_no_dedicated_image_folder_needed_for_local_screenshot(self):
        f = self.model("AI_Test")
        p = self.image(f / "miscellaneous" / "random_name.png", (880, 660))
        gallery, _, _ = discover_gallery([self.root])
        g = next(g for g in gallery if g.thumbnail == p)
        self.assertEqual(g.preferred.family, f)

    def test_duplicate_recursive_roots_and_filter_extensions(self):
        self.model("AI_Drill_Ship")
        p = self.image(self.root / "Images" / "Drill Ship.png")
        q = self.image(self.root / "Images" / "Drill Ship.jpg")
        gallery, _, _ = discover_gallery([self.root, p.parent, self.boats], (".png",))
        self.assertEqual([g.thumbnail for g in gallery if g.thumbnail], [p])
        gallery, _, _ = discover_gallery([self.root, p.parent], (".jpg",))
        self.assertEqual([g.thumbnail for g in gallery if g.thumbnail], [q])

    def test_placeholder_retained_without_image(self):
        family = self.model("AI_Nothing")
        gallery, vessels, _ = discover_gallery([self.root])
        self.assertEqual(len(gallery), 1)
        self.assertIsNone(gallery[0].thumbnail)
        self.assertEqual(gallery[0].preferred.family, family)
        self.assertEqual(len(vessels), 1)


class TextureIsolationTests(unittest.TestCase):
    def test_strict_conversion_does_not_search_default_livery(self):
        # Execute the actual converter function with mocked geometry/parser
        # dependencies: no proprietary MDL or exporter module needed.
        source = Path(__file__).with_name("xp_ship_studio.py").read_text()
        tree = ast.parse(source)
        names = {"convert_mdl", "find_texture", "default_tex_dirs"}
        module = ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names], type_ignores=[])
        import os
        with tempfile.TemporaryDirectory() as tmp:
            family = Path(tmp)
            mdl = family / "model" / "ship.mdl"
            mdl.parent.mkdir(); mdl.touch()
            default = family / "texture"; default.mkdir()
            red = family / "texture.red"; red.mkdir()
            Image.new("RGB", (4, 4), "blue").save(default / "hull.png")
            ns = dict(os=os, Path=Path,
                      parse_mdl=lambda src: (["hull.png"], [{"diffuse": 0, "lit": 0}], [], [], [{"parts": [{"material": 0}]}]),
                      lod_details=lambda *args: [{"triangles": 1, "span": 10}],
                      select_lod=lambda *args: 0,
                      build_object=lambda *args: ([], []),
                      load_texture=lambda p: Image.open(p).copy(),
                      write_obj8=lambda *args: Path(args[0]).write_text("fixture"))
            exec(compile(module, "xp_ship_studio.py", "exec"), ns)
            convert = ns["convert_mdl"]
            with self.assertRaisesRegex(ValueError, "Texture not found"):
                convert(str(mdl), str(family/"out-red"), [str(red)], strict_textures=True, log=lambda x: None)
            provenance = {}
            convert(str(mdl), str(family/"out-manual"), [str(red)], log=lambda x: None,
                    provenance=provenance)
            self.assertEqual(provenance["vessel"].texture, default)
            self.assertEqual(provenance["identity"], identity(provenance["vessel"]))
            Image.new("RGB", (4, 4), "red").save(red / "hull.png")
            convert(str(mdl), str(family/"out-red"), [str(red)], strict_textures=True, log=lambda x: None)
            with Image.open(family/"out-red"/"hull_xp12.png") as im:
                self.assertEqual(im.getpixel((0, 0)), (255,0,0))
            with Image.open(family/"out-manual"/"hull_xp12.png") as im:
                self.assertEqual(im.getpixel((0, 0)), (0,0,255))


class AssociationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "associations.json"
        self.image = self.root / "Images" / "Drill Ship.jpg"
        self.image.parent.mkdir()
        Image.new("RGB", (640, 480), "blue").save(self.image)
        self.family = self.root / "AI_Drill_Ship"
        model = self.family / "model" / "ship.mdl"
        model.parent.mkdir(parents=True)
        model.write_bytes(b"fake FSX model")
        self.red = self.family / "texture.red"; self.red.mkdir()
        self.blue = self.family / "texture.blue"; self.blue.mkdir()
        for texture, color in ((self.red, "red"), (self.blue, "blue")):
            Image.new("RGB", (16, 16), color).save(texture / "hull.png")
        self.v1 = Vessel(self.family, model, self.red, "Red")
        self.v2 = Vessel(self.family, model, self.blue, "Blue")
        self.rows = [self.v1, self.v2]

    def test_no_automatic_link_or_write(self):
        store = AssociationStore(self.db)
        self.assertEqual(store.resolve(self.image, self.rows).status, "unconfirmed")
        self.assertFalse(self.db.exists())

    def test_exact_model_and_texture_recalled_after_restart(self):
        store = AssociationStore(self.db)
        store.confirm(self.image, self.v2)
        reopened = AssociationStore(self.db)
        state = reopened.resolve(self.image, self.rows)
        self.assertEqual(state.status, "confirmed")
        self.assertEqual(state.vessel.key, self.v2.key)
        self.assertNotEqual(state.vessel.key, self.v1.key)

    def test_same_basename_in_other_folder_not_linked(self):
        store = AssociationStore(self.db)
        store.confirm(self.image, self.v1)
        other = self.root / "Other" / self.image.name
        other.parent.mkdir(); other.write_bytes(self.image.read_bytes())
        self.assertEqual(store.resolve(other, self.rows).status, "unconfirmed")

    def test_same_title_in_different_package_never_substituted(self):
        store = AssociationStore(self.db)
        store.confirm(self.image, self.v1)
        duplicate = self.root / "other" / self.family.name
        m = duplicate / "model" / self.v1.model.name
        m.parent.mkdir(parents=True); m.write_bytes(self.v1.model.read_bytes())
        t = duplicate / self.red.name; t.mkdir()
        same_name = Vessel(duplicate, m, t, self.v1.name)
        state = store.resolve(self.image, [same_name])
        self.assertEqual(state.status, "outside_scan")
        self.assertIsNone(state.vessel)

    def test_image_replaced_marks_stale(self):
        store = AssociationStore(self.db)
        store.confirm(self.image, self.v1)
        Image.new("RGB", (640, 480), "green").save(self.image)
        self.assertEqual(store.resolve(self.image, self.rows).status, "stale")

    def test_model_replaced_marks_stale(self):
        store = AssociationStore(self.db)
        store.confirm(self.image, self.v1)
        self.v1.model.write_bytes(b"new FSX model")
        self.assertEqual(store.resolve(self.image, self.rows).status, "stale")

    def test_texture_added_or_changed_marks_stale(self):
        store = AssociationStore(self.db)
        store.confirm(self.image, self.v1)
        Image.new("RGB", (16, 16), "green").save(self.red / "hull.png")
        self.assertEqual(store.resolve(self.image, self.rows).status, "stale")
        store.confirm(self.image, self.v1)
        Image.new("RGB", (16, 16), "green").save(self.red / "deck.png")
        self.assertEqual(store.resolve(self.image, self.rows).status, "stale")

    def test_other_livery_changes_do_not_invalidate_exact_link(self):
        store = AssociationStore(self.db)
        store.confirm(self.image, self.v1)
        Image.new("RGB", (16, 16), "green").save(self.blue / "hull.png")
        self.assertEqual(store.resolve(self.image, self.rows).status, "confirmed")

    def test_reconfirm_replaces_exact_pair(self):
        store = AssociationStore(self.db)
        store.confirm(self.image, self.v1)
        store.confirm(self.image, self.v2)
        self.assertEqual(AssociationStore(self.db).resolve(self.image, self.rows).vessel, self.v2)

    def test_forget_only_one_image_link(self):
        store = AssociationStore(self.db)
        other = self.image.with_name("Other.jpg")
        other.write_bytes(self.image.read_bytes())
        store.confirm(self.image, self.v1)
        store.confirm(other, self.v2)
        reopened = AssociationStore(self.db)
        reopened.forget(self.image)
        self.assertEqual(reopened.resolve(self.image, self.rows).status, "unconfirmed")
        self.assertEqual(reopened.resolve(other, self.rows).vessel, self.v2)

    def test_corrupt_database_is_not_overwritten(self):
        self.db.write_text("invalid JSON")
        store = AssociationStore(self.db)
        self.assertTrue(store.error)
        with self.assertRaises(ValueError):
            store.confirm(self.image, self.v1)
        self.assertEqual(self.db.read_text(), "invalid JSON")


class ModalLifecycleTests(unittest.TestCase):
    def test_wait_for_mapping_before_grab(self):
        win = Mock()
        win.winfo_viewable.return_value = False
        win.winfo_exists.return_value = True
        show_modal(win)
        ordered = [call[0] for call in win.method_calls]
        self.assertLess(ordered.index("update_idletasks"), ordered.index("wait_visibility"))
        self.assertLess(ordered.index("wait_visibility"), ordered.index("grab_set"))
        self.assertLess(ordered.index("grab_set"), ordered.index("focus_set"))

    def test_already_mapped_window_does_not_wait_for_visibility_event(self):
        win = Mock()
        win.winfo_viewable.return_value = True
        win.winfo_exists.return_value = True
        show_modal(win)
        win.wait_visibility.assert_not_called()
        win.grab_set.assert_called_once()


class ScanSummaryTests(unittest.TestCase):
    """Post-scan and batch logic without a Tk desktop or FSX assets."""
    def setUp(self):
        family = Path("/test/Boats/AI_Test")
        self.items = []
        for i in range(100):
            v = Vessel(family, family/"model"/f"ship{i}.mdl",
                       family/"texture", f"Ship {i}",
                       family/f"ship{i}.png" if i < 40 else None)
            self.items.append(CatalogueItem(v, "In-package preview" if i < 40 else "No thumbnail"))
        self.app = types.SimpleNamespace(
            integrated=True, thumbnail_generator=Mock(), closed=False, generating=False,
            scanning=False, found=self.items, shown=self.items[:40], host=Mock(),
            type_vars={"PNG": Mock()}, start_generation=Mock(), scan=Mock(),
            search=Mock(), link_states={}, only_previews=Mock(), status=Mock())
        self.app.type_vars["PNG"].get.return_value = True
        self.app.only_previews.get.return_value = True
        self.app.search.get.return_value = ""
        self.app.missing_vessels = lambda items: App.missing_vessels(self.app, items)
        self.app.search_matches = lambda: App.search_matches(self.app)

    def test_postscan_yes_generates_sixty_missing_not_visible_forty(self):
        with patch("ai_ship_browser.messagebox.askyesno", return_value=True) as ask:
            App.offer_missing_thumbnails(self.app)
        msg = ask.call_args.args[1]
        self.assertIn("Vessel/livery entries: 100", msg)
        self.assertIn("Thumbnails available: 40", msg)
        self.assertIn("Missing thumbnails: 60", msg)
        self.assertEqual(ask.call_args.kwargs["default"], "no")
        self.app.start_generation.assert_called_once_with([g.vessel for g in self.items[40:]])

    def test_postscan_no_leaves_catalogue_unchanged(self):
        with patch("ai_ship_browser.messagebox.askyesno", return_value=False):
            App.offer_missing_thumbnails(self.app)
        self.app.start_generation.assert_not_called()
        self.assertEqual(self.app.found, self.items)

    def test_no_popup_if_all_available_or_no_generator(self):
        with patch("ai_ship_browser.messagebox.askyesno") as ask:
            self.app.found = self.items[:40]
            App.offer_missing_thumbnails(self.app)
            self.app.found = self.items
            self.app.thumbnail_generator = None
            App.offer_missing_thumbnails(self.app)
        ask.assert_not_called()

    def test_png_off_offer_rescans_before_generating(self):
        self.app.type_vars["PNG"].get.return_value = False
        with patch("ai_ship_browser.messagebox.askyesno", return_value=True):
            App.offer_missing_thumbnails(self.app)
        self.app.type_vars["PNG"].set.assert_called_once_with(True)
        self.app.scan.assert_called_once_with(offer_missing=True)
        self.app.start_generation.assert_not_called()

    def test_manual_button_ignores_thumbnail_visibility_but_respects_search(self):
        self.app.search.get.return_value = "ship9"
        expected = [g.vessel for g in self.items[90:100]]
        with patch("ai_ship_browser.messagebox.askyesno", return_value=True):
            App.generate_missing(self.app)
        self.app.start_generation.assert_called_once_with(expected)

    def test_poll_offers_only_for_latest_requested_scan(self):
        self.app.scan_id = 2
        self.app.offer_scan_id = 2
        self.app.results = queue.Queue()
        self.app.generation_events = queue.Queue()
        self.app.results.put((1, [], [], []))
        self.app.results.put((2, self.items, [], [g.vessel for g in self.items]))
        self.app.refresh_links = Mock()
        self.app.apply_filter = Mock()
        self.app.offer_missing_thumbnails = Mock()
        self.app.after = Mock()
        self.app.poll = Mock()
        App.poll(self.app)
        self.app.offer_missing_thumbnails.assert_called_once()
        self.assertIsNone(self.app.offer_scan_id)
        # Completion rescans/format changes do not offer again.
        self.app.results.put((2, self.items, [], [g.vessel for g in self.items]))
        App.poll(self.app)
        self.app.offer_missing_thumbnails.assert_called_once()

    def test_batch_completion_refreshes_without_reprompt(self):
        self.app.results = queue.Queue()
        self.app.generation_events = queue.Queue()
        self.app.generation_events.put(("done", 1, ["One unusable model"], True))
        self.app.generate_button = Mock()
        self.app.after = Mock()
        self.app.poll = Mock()
        self.app.generating = True
        with patch("ai_ship_browser.messagebox.showinfo") as info:
            App.poll(self.app)
        self.app.scan.assert_called_once_with(offer_missing=False)
        self.assertFalse(self.app.generating)
        self.assertIn("1 thumbnail(s) saved; 1 failed", info.call_args.args[1])
        self.assertIn("Stopped by user", info.call_args.args[1])

    def test_worker_continues_past_failure_and_reports_result(self):
        self.app.generation_stop = threading.Event()
        self.app.generate_button = Mock()
        self.app.generation_events = queue.Queue()
        self.app.thumbnail_generator.side_effect = [None, ValueError("bad model"), None]
        def run_now(target, daemon):
            return types.SimpleNamespace(start=target)
        with patch("ai_ship_browser.threading.Thread", side_effect=run_now):
            App.start_generation(self.app, [g.vessel for g in self.items[40:43]])
        events = list(self.app.generation_events.queue)
        self.assertEqual(events[-1][0:2], ("done", 2))
        self.assertEqual(len(events[-1][2]), 1)
        self.assertFalse(events[-1][3])
        self.assertEqual(self.app.thumbnail_generator.call_count, 3)

    def test_worker_stops_after_current_and_keeps_completed_count(self):
        self.app.generation_stop = threading.Event()
        self.app.generate_button = Mock()
        self.app.generation_events = queue.Queue()
        self.app.thumbnail_generator.side_effect = lambda _: self.app.generation_stop.set()
        def run_now(target, daemon):
            return types.SimpleNamespace(start=target)
        with patch("ai_ship_browser.threading.Thread", side_effect=run_now):
            App.start_generation(self.app, [g.vessel for g in self.items[40:43]])
        self.assertEqual(list(self.app.generation_events.queue)[-1], ("done", 1, [], True))
        self.assertEqual(self.app.thumbnail_generator.call_count, 1)


class TkDialogSmokeTests(unittest.TestCase):
    """Real Tk desktop checks (skipped only when no graphical display exists)."""
    def setUp(self):
        import os
        import tkinter as tk
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
            self.skipTest("No graphical DISPLAY in test workspace")
        self.root = tk.Tk()
        self.root.geometry("450x250")
        self.root.title("Macro O2.3 — automated GUI acceptance")
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)
        self.addCleanup(self.destroy_root)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        patch_config = patch("ai_ship_browser.CONFIG", self.folder / "test_folders.json")
        patch_config.start()
        self.addCleanup(patch_config.stop)
        patch_links = patch("ai_ship_browser.ASSOCIATIONS", self.folder / "test_associations.json")
        patch_links.start()
        self.addCleanup(patch_links.stop)
        ask = patch("ai_ship_browser.messagebox.askyesno", return_value=True)
        self.ask_mock = ask.start()
        self.addCleanup(ask.stop)
        # Do not block waiting for somebody to dismiss an unexpected error.
        error = patch("ai_ship_browser.messagebox.showerror",
                      side_effect=AssertionError("Unexpected GUI error"))
        self.error_mock = error.start()
        self.addCleanup(error.stop)
        with patch("ai_ship_browser.ThumbnailStore", return_value=ThumbnailStore()):
            self.app = App(self.root)
        show_modal(self.app.host, self.root)
        self.addCleanup(self.destroy_app)
        self.image = self.folder / "Drill Ship.jpg"
        Image.new("RGB", (640, 480), "blue").save(self.image)
        family = self.folder / "AI_OceanExplorer"
        model = family / "model" / "ocean_explorer.mdl"
        model.parent.mkdir(parents=True); model.touch()
        tex = family / "texture"
        tex.mkdir()
        self.vessel = Vessel(family, model, tex, "Ocean Explorer Drill Ship", self.image)
        self.app.vessels = [self.vessel]

    def destroy_app(self):
        if self.app.host.winfo_exists():
            self.app.close()

    def destroy_root(self):
        if self.root.winfo_exists():
            self.root.destroy()

    def widgets(self, parent, cls=None, label=None):
        out = []
        for child in parent.winfo_children():
            if (cls is None or child.winfo_class() == cls) and (
                label is None or ("text" in child.keys() and child.cget("text") == label)):
                out.append(child)
            out.extend(self.widgets(child, cls, label))
        return out

    def button(self, parent, label):
        return self.widgets(parent, "TButton", label)[0]

    def test_scan_folder_paths_are_visible_and_read_only(self):
        paths = [str(self.folder/"AI archive with spaces"/"SimObjects"/"Boats"),
                 str(self.folder/"Another library")]
        self.app.folders = paths
        self.app.refresh_folder_display()
        self.root.update_idletasks()
        self.assertEqual(self.app.folder_heading.get(), "Scan folders (2)")
        self.assertEqual(self.app.folder_text.get("1.0", "end-1c"), "\n".join(paths))
        self.assertEqual(self.app.folder_text.cget("state"), "disabled")
        self.assertTrue(self.app.folder_text.winfo_viewable())
        self.app.folders = []
        self.app.refresh_folder_display()
        self.assertIn("No scan folders", self.app.folder_text.get("1.0", "end-1c"))
        self.assertFalse(self.errors)

    def test_unmatched_image_chooser_visible_and_returns_vessel(self):
        # Reproduce the Drill Ship card with no automatic model match.
        self.app.select_gallery_item(GalleryItem(self.image, ()))
        win = self.app.selection_window
        self.assertTrue(win.winfo_viewable())
        self.assertEqual(win.grab_current(), win)
        listing = self.widgets(win, "Listbox")[0]
        self.assertEqual(listing.size(), 1)
        # Search by config title, not only the folder name.
        entry = self.widgets(win, "TEntry")[0]
        entry.insert(0, "drill")
        self.root.update_idletasks()
        self.assertEqual(listing.size(), 1)
        listing.selection_set(0)
        self.button(win, "Choose family").invoke()
        group = self.app.selection_window
        self.assertTrue(group.winfo_viewable())
        self.assertEqual(group.grab_current(), group)
        self.assertIn("disabled", self.button(group, "Use selected vessels").state())
        self.button(group, "Confirm exact image match").invoke()
        self.assertNotIn("disabled", self.button(group, "Use selected vessels").state())
        self.button(group, "Use selected vessels").invoke()
        self.assertEqual(self.app.result, [self.vessel])
        self.assertFalse(self.errors)

    def test_matched_image_fleet_modal_can_enlarge_cancel_and_return(self):
        second_tex = self.vessel.family / "texture.blue"
        second_tex.mkdir()
        second = Vessel(self.vessel.family, self.vessel.model, second_tex,
                        "Blue", self.image)
        self.app.vessels.append(second)
        self.app.select_gallery_item(GalleryItem(self.image, tuple(self.app.vessels), self.vessel))
        group = self.app.selection_window
        self.assertTrue(group.winfo_viewable())
        self.button(group, "Confirm exact image match").invoke()
        fleet = self.widgets(group, "TCheckbutton", "Select entire fleet")[0]
        fleet.invoke()
        self.button(group, "Enlarge image").invoke()
        enlarged = [child for child in group.winfo_children() if child.winfo_class() == "Toplevel"][0]
        self.assertTrue(enlarged.winfo_viewable())
        self.assertEqual(enlarged.grab_current(), enlarged)
        self.button(enlarged, "Close").invoke()
        self.assertEqual(group.grab_current(), group)
        self.button(group, "Cancel").invoke()
        self.assertIsNone(self.app.selection_window)
        self.assertEqual(self.app.host.grab_current(), self.app.host)
        self.assertIsNone(self.app.result)
        self.app.select_gallery_item(GalleryItem(self.image, ()))
        group = self.app.selection_window
        self.assertIn("select liveries", group.title())
        self.widgets(group, "TCheckbutton", "Select entire fleet")[0].invoke()
        self.button(group, "Use selected vessels").invoke()
        self.assertEqual(self.app.result, [self.vessel, second])
        self.assertFalse(self.errors)

    def test_forget_disables_import_and_can_reconfirm(self):
        self.app.select_gallery_item(GalleryItem(self.image, (self.vessel,), self.vessel))
        group = self.app.selection_window
        self.button(group, "Confirm exact image match").invoke()
        self.assertNotIn("disabled", self.button(group, "Use selected vessels").state())
        self.button(group, "Forget saved match").invoke()
        self.assertIn("disabled", self.button(group, "Use selected vessels").state())
        self.button(group, "Confirm exact image match").invoke()
        self.assertNotIn("disabled", self.button(group, "Use selected vessels").state())
        self.button(group, "Cancel").invoke()
        self.assertFalse(self.errors)

    def test_catalogue_exact_image_selects_only_correct_repaint(self):
        second_tex = self.vessel.family / "texture.blue"
        second_tex.mkdir()
        second = Vessel(self.vessel.family, self.vessel.model, second_tex, "Blue")
        self.app.vessels.append(second)
        self.app.select_gallery_item(CatalogueItem(self.vessel, "Generated thumbnail"))
        group = self.app.selection_window
        self.assertTrue(group.winfo_viewable())
        self.assertFalse(self.widgets(group, "TButton", "Confirm exact image match"))
        self.assertNotIn("disabled", self.button(group, "Use selected vessels").state())
        self.button(group, "Use selected vessels").invoke()
        self.assertEqual(self.app.result, [self.vessel])
        self.assertFalse(self.errors)

    def test_failed_modal_destroys_incomplete_dialog_and_restores_grab(self):
        import tkinter as tk
        self.error_mock.side_effect = None
        with patch("ai_ship_browser.show_modal", side_effect=tk.TclError("grab failed: window not viewable")):
            self.app.select_gallery_item(GalleryItem(self.image, ()))
        self.assertIsNone(self.app.selection_window)
        self.assertEqual(self.app.host.grab_current(), self.app.host)
        self.error_mock.assert_called_once()
        self.assertFalse(self.errors)


class CatalogueTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.library=self.root/"Boats"
        self.library.mkdir()
        self.store=ThumbnailStore()
        self.links=AssociationStore(self.root/"associations.json")
        family=self.library/"AI_Freighter"
        model=family/"model"/"freighter.mdl"
        model.parent.mkdir(parents=True)
        model.write_bytes(b"fixture")
        self.rows=[]
        for name in ("red","blue"):
            texture=family/f"texture.{name}"
            texture.mkdir()
            Image.new("RGB",(32,32),name).save(texture/"hull.png")
            self.rows.append(Vessel(family,model,texture,name))

    def scan(self, folders=None, exts=(".png",".jpg")):
        return discover_catalogue([self.root] if folders is None else folders, exts, True,
                                  self.store,self.links)

    def save(self,v):
        return self.store.save(v,Image.new("RGB",(480,300),"red"),
                               identity(v),True,0)

    def test_generic_external_image_never_selects_model(self):
        photo=self.root/"Images"/"Freighter.jpg"
        photo.parent.mkdir()
        Image.new("RGB",(640,480),"blue").save(photo)
        items,rows,_=self.scan()
        self.assertEqual(len(items),2)
        self.assertEqual({v.key for v in rows},{v.key for v in self.rows})
        self.assertTrue(all(g.thumbnail is None for g in items))

    def test_generated_image_is_exact_and_scanned_from_source_folder(self):
        red,blue=self.rows
        path=self.save(red)
        self.assertEqual(self.store.recipe(red),(True,0))
        self.assertIsNone(self.store.lookup(blue))
        self.assertEqual(path.parent,red.family)
        self.assertTrue(path.name.endswith("_thumbnail.png"))
        items,rows,_=self.scan([])
        self.assertFalse(items)
        self.assertFalse(rows)
        items,rows,_=self.scan([self.library])
        bykey={g.vessel.key:g for g in items}
        self.assertEqual(bykey[red.key].source,"Generated thumbnail")
        self.assertIsNone(bykey[blue.key].thumbnail)
        items,_,_=self.scan([self.library],(".jpg",))
        self.assertTrue(all(g.thumbnail is None for g in items))

    def test_local_preview_and_confirmed_photo_only_for_exact_livery(self):
        red,blue=self.rows
        photo=red.texture/"preview.png"
        Image.new("RGB",(640,480),"red").save(photo)
        external=self.root/"Images"/"generic.jpg"
        external.parent.mkdir()
        Image.new("RGB",(640,480),"blue").save(external)
        self.links.confirm(external,blue)
        items,_,_=self.scan()
        bykey={g.vessel.key:g for g in items}
        self.assertEqual(bykey[red.key].thumbnail,photo)
        self.assertEqual(bykey[blue.key].thumbnail,external)

    def test_source_change_invalidates_thumbnail_and_recipe(self):
        red=self.rows[0]
        path=self.save(red)
        (red.texture/"hull.png").write_bytes(b"changed")
        self.assertTrue(path.exists())
        self.assertIsNone(self.store.lookup(red))
        self.assertIsNone(self.store.recipe(red))
        items,_,_=self.scan()
        bykey={g.vessel.key:g for g in items}
        self.assertIsNone(bykey[red.key].thumbnail)

    def test_reject_source_change_during_generation(self):
        red=self.rows[0]
        old=identity(red)
        red.model.write_bytes(b"new model")
        with self.assertRaisesRegex(ValueError,"changed"):
            self.store.save(red,Image.new("RGB",(10,10)),old,False,0)
        self.assertFalse(self.store.path(red).exists())

    def test_two_liveries_have_distinct_files_in_family_root(self):
        red,blue=self.rows
        a,b=self.save(red),self.save(blue)
        self.assertNotEqual(a,b)
        self.assertEqual(a.parent,red.family)
        self.assertEqual(b.parent,red.family)
        self.assertEqual(set(red.texture.iterdir()),{red.texture/"hull.png"})
        self.assertEqual(set(blue.texture.iterdir()),{blue.texture/"hull.png"})
        with Image.open(a) as im:
            meta=json.loads(im.info[TAG])
        self.assertEqual(meta["model"],"model/freighter.mdl")
        self.assertEqual(meta["texture"],"texture.red")
        self.assertNotIn("family",meta)

    def test_copy_whole_vessel_to_new_path_preserves_preview(self):
        red=self.rows[0]
        original=self.save(red)
        copied=self.root/"Renamed family"
        shutil.copytree(red.family,copied)
        moved=Vessel(copied,copied/"model"/red.model.name,copied/red.texture.name,red.name)
        self.assertEqual(self.store.path(moved).name,original.name)
        self.assertEqual(self.store.lookup(moved),copied/original.name)
        self.assertEqual(self.store.recipe(moved),(True,0))
        items,_,_=self.scan([copied])
        self.assertEqual({g.vessel.key for g in items if g.thumbnail}, {moved.key})
        Image.new("RGB",(32,32),"green").save(moved.texture/"hull.png")
        self.assertIsNone(self.store.lookup(moved))

    def test_stale_generated_png_never_becomes_generic_photo(self):
        red=self.rows[0]
        # Single livery would ordinarily consume any in-package screenshot.
        shutil.rmtree(self.rows[1].texture)
        path=self.save(red)
        (red.model).write_bytes(b"changed")
        items,_,_=self.scan()
        self.assertEqual(len(items),1)
        self.assertIsNone(items[0].thumbnail)
        self.assertTrue(path.is_file())
        # A renamed old generated image must also never be guessed.
        path.rename(path.with_name("thumbnail.png"))
        items,_,_=self.scan()
        self.assertIsNone(items[0].thumbnail)

    def test_existing_unrelated_png_never_overwritten(self):
        red=self.rows[0]
        path=self.store.path(red)
        Image.new("RGB",(12,12),"green").save(path)
        before=path.read_bytes()
        with self.assertRaises(FileExistsError):
            self.save(red)
        self.assertEqual(path.read_bytes(), before)
        self.assertIsNone(self.store.lookup(red))

    def test_filesystem_without_hard_links_can_save_new_png(self):
        import errno
        red=self.rows[0]
        with patch("fsx_thumbnail_catalogue.os.link", side_effect=OSError(errno.EOPNOTSUPP,"not supported")):
            path=self.save(red)
        self.assertEqual(self.store.lookup(red),path)

    def test_regeneration_replaces_only_same_managed_pair(self):
        red=self.rows[0]
        path=self.save(red)
        before=path.read_bytes()
        Image.new("RGB",(32,32),"orange").save(red.texture/"hull.png")
        self.assertIsNone(self.store.lookup(red))
        self.store.save(red,Image.new("RGB",(480,300),"orange"),identity(red),False,1)
        self.assertNotEqual(before,path.read_bytes())
        self.assertEqual(self.store.recipe(red),(False,1))

    def test_flat_vessel_folder_does_not_invalidate_own_picture(self):
        family=self.root/"FlatShip"
        family.mkdir()
        mdl=family/"ship.mdl"
        mdl.write_bytes(b"fixture")
        Image.new("RGB",(32,32),"blue").save(family/"hull.png")
        v=Vessel(family,mdl,family,"Flat ship")
        before=identity(v)
        path=self.save(v)
        self.assertEqual(path.parent,family)
        self.assertEqual(before,identity(v))
        self.assertEqual(self.store.lookup(v),path)

    def test_outside_texture_folder_not_published(self):
        red=self.rows[0]
        outside=self.root/"Outside textures"
        outside.mkdir()
        Image.new("RGB",(32,32),"red").save(outside/"hull.png")
        v=Vessel(red.family,red.model,outside,red.name)
        with self.assertRaisesRegex(ValueError,"same FSX vessel folder"):
            self.save(v)
        self.assertFalse(list(red.family.glob("XPShipStudio_*.png")))

    def test_scan_folder_registration_preserves_existing_roots(self):
        config=self.root/"folders.json"
        config.write_text(json.dumps([str(self.library)]))
        self.assertFalse(register_scan_family(self.rows[0].family,config))
        extra=self.root/"other family"
        extra.mkdir()
        self.assertTrue(register_scan_family(extra,config))
        self.assertEqual(json.loads(config.read_text()),[str(self.library),str(extra)])
        self.assertFalse(register_scan_family(extra,config))

    def test_scan_registration_does_not_overwrite_invalid_settings(self):
        config=self.root/"folders.json"
        config.write_text("broken")
        with self.assertRaises(ValueError):
            register_scan_family(self.rows[0].family,config)
        self.assertEqual(config.read_text(),"broken")

    def test_mixed_folders_not_replayable(self):
        red,blue=self.rows
        def lookup(folder,name): return Path(folder)/name
        with self.assertRaisesRegex(ValueError,"multiple folders"):
            replayable_vessel(red.model,{"one":red.texture/"hull.png",
                "two":blue.texture/"hull.png"},lookup)
        with self.assertRaisesRegex(ValueError,"override"):
            replayable_vessel(red.model,{"different.png":red.texture/"hull.png"},lookup)

    def test_real_mdl_conversion_to_catalogue_when_exporter_available(self):
        import importlib.util
        if importlib.util.find_spec("seatraffic_export") is None:
            self.skipTest("Installed SeaTraffic exporter is not present in this workspace")
        from xp_ship_studio import generate_catalogue_thumbnail
        red,blue=self.rows
        def chunk(tag,data): return tag+struct.pack("<I",len(data))+data
        vertices=[(-5,1,-10,0,1,0,0,0),(-5,1,10,0,1,0,0,1),
                  (5,1,10,0,1,0,1,1),(5,1,-10,0,1,0,1,0)]
        geometry=chunk(b"TEXT",b"hull.png".ljust(64,b"\0"))
        geometry+=chunk(b"MATE",struct.pack("<30I",*([0]*30)))
        geometry+=chunk(b"INDE",struct.pack("<6H",0,1,2,0,2,3))
        geometry+=chunk(b"VERB",chunk(b"VERT",struct.pack("<32f",*(z for v in vertices for z in v))))
        geometry+=chunk(b"LODT",chunk(b"LODE",struct.pack("<I",100)+
                       chunk(b"PART",struct.pack("<9i",0,0,0,0,0,4,0,6,0))))
        data=b"MDLX"+chunk(b"MDLD",geometry)
        red.model.write_bytes(b"RIFF"+struct.pack("<I",len(data))+data)
        original={p:p.read_bytes() for p in (red.model,red.texture/"hull.png",blue.texture/"hull.png")}
        a=generate_catalogue_thumbnail(red)
        b=generate_catalogue_thumbnail(blue)
        self.assertEqual(self.store.lookup(red),a)
        self.assertEqual(self.store.lookup(blue),b)
        with Image.open(a) as r, Image.open(b) as b:
            self.assertNotEqual(r.tobytes(),b.tobytes())
        self.assertEqual(original,{p:p.read_bytes() for p in original})

    def test_real_renderer_creates_distinct_livery_images(self):
        # Exercise actual camera, Scene and rasterizer with synthetic geometry,
        # independent of externally installed export-module helpers.
        import numpy as np
        import math, time
        source=Path(__file__).with_name("xp_ship_studio.py").read_text()
        names={"Scene","Camera","_sample","_background","render","catalogue_thumbnail"}
        tree=ast.parse(source)
        module=ast.Module(body=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.ClassDef))
                               and n.name in names],type_ignores=[])
        class FakeObj:
            def __init__(self,path,origin):
                self.verts=np.array([[-5,1,-10,0,1,0,0,0],[-5,1,10,0,1,0,0,1],
                    [5,1,10,0,1,0,1,1],[5,1,-10,0,1,0,1,0]],np.float32)
                self.tris=np.array([[0,1,2],[0,2,3]])
                self.diff_mips=[np.asarray(Image.open(path).convert("RGB"))]
                self.lit_mips=None
                self.visible=True
                self.tex_name="hull.png"
                self.diff_path=path
                self.lit_name=self.lit_path=None
            def refresh_lit(self,*args): pass
        ns=dict(np=np,math=math,time=time,Image=Image,Obj=FakeObj)
        exec(compile(module,"thumbnail-renderer","exec"),ns)
        paths=[]
        for v in self.rows:
            paths.append(ns["catalogue_thumbnail"]([v.texture/"hull.png"],
                dict(vessel=v,identity=identity(v),flip=False,lod=0)))
        with Image.open(paths[0]) as r, Image.open(paths[1]) as b:
            self.assertEqual(r.size,(480,300))
            self.assertNotEqual(r.tobytes(),b.tobytes())


if __name__ == "__main__":
    unittest.main(verbosity=2)
